"""Одна карточка владельцу на пачку вложений. Клиент часто присылает несколько фото или документов подряд: вместо карточки
на каждый файл владелец получает одну, когда клиент закончил отправку (тишина ATTACHMENT_CARD_DELAY_SEC секунд)."""
import asyncio
import logging
from collections import Counter

from app.core.notifications import notify_owner

log = logging.getLogger(__name__)

ATTACHMENT_CARD_DELAY_SEC = 20.0

# Что видит модель вместо голосового, которое не удалось получить или расшифровать: ответ клиенту фиксированный по смыслу
VOICE_FAILED_TEXT = ("[Голосовое сообщение: прослушать не удалось. Ответь клиенту ТОЛЬКО так, на языке его прежних сообщений, без приветствия, без предложения записи и без других вопросов: «К сожалению, сейчас я не могу прослушать Ваше голосовое сообщение. Не могли бы Вы, пожалуйста, написать то, что хотели сказать, текстом?»]")
VOICE_FAILED_OWNER_CARD = ("Не удалось получить или расшифровать голосовое сообщение клиента. Он уже получил просьбу написать текстом. "
                           "Если вопрос важен, прослушайте голосовое сами.")

_pending: dict[str, list[str]] = {}
_tasks: dict[str, asyncio.Task] = {}

# Как назвать несколько файлов одного вида
_PLURAL = {"фото": "фото", "видео": "видео", "аудиофайл": "аудиофайлов", "документ": "документов"}


def summary(kinds: list[str]) -> str:
    """«Клиент прислал фото» для одного файла, «Клиент прислал 5 вложений: фото 4, документов 1» для пачки."""
    if len(kinds) == 1:
        return f"Клиент прислал {kinds[0]}"
    counts = Counter(kinds)
    parts = ", ".join(f"{_PLURAL.get(kind, kind)} {count}" for kind, count in counts.items())
    return f"Клиент прислал {len(kinds)} вложений: {parts}"


async def _flush_later(uid: str) -> None:
    try:
        await asyncio.sleep(ATTACHMENT_CARD_DELAY_SEC)
    except asyncio.CancelledError:
        return                      # пришло ещё одно вложение: ожидание начато заново
    kinds = _pending.pop(uid, [])
    _tasks.pop(uid, None)
    if kinds:
        await notify_owner(summary(kinds), kind="attachment", user_external_id=uid)


def note_attachment(uid: str, kind: str) -> None:
    """Запомнить вложение клиента; карточка уйдёт владельцу одна на всю пачку."""
    _pending.setdefault(uid, []).append(kind)
    task = _tasks.get(uid)
    if task and not task.done():
        task.cancel()
    _tasks[uid] = asyncio.create_task(_flush_later(uid))


async def flush_all() -> None:
    """Отправить карточки сразу, не дожидаясь тишины (остановка бота, тесты)."""
    for task in list(_tasks.values()):
        task.cancel()
    _tasks.clear()
    for uid, kinds in list(_pending.items()):
        _pending.pop(uid, None)
        if kinds:
            await notify_owner(summary(kinds), kind="attachment", user_external_id=uid)
