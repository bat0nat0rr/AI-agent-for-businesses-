"""Перенос прежней переписки клиента в базу бота (при персонализации под агентство).

Источник: экспорт чата из Telegram Desktop (Настройки, Продвинутые, «Экспорт данных Telegram», формат JSON) или готовый список реплик.
Бот получает от Telegram только новые сообщения, историю чатов до подключения он прочитать не может, поэтому прежнюю переписку
загружает владелец. Загруженные реплики попадают в историю и сводку клиента, и бот отвечает с учётом прежних договорённостей.

Все загруженные реплики помечаются закрытыми (private): в них могут быть данные дела, и если владелец снимет подтверждение личности,
модель их не увидит. Клиента, чей номер есть в таблице CRM, сразу считаем подтверждённым."""
import csv
import logging
from datetime import datetime, timezone
from typing import Iterable, Optional

from sqlalchemy import delete, func, select

from app.core.timeutils import BUSINESS_TZ
from app.db.base import async_session
from app.db.models import MessageHistory, User
from app.db.repository import get_or_create_user, set_verified_phone
from app.knowledge import business_data
from app.knowledge.business_data import find_client_in_business_crm, normalize_phone

log = logging.getLogger(__name__)

CRM_COLUMNS = ["phone", "client_name", "service_name", "case_number", "current_stage", "next_action_date", "unpaid_balance_pln",
               "manager_notes", "client_type", "company_name", "email", "old_client", "telegram_id"]
TEST_TAG = "[ТЕСТ-ИМПОРТ]"        # метка строк CRM и клиентов, созданных для проверки: по ней их удаляет seed-demo --remove


def _flatten(text) -> str:
    """Текст сообщения в экспорте Telegram: строка или список кусков (строки и словари {type, text})."""
    if isinstance(text, str):
        return text
    parts = []
    for item in text or []:
        parts.append(item if isinstance(item, str) else str(item.get("text", "")))
    return "".join(parts)


def _parse_date(value: str) -> datetime:
    """Дата из экспорта (без часового пояса, по времени компьютера владельца) -> UTC. Часовой пояс агентства: Варшава."""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=BUSINESS_TZ).astimezone(timezone.utc)
    return moment.astimezone(timezone.utc)


def parse_telegram_export(data: dict, client_id: str | int) -> list[dict]:
    """Реплики одного чата из JSON-экспорта Telegram Desktop: [{role, content, created_at}] от старых к новым.
    Сообщения клиента (from_id == user<client_id>) получают роль user, всё остальное (владелец и бот агентства) роль assistant.
    Служебные записи пропускаются; вложения без подписи превращаются в короткую пометку."""
    if "messages" not in data:
        raise ValueError("В файле нет списка messages: нужен экспорт одного личного чата в формате JSON")
    client_key = f"user{client_id}"
    rows = []
    for item in data["messages"]:
        if item.get("type") != "message":
            continue
        role = "user" if str(item.get("from_id", "")) == client_key else "assistant"
        text = _flatten(item.get("text")).strip()
        if not text:
            kind = ("фото" if item.get("photo") else "голосовое сообщение" if item.get("media_type") == "voice_message"
                    else "видео" if item.get("media_type") in ("video_file", "video_message") else "файл" if item.get("file") else "")
            if not kind:
                continue
            text = f"[Клиент прислал {kind}]" if role == "user" else f"[Агентство отправило {kind}]"
        rows.append({"role": role, "content": text, "created_at": _parse_date(item["date"])})
    rows.sort(key=lambda r: r["created_at"])
    return rows


async def count_messages(uid: str) -> int:
    async with async_session() as session:
        return int((await session.execute(
            select(func.count(MessageHistory.id)).where(MessageHistory.user_external_id == uid))).scalar_one())


async def import_client(uid: str, rows: Iterable[dict], *, name: Optional[str] = None, language: str = "ru", channel: str = "telegram",
                        phone: Optional[str] = None, append: bool = False) -> dict:
    """Создаёт клиента (если его нет), добавляет реплики и, если указан телефон из таблицы CRM, подтверждает личность.
    У клиента уже есть реплики: без append=True ничего не делаем (повторный запуск не должен удвоить историю).
    Возвращает {created, messages, verified}."""
    rows = list(rows)
    digits = normalize_phone(phone) if phone else ""
    if phone and (not digits or find_client_in_business_crm(digits) is None):
        raise ValueError("Телефон не найден в таблице клиентов (CRM): сначала добавьте клиента в таблицу, иначе подтвердить личность нельзя")
    existing = await count_messages(uid)
    if existing and not append:
        raise ValueError(f"У клиента {uid} уже есть {existing} реплик. Повторная загрузка удвоила бы историю: используйте append=True")
    user = await get_or_create_user(uid, channel)
    async with async_session() as session:
        record = (await session.execute(select(User).where(User.external_id == uid))).scalar_one()
        if name:
            record.name = name
        record.language = language or record.language
        for row in rows:
            session.add(MessageHistory(user_external_id=uid, role=row["role"], content=row["content"], private=True,
                                       created_at=row["created_at"]))
        await session.commit()
    if digits:
        await set_verified_phone(uid, digits)
    return {"created": user is not None, "messages": len(rows), "verified": bool(digits)}


async def delete_client(uid: str) -> None:
    """Удаляет клиента и его реплики (для демо-клиентов, созданных для проверки)."""
    async with async_session() as session:
        await session.execute(delete(MessageHistory).where(MessageHistory.user_external_id == uid))
        await session.execute(delete(User).where(User.external_id == uid))
        await session.commit()


# ---- Таблица CRM: строки для проверки ----

def _read_crm() -> list[dict]:
    path = business_data.CRM_CLIENTS_FILE
    if not path.exists():
        return []
    with open(path, mode="r", encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def _write_crm(rows: list[dict]) -> None:
    path = business_data.CRM_CLIENTS_FILE
    with open(path, mode="w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=CRM_COLUMNS, extrasaction="ignore", lineterminator="\r\n")
        writer.writeheader()
        writer.writerows(rows)
    business_data._CRM_CACHE["mtime"] = None      # следующее чтение возьмёт файл заново


def upsert_crm_rows(new_rows: list[dict]) -> int:
    """Добавляет строки в таблицу CRM или заменяет строку с тем же номером. Возвращает число записанных строк."""
    rows = _read_crm()
    index = {normalize_phone(r.get("phone")): i for i, r in enumerate(rows)}
    for row in new_rows:
        key = normalize_phone(row["phone"])
        full = {column: row.get(column, "") for column in CRM_COLUMNS}
        if key in index:
            rows[index[key]] = full
        else:
            index[key] = len(rows)
            rows.append(full)
    _write_crm(rows)
    return len(new_rows)


def remove_tagged_crm_rows() -> int:
    """Удаляет строки CRM с меткой TEST_TAG (созданные для проверки). Возвращает число удалённых."""
    rows = _read_crm()
    kept = [r for r in rows if TEST_TAG not in (r.get("manager_notes") or "")]
    if len(kept) != len(rows):
        _write_crm(kept)
    return len(rows) - len(kept)
