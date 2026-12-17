"""Канал Telegram Business: бот (тот же, что админ-панель) подключён владельцем к его аккаунту в настройках
Telegram Business и отвечает клиентам от имени этого аккаунта. Разбор бизнес-событий aiogram и адаптер для общего ядра
(app/core/pipeline.py). Личный аккаунт через Telethon здесь не нужен.

chat_ref клиента = "<id бизнес-подключения>|<id чата>": для ответа Telegram нужны оба значения."""
import asyncio
import io
import logging

from aiogram import Bot, Router

from app.config import settings
from app.core import pipeline, window_test
from app.core.attachments import VOICE_FAILED_OWNER_CARD, VOICE_FAILED_TEXT, note_attachment
from app.core.notifications import notify_owner
from app.core.voice import dialogue_language, fetch_with_retries, transcribe_audio_bytes
from app.db.repository import get_state, get_states_with_prefix, set_state

log = logging.getLogger(__name__)

router = Router()
_SEP = "|"


def make_chat_ref(connection_id: str, chat_id: int | str) -> str:
    return f"{connection_id}{_SEP}{chat_id}"


def split_chat_ref(chat_ref: str) -> tuple[str, int]:
    connection_id, chat_id = chat_ref.rsplit(_SEP, 1)
    return connection_id, int(chat_id)


class BusinessAdapter:
    """Четыре действия общего ядра поверх Bot API с business_connection_id."""
    channel = "telegram"

    def __init__(self, bot: Bot):
        self.bot = bot
        self.last_incoming: dict[str, int] = {}   # chat_ref -> id последнего сообщения клиента (нужен для «прочитано»)

    async def send_text(self, chat_ref: str, text: str) -> str | None:
        if await window_test.is_active():     # проверочный режим /window_test: отправка «не удаётся», клиенту ничего не уходит
            raise RuntimeError("Симуляция: окно 24 часа закрыто")
        connection_id, chat_id = split_chat_ref(chat_ref)
        # parse_mode=None: ответ клиенту уходит обычным текстом (у админ-бота по умолчанию HTML, клиенту он не нужен)
        sent = await self.bot.send_message(chat_id=chat_id, text=text, business_connection_id=connection_id, parse_mode=None)
        message_id = getattr(sent, "message_id", None)
        return str(message_id) if message_id else None

    async def typing(self, chat_ref: str, seconds: float) -> None:
        connection_id, chat_id = split_chat_ref(chat_ref)
        await self.bot.send_chat_action(chat_id=chat_id, action="typing", business_connection_id=connection_id)
        await asyncio.sleep(seconds)

    async def mark_read(self, chat_ref: str) -> None:
        message_id = self.last_incoming.get(chat_ref)
        if message_id is None:
            return
        connection_id, chat_id = split_chat_ref(chat_ref)
        try:
            await self.bot.read_business_message(business_connection_id=connection_id, chat_id=chat_id, message_id=message_id)
        except Exception:
            # Нет права «читать сообщения» у бота или чат недоступен: ответ от этого не должен ломаться
            log.warning("Не удалось отметить сообщение прочитанным (проверьте права бота в Telegram Business)")

    async def get_sender_phone(self, uid: str) -> str | None:
        return None   # Bot API не сообщает номер клиента: личность подтверждает владелец кнопкой


_adapters: dict[int, BusinessAdapter] = {}


def adapter_for(bot: Bot) -> BusinessAdapter:
    adapter = _adapters.get(id(bot))
    if adapter is None:
        adapter = _adapters[id(bot)] = BusinessAdapter(bot)
    return adapter


# ---- ВЛАДЕЛЕЦ ПОДКЛЮЧЕНИЯ ----

_owner_ids: dict[str, int] = {}


# Бота с включённым бизнес-режимом может подключить к своему аккаунту любой пользователь Telegram. Обслуживаем только
# разрешённых владельцев: ADMIN_TELEGRAM_ID, BUSINESS_OWNER_IDS из .env и подключения, которые уже работали до появления проверки
_ALLOWED_KEY = "biz_allowed_owners"
_grandfathered: set[int] | None = None


async def _grandfathered_owners() -> set[int]:
    global _grandfathered
    if _grandfathered is None:
        stored = await get_state(_ALLOWED_KEY)
        if stored is None:
            # Первый запуск с проверкой: подключения, сохранённые раньше, считаем своими и запоминаем их владельцев
            owners = sorted({int(v) for v in (await get_states_with_prefix("biz_owner:")).values() if v.strip().lstrip("-").isdigit()})
            await set_state(_ALLOWED_KEY, ",".join(str(o) for o in owners))
            stored = ",".join(str(o) for o in owners)
        _grandfathered = {int(v) for v in stored.split(",") if v.strip().lstrip("-").isdigit()}
    return _grandfathered


async def is_allowed_owner(owner_id: int | None) -> bool:
    if owner_id is None:
        return False
    configured = {int(v) for v in settings.BUSINESS_OWNER_IDS.replace(";", ",").split(",") if v.strip().lstrip("-").isdigit()}
    if owner_id == settings.ADMIN_TELEGRAM_ID or owner_id in configured:
        return True
    return owner_id in await _grandfathered_owners()


async def remember_connection(connection) -> None:
    owner_id = connection.user.id
    _owner_ids[connection.id] = owner_id
    await set_state(f"biz_owner:{connection.id}", str(owner_id))


async def owner_id_for(bot: Bot, connection_id: str) -> int | None:
    if connection_id in _owner_ids:
        return _owner_ids[connection_id]
    stored = await get_state(f"biz_owner:{connection_id}")
    if stored:
        _owner_ids[connection_id] = int(stored)
        return _owner_ids[connection_id]
    try:  # событие подключения могли пропустить (бот был выключен): спрашиваем у Telegram
        connection = await bot.get_business_connection(business_connection_id=connection_id)
    except Exception:
        log.exception("Не удалось узнать владельца бизнес-подключения")
        return None
    await remember_connection(connection)
    return connection.user.id


async def handle_connection(connection) -> None:
    """Владелец подключил или отключил бота в настройках Telegram Business."""
    allowed = await is_allowed_owner(connection.user.id)       # до запоминания: иначе новое подключение само попало бы в «прежние»
    await remember_connection(connection)
    if not allowed:
        if getattr(connection, "is_enabled", True):
            await notify_owner(
                f"Бота пытается подключить к своему бизнес-аккаунту посторонний пользователь Telegram (id {connection.user.id}). "
                "Бот его чаты НЕ обслуживает. Если это Ваш второй аккаунт, добавьте его id в BUSINESS_OWNER_IDS в файле .env "
                "и перезапустите бота.", kind="error")
        return
    rights = getattr(connection, "rights", None)
    can_reply = getattr(rights, "can_reply", None)
    if can_reply is None:
        can_reply = getattr(connection, "can_reply", None)
    can_read = getattr(rights, "can_read_messages", None)
    if not getattr(connection, "is_enabled", True):
        await notify_owner("Бот отключён от бизнес-аккаунта Telegram: клиентам он больше не отвечает.", kind="info")
        return
    await notify_owner(
        "Бот подключён к бизнес-аккаунту Telegram.\n"
        f"Право отвечать клиентам: {'есть' if can_reply else 'НЕТ (выдайте его в настройках Telegram Business)'}.\n"
        f"Право читать сообщения: {'есть' if can_read else 'нет (без него не будет отметки «прочитано»)'}.",
        kind="info")


# ---- РАЗБОР СООБЩЕНИЙ ----

def _attachment_kind(message) -> str | None:
    if getattr(message, "sticker", None) or getattr(message, "animation", None):
        return None
    if getattr(message, "photo", None):
        return "фото"
    if getattr(message, "video", None) or getattr(message, "video_note", None):
        return "видео"
    if getattr(message, "audio", None):
        return "аудиофайл"
    if getattr(message, "document", None):
        return "документ"
    return None


async def _voice_text(bot: Bot, uid: str, file, duration: int, size: int) -> str:
    """Текст голосового: file может быть объектом голосового из сообщения или сохранённым file_id (голосовое, ждавшее из-за лимита)."""
    # Расшифровка платная: длинные голосовые не скачиваем и не отправляем в Whisper, клиента просим написать текстом
    if duration > settings.MAX_VOICE_SECONDS or size > settings.MAX_VOICE_BYTES:
        return ("[Голосовое сообщение слишком длинное (лимит расшифровки "
                f"{settings.MAX_VOICE_SECONDS // 60} мин): оно не расшифровано. Вежливо попроси клиента кратко написать вопрос текстом]")

    async def download() -> bytes:
        buffer = io.BytesIO()
        await bot.download(file, destination=buffer)
        return buffer.getvalue()

    try:
        audio = await fetch_with_retries(download)
        transcribed = await transcribe_audio_bytes(audio, language=await dialogue_language(uid))
        return f"[Голосовое сообщение]: {transcribed}"
    except Exception:
        log.exception("Не удалось расшифровать голосовое клиента %s", uid)
        await notify_owner(VOICE_FAILED_OWNER_CARD, kind="error", user_external_id=uid)
        return VOICE_FAILED_TEXT


def voice_ref(message) -> str | None:
    """Ссылка на голосовое для отложенной расшифровки: «voice:<file_id>:<секунды>:<байты>»."""
    voice = getattr(message, "voice", None)
    if not voice or not getattr(voice, "file_id", None):
        return None
    return f"voice:{voice.file_id}:{getattr(voice, 'duration', None) or 0}:{getattr(voice, 'file_size', None) or 0}"


async def extract_media(bot: Bot, uid: str, media_ref: str) -> str | None:
    """Текст сообщения по сохранённой ссылке (голосовое, ждавшее из-за лимита сообщений)."""
    parts = (media_ref or "").split(":")
    if len(parts) != 4 or parts[0] != "voice":
        return None
    try:
        duration, size = int(parts[2]), int(parts[3])
    except ValueError:
        duration = size = 0
    return await _voice_text(bot, uid, parts[1], duration, size)


def _attachment_body(message) -> str | None:
    """«[Клиент прислал фото]: подпись» для вложения. Без побочных действий: годится и для сообщения, которое ждёт из-за лимита."""
    kind = _attachment_kind(message)
    if not kind:
        return None
    caption = f": {message.caption}" if getattr(message, "caption", None) else ""
    return f"[Клиент прислал {kind}]{caption}"


async def _extract_body(bot: Bot, message, uid: str) -> str | None:
    voice = getattr(message, "voice", None)
    if voice:
        return await _voice_text(bot, uid, voice, getattr(voice, "duration", None) or 0, getattr(voice, "file_size", None) or 0)

    kind = _attachment_kind(message)
    if kind:
        note_attachment(uid, kind)      # одна карточка владельцу на всю пачку вложений
        return _attachment_body(message)

    if getattr(message, "text", None):
        return message.text
    return None


def _edited_body(message) -> str | None:
    kind = _attachment_kind(message)
    if kind:
        caption = getattr(message, "caption", None)
        return f"[Клиент прислал {kind}]: {caption}" if caption else None
    return getattr(message, "text", None) or None


QUOTE_MAX_CHARS = 300


def reply_context(message) -> str:
    """Строка о том, на какое сообщение отвечает клиент («ответить» в Telegram): без неё бот видит только слова «да, согласен» или «как вы
    писали», не понимая, к чему они. Пусто, если клиент ни на что не отвечает. Цитата обрезается: это текст из чата, а не инструкция."""
    quote = getattr(getattr(message, "quote", None), "text", None)
    original = getattr(message, "reply_to_message", None)
    if not quote and original is None:
        return ""
    text = quote or getattr(original, "text", None) or getattr(original, "caption", None) or ""
    if not text:
        kind = _attachment_kind(original) if original is not None else None
        if getattr(original, "voice", None):
            kind = "голосовое сообщение"
        if not kind:
            return ""
        text = f"({kind} без текста)"
    author = getattr(getattr(original, "from_user", None), "id", None)
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    whose = "клиента" if author is not None and author == chat_id else "агентства"
    text = " ".join(text.split())
    if len(text) > QUOTE_MAX_CHARS:
        text = text[:QUOTE_MAX_CHARS] + "…"
    return f"[Клиент отвечает на сообщение {whose}: «{text}»]"


def _with_context(message, body: str | None) -> str | None:
    context = reply_context(message)
    if not context:
        return body
    return f"{context}\n{body}" if body else None


async def _extract_text(bot: Bot, message, uid: str) -> str | None:
    return _with_context(message, await _extract_body(bot, message, uid))


def _edited_text(message) -> str | None:
    return _with_context(message, _edited_body(message))


async def handle_message(bot: Bot, message) -> None:
    """Новое сообщение в бизнес-чате: от клиента (обрабатываем) или от самого владельца (перехват диалога)."""
    if message.from_user is None or message.chat is None:
        return
    if getattr(message, "sender_business_bot", None) is not None:
        return  # это ответ самого бота от имени аккаунта
    connection_id = message.business_connection_id
    adapter = adapter_for(bot)
    chat_ref = make_chat_ref(connection_id, message.chat.id)
    uid = str(message.chat.id)   # в личном чате id клиента совпадает с id чата

    await _grandfathered_owners()      # до owner_id_for: он может запомнить новое подключение
    owner_id = await owner_id_for(bot, connection_id)
    if not await is_allowed_owner(owner_id):
        # Владелец подключения неизвестен или посторонний: ничего не обрабатываем (ни как клиента, ни как владельца)
        log.warning("Сообщение из неразрешённого бизнес-подключения (владелец %s): пропущено", owner_id)
        return
    if message.from_user.id == owner_id:
        await pipeline.handle_owner_message(uid, chat_ref, message.message_id, message.text or message.caption, message.date)
        return
    if message.from_user.is_bot or message.from_user.id != message.chat.id:
        return  # клиент в личном чате всегда пишет от своего id, равного id чата; всё остальное не клиент

    adapter.last_incoming[chat_ref] = message.message_id
    await pipeline.accept_incoming(
        adapter, uid=uid, chat_ref=chat_ref, message_id=message.message_id, received_at=message.date,
        extract_text=lambda: _extract_text(bot, message, uid),
        # Текст для сообщения, которое не будет обработано сразу (лимит, старое): у вложения это пометка «клиент прислал фото»
        preview=(_with_context(message, message.text or _attachment_body(message)) if not getattr(message, "voice", None) else "") or "",
        sender_phone=None, slow_extract=bool(getattr(message, "voice", None)), media_ref=voice_ref(message))


async def handle_edited(bot: Bot, message) -> None:
    if message.from_user is None or message.from_user.is_bot or getattr(message, "voice", None):
        return
    if getattr(message, "sender_business_bot", None) is not None:
        return
    connection_id = message.business_connection_id
    await _grandfathered_owners()
    owner_id = await owner_id_for(bot, connection_id)
    if not await is_allowed_owner(owner_id) or message.from_user.id == owner_id or message.from_user.id != message.chat.id:
        return  # правки сообщений владельца и чужие подключения бота не касаются
    await pipeline.handle_edit(
        adapter_for(bot), str(message.chat.id), make_chat_ref(connection_id, message.chat.id), message.message_id,
        _edited_text(message), None)


async def handle_deleted(bot: Bot, event) -> None:
    await pipeline.handle_deleted(adapter_for(bot), list(event.message_ids or []))


# ---- РЕГИСТРАЦИЯ В aiogram ----

@router.business_connection()
async def on_business_connection(connection) -> None:
    try:
        await handle_connection(connection)
    except Exception:
        log.exception("Сбой обработчика бизнес-подключения")


@router.business_message()
async def on_business_message(message, bot: Bot) -> None:
    try:
        await handle_message(bot, message)
    except Exception:
        log.exception("Сбой обработчика бизнес-сообщения")


@router.edited_business_message()
async def on_edited_business_message(message, bot: Bot) -> None:
    try:
        await handle_edited(bot, message)
    except Exception:
        log.exception("Сбой обработчика изменённого бизнес-сообщения")


@router.deleted_business_messages()
async def on_deleted_business_messages(event, bot: Bot) -> None:
    try:
        await handle_deleted(bot, event)
    except Exception:
        log.exception("Сбой обработчика удалённых бизнес-сообщений")
