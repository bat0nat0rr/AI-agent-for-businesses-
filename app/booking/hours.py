import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path

from app.core.timeutils import BUSINESS_TZ

log = logging.getLogger(__name__)

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def easter_sunday(year: int) -> date:
    """Пасха по григорианскому календарю (алгоритм Мееса, Джонса и Бутчера)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    j, k = c // 4, c % 4
    m = (a + 11 * h) // 319
    r = (2 * e + 2 * j - k - h + m + 32) % 7
    month = (h - m + r + 90) // 25
    day = (h - m + r + month + 19) % 32
    return date(year, month, day)


@lru_cache(maxsize=16)
def polish_holidays(year: int) -> frozenset[date]:
    """Государственные нерабочие дни Польши: считаются кодом на любой год, список в файле обновлять не нужно.
    24 декабря нерабочий с 2025 года."""
    easter = easter_sunday(year)
    fixed = [(1, 1), (1, 6), (5, 1), (5, 3), (8, 15), (11, 1), (11, 11), (12, 25), (12, 26)]
    if year >= 2025:
        fixed.append((12, 24))
    moving = [easter, easter + timedelta(days=1), easter + timedelta(days=49), easter + timedelta(days=60)]
    return frozenset([date(year, month, day) for month, day in fixed] + moving)


PUBLIC_HOLIDAYS = {"PL": polish_holidays}


@dataclass
class BusinessHours:
    """Рабочие часы владельца. Всё в часовом поясе BUSINESS_TIMEZONE."""
    weekly: dict[str, tuple[time, time] | None] = field(default_factory=lambda: {
        d: ((time(9), time(17)) if i < 5 else None) for i, d in enumerate(_DAYS)})
    breaks: list[tuple[time, time]] = field(default_factory=list)
    holidays: set[date] = field(default_factory=set)        # свои нерабочие дни агентства (отпуск, переезд)
    # Государственные праздники страны считаются кодом: "PL" или "" (не учитывать). В файле часов по умолчанию "PL"
    public_holidays: str = ""
    working_days: set[date] = field(default_factory=set)    # исключения: агентство работает в этот праздник
    slot_minutes: int = 30              # шаг сетки начала записи
    default_duration: int = 60          # длительность услуги по умолчанию, минут
    min_notice_hours: float = 2.0       # раньше чем через столько часов записывать нельзя
    horizon_days: int = 30              # дальше чем на столько дней вперёд не записываем

    def window(self, day: date) -> tuple[datetime, datetime] | None:
        if self.is_holiday(day):
            return None
        span = self.weekly.get(_DAYS[day.weekday()])
        if not span:
            return None
        return (datetime.combine(day, span[0], tzinfo=BUSINESS_TZ), datetime.combine(day, span[1], tzinfo=BUSINESS_TZ))

    def is_holiday(self, day: date) -> bool:
        if day in self.holidays:
            return True
        if day in self.working_days:
            return False
        calendar = PUBLIC_HOLIDAYS.get(self.public_holidays)
        return bool(calendar and day in calendar(day.year))

    def break_intervals(self, day: date) -> list[tuple[datetime, datetime]]:
        return [(datetime.combine(day, a, tzinfo=BUSINESS_TZ), datetime.combine(day, b, tzinfo=BUSINESS_TZ))
                for a, b in self.breaks]


def _t(value: str) -> time:
    hh, mm = value.split(":")
    return time(int(hh), int(mm))


def parse_hours(data: dict) -> BusinessHours:
    hours = BusinessHours()
    if "weekly" in data:
        hours.weekly = {d: None for d in _DAYS}
        for day, span in data["weekly"].items():
            if day not in _DAYS:
                raise ValueError(f"Неизвестный день недели: {day!r}")
            if span:
                start, end = _t(span[0]), _t(span[1])
                if end <= start:
                    raise ValueError(f"Конец рабочего дня раньше начала: {day}")
                hours.weekly[day] = (start, end)
    hours.breaks = [(_t(a), _t(b)) for a, b in data.get("breaks", [])]
    hours.holidays = {date.fromisoformat(d) for d in data.get("holidays", [])}
    hours.working_days = {date.fromisoformat(d) for d in data.get("working_days", [])}
    hours.public_holidays = str(data.get("public_holidays", "PL") or "").upper()
    if hours.public_holidays and hours.public_holidays not in PUBLIC_HOLIDAYS:
        raise ValueError(f"Неизвестный календарь праздников: {hours.public_holidays!r} (доступно: PL или пустая строка)")
    for key in ("slot_minutes", "default_duration", "min_notice_hours", "horizon_days"):
        if key in data:
            setattr(hours, key, data[key])
    if hours.slot_minutes <= 0 or hours.default_duration <= 0:
        raise ValueError("slot_minutes и default_duration должны быть положительными")
    return hours


def load_hours(path: str) -> BusinessHours:
    """Нет файла — рабочие часы по умолчанию (пн–пт 9–17); битый файл — ошибка, чтобы не записывать клиентов вслепую."""
    file = Path(path)
    if not file.exists():
        log.warning("Файл рабочих часов %s не найден: используется график по умолчанию пн–пт 9–17", path)
        return BusinessHours(public_holidays="PL")
    return parse_hours(json.loads(file.read_text(encoding="utf-8")))
