"""Полная выгрузка данных бизнеса: клиенты, переписка, записи. Это данные владельца бизнеса, поэтому здесь телефоны и тексты
сообщений есть полностью. Файл содержит персональные данные клиентов: храните его так же бережно, как базу."""
import csv
import io
import json
import zipfile
from datetime import datetime

from app.core.timeutils import now_utc, to_business_tz
from app.db import repository as repo

README = """Выгрузка данных ИИ-менеджера
Создана: {created}

clients.csv   клиенты: имя, телефон, язык, собранные факты (досье), сводки диалога
messages.csv  вся переписка по времени; «закрытые данные» = да: реплика составлена с открытыми данными CRM
bookings.csv  записи на встречи

Файлы в UTF-8 с BOM, разделитель «;»: открываются в Excel и Google Таблицах.
Время указано по Варшаве. Файл содержит персональные данные клиентов (RODO): храните его в защищённом месте и не пересылайте открыто.
"""


def _dt(value: datetime | None) -> str:
    return f"{to_business_tz(value):%Y-%m-%d %H:%M}" if value else ""


def safe_cell(value):
    """Текст клиента, начинающийся с = + - @, Excel выполнил бы как формулу. Апостроф впереди делает его обычным текстом."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _csv(header: list[str], rows: list[list]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(header)
    writer.writerows([[safe_cell(cell) for cell in row] for row in rows])
    return b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8")


async def build_export_zip() -> bytes:
    users = await repo.export_users()
    names = {u.external_id: (u.name or "") for u in users}
    clients = _csv(
        ["id", "канал", "имя", "телефон", "подтверждённый телефон", "язык", "досье (JSON)", "сводка диалога", "закрытая сводка", "создан"],
        [[u.external_id, u.channel, u.name or "", u.phone or "", u.verified_phone or "", u.language,
          json.dumps(u.dossier or {}, ensure_ascii=False), u.conversation_summary or "", u.conversation_summary_private or "", _dt(u.created_at)]
         for u in users])
    messages = _csv(
        ["клиент (id)", "имя", "время", "кто писал", "текст", "закрытые данные"],
        [[m.user_external_id, names.get(m.user_external_id, ""), _dt(m.created_at),
          "клиент" if m.role == "user" else "бот или владелец", m.content, "да" if m.private else "нет"]
         for m in await repo.export_messages()])
    bookings = _csv(
        ["клиент (id)", "имя", "контакт", "услуга", "начало", "конец", "статус", "примечание"],
        [[b.user_external_id, b.client_name, b.contact, b.service, _dt(b.start_at), _dt(b.end_at), b.status, b.note]
         for b in await repo.export_bookings()])

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.txt", README.format(created=f"{to_business_tz(now_utc()):%Y-%m-%d %H:%M}"))
        archive.writestr("clients.csv", clients)
        archive.writestr("messages.csv", messages)
        archive.writestr("bookings.csv", bookings)
    return buffer.getvalue()
