"""Уборка общей темы (General) группы владельца.

В General бот отвечает на кнопки закреплённой панели управления и на команды, менеджеры пишут туда команды. Эти сообщения
накапливаются, поэтому бот запоминает их номера и раз в CLEANUP_INTERVAL_HOURS часов удаляет, а кнопка «Очистить чат» делает то же
сразу. Остаются: закреплённая панель управления и всё, что ещё нужно менеджеру (сообщение можно оставить через keep_ids). Темы клиентов
не трогаются: уборка работает только с сообщениями вне тем. Историю чата Bot API прочитать не даёт, поэтому удаляются лишь сообщения,
замеченные ботом после запуска этой возможности."""
import asyncio
import json
import logging
import time
from typing import Awaitable, Callable, Optional

from aiogram import BaseMiddleware, Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware

from app.config import settings
from app.db import repository as repo

log = logging.getLogger(__name__)

LOG_KEY = "general:log"
MAX_TRACKED = 1000                 # хранимых номеров сообщений
CLEANUP_INTERVAL_HOURS = 2         # как часто чистим автоматически
AUTO_MIN_AGE_SECONDS = 10 * 60     # автоуборка не трогает совсем свежие сообщения (менеджер ещё читает ответ на кнопку)
GENERAL_THREADS = (None, 0, 1)     # у общей темы номера темы нет, либо он равен 1

KeepIds = Callable[[], Awaitable[set[int]]]


def in_general(chat_id: Optional[int], thread_id: Optional[int]) -> bool:
    return bool(settings.OWNER_GROUP_ID) and chat_id == settings.OWNER_GROUP_ID and thread_id in GENERAL_THREADS


async def _load() -> list[list]:
    raw = await repo.get_state(LOG_KEY)
    try:
        return json.loads(raw) if raw else []
    except ValueError:
        return []


async def _save(items: list[list]) -> None:
    await repo.set_state(LOG_KEY, json.dumps(items[-MAX_TRACKED:]))


async def record(message_id: int) -> None:
    """Запомнить сообщение общей темы: [номер, время]. Повтор (правка того же сообщения) время не обновляет."""
    items = await _load()
    if any(item[0] == message_id for item in items):
        return
    items.append([message_id, int(time.time())])
    await _save(items)


async def clear(bot: Bot, keep_ids: Optional[KeepIds] = None, min_age_seconds: int = 0) -> int:
    """Удаляет запомненные сообщения общей темы, кроме нужных (keep_ids) и моложе min_age_seconds. Возвращает число удалённых."""
    keep = await keep_ids() if keep_ids else set()
    now = int(time.time())
    remaining, doomed = [], []
    for item in await _load():
        if item[0] in keep or now - item[1] < min_age_seconds:
            remaining.append(item)
        else:
            doomed.append(item[0])
    deleted = 0
    for start in range(0, len(doomed), 100):
        chunk = doomed[start:start + 100]
        try:
            await bot.delete_messages(chat_id=settings.OWNER_GROUP_ID, message_ids=chunk)
            deleted += len(chunk)
        except Exception:
            # Пачку не удалили (часть сообщений уже стёрта вручную): пробуем по одному, чтобы не терять остальные
            for message_id in chunk:
                try:
                    await bot.delete_message(chat_id=settings.OWNER_GROUP_ID, message_id=message_id)
                    deleted += 1
                except Exception:
                    pass          # сообщения уже нет или оно слишком старое: из списка всё равно убираем
    await _save(remaining)
    return deleted


class RecordSent(BaseRequestMiddleware):
    """Запоминает каждое сообщение, которое бот отправил в общую тему группы."""

    async def __call__(self, make_request, bot, method):
        response = await make_request(bot, method)
        try:
            result = getattr(response, "result", response)
            message_id = getattr(result, "message_id", None)
            if isinstance(message_id, int) and in_general(getattr(method, "chat_id", None), getattr(method, "message_thread_id", None)):
                await record(message_id)
        except Exception:
            log.debug("Не удалось запомнить сообщение общей темы", exc_info=True)
        return response


class RecordIncoming(BaseMiddleware):
    """Запоминает сообщения менеджеров в общей теме (команды, ответы), чтобы их тоже можно было убрать."""

    async def __call__(self, handler, event, data):
        try:
            chat = getattr(event, "chat", None)
            thread = event.message_thread_id if getattr(event, "is_topic_message", False) else None
            if chat is not None and in_general(chat.id, thread):
                await record(event.message_id)
        except Exception:
            log.debug("Не удалось запомнить входящее сообщение общей темы", exc_info=True)
        return await handler(event, data)


async def periodic(bot: Bot, keep_ids: Optional[KeepIds] = None) -> None:
    """Фоновая уборка раз в CLEANUP_INTERVAL_HOURS часов."""
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_HOURS * 3600)
        try:
            count = await clear(bot, keep_ids, min_age_seconds=AUTO_MIN_AGE_SECONDS)
            if count:
                log.info("Общая тема группы: удалено %d сообщений", count)
        except Exception:
            log.exception("Автоуборка общей темы не удалась")
