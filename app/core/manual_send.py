"""Бот не смог написать клиенту (в Telegram Business он пишет только в течение 24 часов после последнего сообщения клиента).
Владелец со своего аккаунта писать может в любое время, поэтому ему приходят два сообщения: что и зачем, и готовый текст,
который удобно скопировать одним нажатием. Пока владелец не подтвердил отправку (кнопка «Я отправил» или отправка того же текста),
сообщение считается ожидающим."""
import json
import re

from app.core.notifications import notify_owner
from app.db import repository as repo


def normalize(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _key(uid: str) -> str:
    return f"manual_pending:{uid}"


async def offer_manual_send(uid: str, text: str, *, purpose: str, booking_id: int | None = None, draft_id: int | None = None) -> bool:
    """Возвращает True, если оба сообщения доставлены владельцу. draft_id: черновик, который не удалось отправить."""
    await repo.set_state(_key(uid), json.dumps({"text": text, "draft_id": draft_id}, ensure_ascii=False))
    info = ("Бот не смог написать этому клиенту: прошло больше 24 часов с его последнего сообщения.\n\n"
            f"📌 Зачем: {purpose}\n\n"
            "👉 Что сделать:\n"
            "1. Скопируйте текст из следующего сообщения (обычное копирование Telegram).\n"
            "2. Откройте чат с клиентом (имя выше кликабельно) и отправьте.\n"
            "3. Нажмите «✅ Я отправил» под этим сообщением.")
    first = await notify_owner(info, kind="manual_info", user_external_id=uid, extra={"booking_id": booking_id} if booking_id else None)
    second = await notify_owner(text, kind="manual_text", user_external_id=uid)
    return bool(first and second)


async def get_pending(uid: str) -> dict | None:
    raw = await repo.get_state(_key(uid))
    return json.loads(raw) if raw else None


async def clear_pending(uid: str) -> None:
    await repo.set_state(_key(uid), "")


def same_text(a: str | None, b: str | None) -> bool:
    return bool(a) and normalize(a) == normalize(b)
