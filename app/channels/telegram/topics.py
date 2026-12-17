"""Темы клиентов в группе владельца (форум-супергруппа Telegram).

У каждого клиента своя тема: карточки, записи и переписка по нему приходят туда, а не общей лентой в личный чат. Номер темы хранится
в app_state (ключ topic:<id клиента>). Если группа не настроена (OWNER_GROUP_ID=0) или тема не создаётся, карточки идут в личные чаты
админов, как раньше (резерв включает admin_bot.deliver_card).

Тема создаётся при первом событии по клиенту. Если клиент уже общался с ботом, в новую тему кладётся краткая история (сводка и
последние реплики). Тема клиента без событий дольше TOPIC_ARCHIVE_DAYS закрывается и открывается снова при новом событии."""
import asyncio
import html
import logging
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Optional

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from app.config import settings
from app.core.timeutils import as_utc, now_utc, to_business_tz
from app.db.repository import get_recent_messages_dated, get_state, get_states_with_prefix, get_user, set_state

log = logging.getLogger(__name__)

TITLE_MAX = 120                 # лимит Telegram на название темы 128 символов
DIGEST_MESSAGES = 15            # сколько последних реплик показываем в новой теме
DIGEST_CHUNK = 3500             # лимит сообщения 4096, запас на разметку
DIGEST_LINE_MAX = 400
_locks: dict[str, asyncio.Lock] = {}


def enabled() -> bool:
    return bool(settings.OWNER_GROUP_ID)


def _k_thread(uid: str) -> str:
    return f"topic:{uid}"


def _k_title(uid: str) -> str:
    return f"topictitle:{uid}"


def _k_last(uid: str) -> str:
    return f"topiclast:{uid}"


def _k_closed(uid: str) -> str:
    return f"topicclosed:{uid}"


def topic_title(user, uid: str) -> str:
    name = (getattr(user, "name", None) or "").strip()
    if "@" in uid:      # почтовый клиент: идентификатор это адрес
        title = f"✉️ {name} · {uid}" if name else f"✉️ {uid}"
    else:
        title = f"{name} · {uid}" if name else f"Клиент {uid}"
    return title[:TITLE_MAX]


async def get_thread(uid: str) -> Optional[int]:
    raw = await get_state(_k_thread(uid))
    return int(raw) if raw and raw.lstrip("-").isdigit() else None


async def forget_thread(uid: str) -> None:
    for key in (_k_thread(uid), _k_title(uid), _k_closed(uid)):
        await set_state(key, "")


async def _touch(uid: str) -> None:
    await set_state(_k_last(uid), now_utc().isoformat())


async def _reopen(bot: Bot, uid: str, thread: int) -> None:
    try:
        await bot.reopen_forum_topic(chat_id=settings.OWNER_GROUP_ID, message_thread_id=thread)
    except TelegramBadRequest as exc:
        if "TOPIC_NOT_MODIFIED" not in str(exc).upper():      # тема и так открыта
            raise
    await set_state(_k_closed(uid), "")


def _history_line(row: dict) -> str:
    when = to_business_tz(as_utc(row["created_at"])) if row.get("created_at") else None
    stamp = f"{when:%d.%m %H:%M} " if when else ""
    who = "👤" if row["role"] == "user" else "🤖"
    text = " ".join((row["content"] or "").split())
    if len(text) > DIGEST_LINE_MAX:
        text = text[:DIGEST_LINE_MAX] + "…"
    return f"{who} {stamp}{html.escape(text)}"


def _split_block(block: str) -> list[str]:
    """Длинный блок (сводка) режем по строкам, чтобы он влез в сообщение и не обрывался посреди фразы."""
    if len(block) <= DIGEST_CHUNK:
        return [block]
    parts, current = [], ""
    for line in block.split("\n"):
        while len(line) > DIGEST_CHUNK:                      # сверхдлинная строка без переносов: режем по пробелу
            cut = line.rfind(" ", 0, DIGEST_CHUNK) or DIGEST_CHUNK
            parts.append(line[:cut])
            line = line[cut:].lstrip()
        if current and len(current) + len(line) + 1 > DIGEST_CHUNK:
            parts.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    if current:
        parts.append(current)
    return parts


async def history_digest(uid: str) -> list[str]:
    """Текст истории клиента для новой темы: сводка и последние реплики, разбитые на сообщения по DIGEST_CHUNK символов. Пусто, если
    истории нет."""
    rows, total = await get_recent_messages_dated(uid, DIGEST_MESSAGES)
    if not rows:
        return []
    user = await get_user(uid)
    head = f"📜 <b>История до этой темы</b>: последние {len(rows)} из {total} реплик (👤 клиент, 🤖 бот или агентство)."
    summary = (getattr(user, "conversation_summary_private", None) or getattr(user, "conversation_summary", "") or "").strip()
    blocks = [head]
    if summary:
        last_line = summary.rpartition(chr(10))[2]
        if last_line and last_line[-1] not in ".!?)»…:;" and chr(10) in summary:
            summary = summary.rpartition(chr(10))[0].rstrip()        # старая сводка могла оборваться посреди фразы: недописанную строку не показываем
        blocks.append("<b>Сводка прежней переписки:</b>\n" + html.escape(summary))
    blocks.extend(_history_line(row) for row in rows)
    blocks = [part for block in blocks for part in _split_block(block)]
    chunks, current = [], ""
    for block in blocks:
        if current and len(current) + len(block) + 2 > DIGEST_CHUNK:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{block}" if current else block
    if current:
        chunks.append(current)
    return chunks


# Панель клиента (кнопки: взять диалог, пауза, записать, привязать) закрепляется в теме. Рисует её админ-бот, он же регистрирует функцию
_panel_poster = None


def set_panel_poster(func) -> None:
    global _panel_poster
    _panel_poster = func


async def post_panel(bot: Bot, uid: str, thread: int) -> None:
    if _panel_poster is None:
        return
    try:
        await _panel_poster(bot, uid, thread)
    except Exception:
        log.exception("Не удалось положить панель клиента %s в его тему", uid)


async def post_digest(bot: Bot, uid: str, thread: int) -> int:
    """Кладёт историю клиента в его тему. Возвращает число отправленных сообщений."""
    sent = 0
    for chunk in await history_digest(uid):
        await bot.send_message(chat_id=settings.OWNER_GROUP_ID, message_thread_id=thread, text=chunk, parse_mode="HTML", disable_notification=True)
        sent += 1
    return sent


async def ensure_topic(bot: Bot, uid: str, *, with_digest: bool = True) -> int:
    """Номер темы клиента; тема создаётся при первом обращении (с историей, если она есть), закрытая тема открывается."""
    async with _locks.setdefault(uid, asyncio.Lock()):
        user = await get_user(uid)
        title = topic_title(user, uid)
        thread = await get_thread(uid)
        if thread is not None:
            if await get_state(_k_closed(uid)):
                await _reopen(bot, uid, thread)
            if await get_state(_k_title(uid)) != title:
                try:
                    await bot.edit_forum_topic(chat_id=settings.OWNER_GROUP_ID, message_thread_id=thread, name=title)
                except TelegramBadRequest as exc:
                    if "TOPIC_NOT_MODIFIED" not in str(exc).upper() and "not modified" not in str(exc).lower():
                        log.info("Не удалось переименовать тему клиента %s: %s", uid, exc)
                await set_state(_k_title(uid), title)
            return thread
        created = await bot.create_forum_topic(chat_id=settings.OWNER_GROUP_ID, name=title)
        thread = created.message_thread_id
        await set_state(_k_thread(uid), str(thread))
        await set_state(_k_title(uid), title)
        await _touch(uid)
        if with_digest:
            try:
                await post_digest(bot, uid, thread)
            except Exception:
                log.exception("Не удалось положить историю клиента %s в его тему", uid)
            await post_panel(bot, uid, thread)
        return thread


def _gone(exc: TelegramBadRequest) -> bool:
    text = str(exc).lower()
    return "message thread not found" in text or "topic_deleted" in text or "thread not found" in text


async def send_in_topic(bot: Bot, uid: str, send: Callable[[int], Awaitable]):
    """Выполняет send(номер_темы) в теме клиента. Удалённая тема создаётся заново, закрытая открывается, при ограничении частоты Telegram
    ждём до 15 секунд. Остальные ошибки уходят наверх: вызывающий код отправит карточку в личный чат."""
    thread = await ensure_topic(bot, uid)
    recreated = False
    for attempt in range(3):
        try:
            result = await send(thread)
            await _touch(uid)
            return result
        except TelegramRetryAfter as exc:
            if exc.retry_after > 15 or attempt == 2:
                raise
            await asyncio.sleep(exc.retry_after + 1)
        except TelegramBadRequest as exc:
            if "TOPIC_CLOSED" in str(exc).upper():
                await _reopen(bot, uid, thread)
                continue
            if _gone(exc) and not recreated:
                recreated = True
                await forget_thread(uid)
                thread = await ensure_topic(bot, uid)
                continue
            raise
    raise RuntimeError("Не удалось отправить в тему клиента")


async def archive_idle_topics(bot: Bot, now=None) -> int:
    """Закрывает темы клиентов без событий дольше TOPIC_ARCHIVE_DAYS. Возвращает число закрытых."""
    if not enabled() or settings.TOPIC_ARCHIVE_DAYS <= 0:
        return 0
    now = now or now_utc()
    cutoff = now - timedelta(days=settings.TOPIC_ARCHIVE_DAYS)
    closed = 0
    for key, value in (await get_states_with_prefix("topiclast:")).items():
        uid = key[len("topiclast:"):]
        if not value or await get_state(_k_closed(uid)):
            continue
        try:
            last = as_utc(datetime.fromisoformat(value))
        except ValueError:
            continue
        if last > cutoff:
            continue
        thread = await get_thread(uid)
        if thread is None:
            continue
        try:
            await bot.close_forum_topic(chat_id=settings.OWNER_GROUP_ID, message_thread_id=thread)
        except TelegramBadRequest as exc:
            if _gone(exc):
                await forget_thread(uid)
                continue
            if "TOPIC_NOT_MODIFIED" not in str(exc).upper():
                log.info("Не удалось закрыть тему клиента %s: %s", uid, exc)
                continue
        await set_state(_k_closed(uid), "1")
        closed += 1
    return closed
