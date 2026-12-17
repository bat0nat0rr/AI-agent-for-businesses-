"""Режим ответов бота: «auto» (отвечает сам), «draft» (ответ приходит владельцу карточкой с кнопками) или «semi»
(полуавтономный: в рабочее время как «draft», в нерабочее время, выходные и праздники как «auto»).
Переключатель в админ-боте (команда /mode) хранится в базе и имеет приоритет над REPLY_MODE из .env."""
import logging
from datetime import datetime

from app.booking.hours import BusinessHours, load_hours
from app.config import settings
from app.core.timeutils import now_utc, to_business_tz
from app.db.repository import get_state, set_state

log = logging.getLogger(__name__)

MODES = ("auto", "semi", "draft")
MODE_TITLES = {"auto": "Автономный", "semi": "Полуавтономный", "draft": "Черновики"}
_KEY = "reply_mode"
_DAY_NAMES = {"mon": "пн", "tue": "вт", "wed": "ср", "thu": "чт", "fri": "пт", "sat": "сб", "sun": "вс"}


async def get_reply_mode() -> str:
    stored = await get_state(_KEY)
    if stored in MODES:
        return stored
    return settings.REPLY_MODE if settings.REPLY_MODE in MODES else "auto"


async def set_reply_mode(mode: str) -> str:
    if mode not in MODES:
        raise ValueError(f"Неизвестный режим: {mode}")
    await set_state(_KEY, mode)
    return mode


# Рабочее время берётся из того же файла, что и запись на встречи (BOOKING_HOURS_FILE): график по дням недели и праздники.
# Файл не читается: возвращаем None, и полуавтономный режим ведёт себя как «Черновики» (осторожный вариант: без кнопки владельца
# клиенту ничего не уходит)
def _hours() -> BusinessHours | None:
    try:
        return load_hours(settings.BOOKING_HOURS_FILE)
    except Exception:
        log.exception("Не удалось прочитать рабочие часы: полуавтономный режим работает как «Черновики»")
        return None


def is_working_time(moment: datetime | None = None, hours: BusinessHours | None = None) -> bool:
    """Рабочее ли сейчас время агентства. Выходной, праздник и время вне рабочего окна нерабочие; перерыв считается рабочим."""
    hours = hours or _hours()
    if hours is None:
        return True
    local = to_business_tz(moment or now_utc())
    window = hours.window(local.date())
    return window is not None and window[0] <= local < window[1]


async def get_effective_mode(moment: datetime | None = None) -> str:
    """Как бот отвечает прямо сейчас: «auto» или «draft». Полуавтономный режим раскрывается по рабочему времени."""
    mode = await get_reply_mode()
    if mode != "semi":
        return mode
    return "draft" if is_working_time(moment) else "auto"


def schedule_text(hours: BusinessHours | None = None) -> str:
    """Рабочий график одной строкой для админ-бота: «пн–пт 09:00–17:00»."""
    hours = hours or _hours()
    if hours is None:
        return "график не прочитан"
    titles = list(_DAY_NAMES.values())
    groups: list[tuple[int, int, tuple]] = []   # (первый день, последний день, окно): соседние дни с одинаковым окном склеиваются
    for index, day in enumerate(_DAY_NAMES):
        span = hours.weekly.get(day)
        if not span:
            continue
        if groups and groups[-1][1] == index - 1 and groups[-1][2] == span:
            groups[-1] = (groups[-1][0], index, span)
        else:
            groups.append((index, index, span))
    if not groups:
        return "рабочих дней нет"
    return ", ".join(
        f"{titles[first] if first == last else titles[first] + '–' + titles[last]} {span[0]:%H:%M}–{span[1]:%H:%M}"
        for first, last, span in groups)
