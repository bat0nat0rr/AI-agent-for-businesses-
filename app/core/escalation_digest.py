"""Одна карточка «🚨 Клиенту нужен живой менеджер» на клиента со списком моментов (решение пользователя 10 декабря 2026).

Каждый новый момент дописывается в список; админ-бот удаляет прежнюю карточку и присылает новую с пронумерованными моментами.
Список очищается, когда менеджер берёт диалог («Взять диалог» или пишет клиенту сам). «Оставить боту» список не очищает:
моменты помечаются как оставленные боту, а следующий момент приходит вместе с ними. Список хранится в базе (app_state),
поэтому переживает перезапуск."""
import asyncio
import json
from collections import defaultdict
from datetime import datetime, timedelta

from app.core.timeutils import as_utc, now_utc, to_business_tz
from app.db.repository import get_state, set_state

MAX_MOMENTS = 10
MAX_AGE = timedelta(hours=47)   # Telegram даёт боту удалить сообщение только в первые 48 часов: старше карточку не заменить, список начинается заново
CLIENT_QUOTE_LEN = 160
REASON_LEN = 400
ACTION_LINE = ("👉 Что сделать: напишите клиенту сами («Взять диалог») или оставьте боту. "
               "Список очистится, когда Вы возьмёте диалог.")

_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def _key(uid: str) -> str:
    return f"escmoments:{uid}"


def _short(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


async def _load(uid: str) -> list[dict]:
    raw = await get_state(_key(uid))
    try:
        items = json.loads(raw) if raw else []
    except ValueError:
        items = []
    cutoff = now_utc() - MAX_AGE
    return [item for item in items if as_utc(datetime.fromisoformat(item["at"])) >= cutoff][-MAX_MOMENTS:]


def render(items: list[dict], limit: int = 3300) -> str:
    """Текст карточки. Если список не помещается в карточку Telegram, старые моменты отбрасываются (номера остаются по порядку)."""
    for start in range(len(items)):
        shown = items[start:]
        blocks = []
        for number, item in enumerate(shown, 1):
            when = f"{to_business_tz(as_utc(datetime.fromisoformat(item['at']))):%d.%m %H:%M}"
            lines = [f"{number}. {when}" + ("  🤖 оставлено боту" if item.get("kept") else "")]
            if item.get("client"):
                lines.append(f"💬 «{item['client']}»")
            lines.append(f"Почему: {item['reason']}")
            if item.get("question"):
                lines.append(f"❓ Вопрос без ответа в базе: {item['question']}")
            blocks.append("\n".join(lines))
        head = f"Моменты, где нужен менеджер: {len(shown)}" + (f" (ещё {start} ранних не поместились)" if start else "")
        text = head + "\n\n" + "\n\n".join(blocks) + "\n\n" + ACTION_LINE
        if len(text) <= limit:
            return text
    return head + "\n\n" + blocks[-1][:limit - len(head) - len(ACTION_LINE) - 4] + "\n\n" + ACTION_LINE


async def add_moment(uid: str, reason: str, client_text: str = "", question: str | None = None) -> str:
    """Дописывает момент и возвращает текст новой карточки со всеми моментами клиента."""
    async with _locks[uid]:
        items = await _load(uid)
        items.append({"at": now_utc().isoformat(), "reason": _short(reason, REASON_LEN),
                      "client": _short(client_text, CLIENT_QUOTE_LEN), "question": _short(question or "", REASON_LEN), "kept": False})
        items = items[-MAX_MOMENTS:]
        await set_state(_key(uid), json.dumps(items, ensure_ascii=False))
        return render(items)


async def mark_kept(uid: str) -> None:
    """«Оставить боту»: моменты остаются в списке с пометкой."""
    async with _locks[uid]:
        items = await _load(uid)
        if items:
            for item in items:
                item["kept"] = True
            await set_state(_key(uid), json.dumps(items, ensure_ascii=False))


async def clear(uid: str) -> None:
    """Менеджер взял диалог: следующая передача начнёт новую карточку с номера 1."""
    async with _locks[uid]:
        await set_state(_key(uid), "")
