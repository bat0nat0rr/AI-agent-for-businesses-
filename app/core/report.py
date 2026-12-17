"""Недельный отчёт владельцу и выгрузка обращений в CSV.

В отчёт и CSV не попадают тексты сообщений и телефоны: только счётчики и имя клиента, чтобы владелец видел, к кому относится строка.
Полная выгрузка данных клиента (с телефонами и перепиской) делается отдельно: app/core/export.py."""
import csv
import io
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.booking.hours import BusinessHours, load_hours
from app.config import settings
from app.core.events import EVENT_TITLES
from app.core.notifications import notify_owner
from app.core.timeutils import now_utc, to_business_tz
from app.db import repository as repo

log = logging.getLogger(__name__)

VOICE_PREFIX = "[Голосовое сообщение]"
NO_NAME = "не назвал"
WEEKLY_KEY = "weekly_report_sent"
WEEKLY_HOUR = 9           # понедельник, не раньше этого часа по Варшаве

STATUS_TITLES = {
    "processed": "ответил бот",
    "pending": "ждёт ответа",
    "drafted": "черновик ждёт вашего решения",
    "paused_logged": "бот молчал (диалог вели вы или была пауза)",
    "failed": "сбой, ответа нет",
}


HELP_TEXT = ("ℹ️ Что есть что:\n"
             "• Отчёт (/report) — эти цифры за 7 дней, приходит и сам по понедельникам.\n"
             "• 📎 CSV обращений — таблица «кто и когда писал» для Excel. Без текстов сообщений и без телефонов: подходит для анализа.\n"
             "• 📤 Полная выгрузка (/export) — архив со ВСЕМИ данными: клиенты с телефонами, вся переписка, записи. "
             "Нужна для резервной копии или если решите уйти. Хранить бережно.")


def _hours() -> BusinessHours:
    try:
        return load_hours(settings.BOOKING_HOURS_FILE)
    except Exception:
        log.exception("Не удалось прочитать рабочие часы, отчёт считает по графику по умолчанию")
        return BusinessHours()


def is_outside_hours(moment: datetime, hours: BusinessHours) -> bool:
    """Выходной, праздник или время вне рабочего окна (перерыв считается рабочим временем)."""
    local = to_business_tz(moment)
    window = hours.window(local.date())
    return window is None or not (window[0] <= local < window[1])


@dataclass
class Report:
    start: datetime
    end: datetime
    inquiries: int = 0
    outside: int = 0
    voice: int = 0
    clients: int = 0
    new_clients: int = 0
    prev_inquiries: int = 0
    prev_outside: int = 0
    events: dict[str, int] = field(default_factory=dict)
    bookings: dict[str, int] = field(default_factory=dict)
    events_since: datetime | None = None


async def _inbox_stats(start: datetime, end: datetime, hours: BusinessHours) -> tuple[int, int, int, int]:
    rows = await repo.report_inbox_rows(start, end)
    outside = sum(1 for row in rows if is_outside_hours(row.received_at, hours))
    voice = sum(1 for row in rows if (row.text or "").startswith(VOICE_PREFIX))
    return len(rows), outside, voice, len({row.user_external_id for row in rows})


async def build_report(end: datetime | None = None, days: int = 7) -> Report:
    end = end or now_utc()
    start = end - timedelta(days=days)
    hours = _hours()
    report = Report(start=start, end=end)
    report.inquiries, report.outside, report.voice, report.clients = await _inbox_stats(start, end, hours)
    report.prev_inquiries, report.prev_outside, _, _ = await _inbox_stats(start - timedelta(days=days), start, hours)
    report.new_clients = await repo.count_new_users(start, end)
    report.events = await repo.count_events_by_kind(start, end)
    report.bookings = await repo.count_bookings_by_status(start, end)
    report.events_since = await repo.first_event_time()
    return report


def _delta(current: int, previous: int) -> str:
    if not previous:
        return ""
    sign = "+" if current >= previous else ""
    return f" (неделей раньше: {previous}, {sign}{current - previous})"


def format_report(report: Report) -> str:
    start, end = to_business_tz(report.start), to_business_tz(report.end)
    share = f" ({round(100 * report.outside / report.inquiries)}%)" if report.inquiries else ""
    lines = [
        f"Период: {start:%d.%m %H:%M} – {end:%d.%m %H:%M}",
        "",
        f"Обращений: {report.inquiries}{_delta(report.inquiries, report.prev_inquiries)}",
        f"  вне рабочих часов: {report.outside}{share}",
        f"  голосовых: {report.voice}",
        f"Клиентов писало: {report.clients}, из них новых: {report.new_clients}",
    ]
    if report.events:
        lines += ["", "Что делал бот и что делали Вы:"]
        lines += [f"  {title}: {report.events[kind]}" for kind, title in EVENT_TITLES.items() if report.events.get(kind)]
    if report.bookings:
        parts = {"held": "ждут Вашего ответа клиенту", "confirmed": "подтверждено", "awaiting": "ждут ответа на перенос", "failed": "не записаны в календарь", "cancelled": "отменено"}
        lines += ["", "Записи, созданные за период: " + ", ".join(f"{parts.get(k, k)} {v}" for k, v in report.bookings.items())]
    if report.events_since and to_business_tz(report.events_since) > start:
        lines += ["", f"События (ответы бота, передачи, Ваши действия) записываются с {to_business_tz(report.events_since):%d.%m %H:%M}: "
                      f"за более ранний период их нет."]
    lines += ["", "Сколько обращений бот «спас», этот отчёт не измеряет: он показывает, сколько их было и что с ними произошло."]
    lines += ["", HELP_TEXT]
    return "\n".join(lines)


async def build_csv(start: datetime, end: datetime) -> bytes:
    """Одна строка на обращение. Без текста сообщений и телефонов; кодировка и разделитель под Excel (UTF-8 с BOM, «;»)."""
    hours = _hours()
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["время", "клиент", "канал", "вне рабочих часов", "тип", "статус"])
    for row in await repo.report_inbox_rows(start, end):
        writer.writerow([
            f"{to_business_tz(row.received_at):%Y-%m-%d %H:%M}",
            (row.name or "").strip() or NO_NAME,
            row.channel,
            "да" if is_outside_hours(row.received_at, hours) else "нет",
            "голосовое" if (row.text or "").startswith(VOICE_PREFIX) else "текст",
            STATUS_TITLES.get(row.status, row.status),
        ])
    return b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8")


def csv_filename(report: Report) -> str:
    return f"obrascheniya-{to_business_tz(report.start):%Y%m%d}-{to_business_tz(report.end):%Y%m%d}.csv"


async def send_weekly_report_if_due(now: datetime | None = None) -> bool:
    """Понедельник, 9:00 и позже по Варшаве, один раз за день. Отметка только после доставки: потерянный отчёт повторится."""
    now = now or now_utc()
    local = to_business_tz(now)
    if local.weekday() != 0 or local.hour < WEEKLY_HOUR:
        return False
    today = local.date().isoformat()
    if await repo.get_state(WEEKLY_KEY) == today:
        return False
    delivered = await notify_owner(format_report(await build_report(now)), kind="report")
    if delivered:
        await repo.set_state(WEEKLY_KEY, today)
    return bool(delivered)
