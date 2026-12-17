import logging

from app.booking.hours import load_hours
from app.booking.service import BookingService, NullStore
from app.config import settings

log = logging.getLogger(__name__)


def build_booking_service() -> BookingService | None:
    """BOOKING_BACKEND=none — запись выключена (None). local — без внешнего календаря, только наша база. google_calendar — Google."""
    backend = settings.BOOKING_BACKEND
    if backend == "none":
        return None
    hours = load_hours(settings.BOOKING_HOURS_FILE)
    if backend == "local":
        return BookingService(NullStore(), hours)
    if backend == "google_calendar":
        if not settings.GOOGLE_CALENDAR_ID or not settings.GOOGLE_SERVICE_ACCOUNT_FILE:
            raise SystemExit("BOOKING_BACKEND=google_calendar: задайте GOOGLE_CALENDAR_ID и GOOGLE_SERVICE_ACCOUNT_FILE")
        from app.booking.google_calendar import GoogleCalendarStore
        return BookingService(GoogleCalendarStore(settings.GOOGLE_CALENDAR_ID, settings.GOOGLE_SERVICE_ACCOUNT_FILE), hours)
    raise SystemExit(f"BOOKING_BACKEND должен быть none, local или google_calendar, сейчас: {backend!r}")
