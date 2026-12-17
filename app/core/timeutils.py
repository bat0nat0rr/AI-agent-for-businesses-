from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.config import settings

BUSINESS_TZ = ZoneInfo(settings.BUSINESS_TIMEZONE)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# SQLite не хранит часовой пояс: из базы datetime приходит "наивным", но значение в нём всегда UTC
def as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_business_tz(dt: datetime) -> datetime:
    return as_utc(dt).astimezone(BUSINESS_TZ)


def business_today_iso(now: datetime | None = None) -> str:
    return to_business_tz(now or now_utc()).date().isoformat()


# Начало текущих календарных суток по Варшаве, выраженное в UTC (для сравнения с created_at в БД)
def business_day_start_utc(now: datetime | None = None) -> datetime:
    local = to_business_tz(now or now_utc())
    midnight = datetime.combine(local.date(), datetime.min.time(), tzinfo=BUSINESS_TZ)
    return midnight.astimezone(timezone.utc)


def hours_ago(hours: float, now: datetime | None = None) -> datetime:
    return (now or now_utc()) - timedelta(hours=hours)


_MONTHS_RU = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")
_WEEKDAYS_FULL_RU = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")


def human_date(dt: datetime) -> str:
    """«понедельник, 9 ноября» (без года). Модель переводит на язык клиента."""
    local = to_business_tz(dt)
    return f"{_WEEKDAYS_FULL_RU[local.weekday()]}, {local.day} {_MONTHS_RU[local.month - 1]}"


def human_when(dt: datetime) -> str:
    """«понедельник, 9 ноября, 10:30»."""
    return f"{human_date(dt)}, {to_business_tz(dt):%H:%M}"
