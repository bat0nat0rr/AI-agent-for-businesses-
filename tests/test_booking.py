import asyncio
from datetime import datetime, time, timedelta

from app.booking.hours import BusinessHours, parse_hours
from app.booking.service import BookingError, BookingService, NullStore
from app.core.timeutils import BUSINESS_TZ, now_utc
from app.db import repository as repo
from tests.support import DBTestCase


class FakeCalendar:
    def __init__(self):
        self.events: dict[str, tuple] = {}
        self.external_busy: list[tuple[datetime, datetime]] = []
        self.fail = False
        self._n = 0

    async def busy(self, start, end):
        return list(self.external_busy)

    async def create_event(self, summary, start, end, description):
        if self.fail:
            raise RuntimeError("calendar down")
        self._n += 1
        self.events[f"e{self._n}"] = (summary, start, end)
        return f"e{self._n}"

    async def delete_event(self, event_id):
        if self.fail:
            raise RuntimeError("calendar down")
        self.events.pop(event_id, None)


def next_weekday(weekday: int = 1, days_ahead: int = 5) -> datetime:
    """Ближайший будущий день недели (0=пн) не раньше чем через days_ahead дней, в поясе бизнеса."""
    day = (now_utc() + timedelta(days=days_ahead)).astimezone(BUSINESS_TZ).date()
    while day.weekday() != weekday:
        day += timedelta(days=1)
    return datetime.combine(day, time(0), tzinfo=BUSINESS_TZ)


def at(day: datetime, hh: int, mm: int = 0) -> datetime:
    return day.replace(hour=hh, minute=mm)


class HoursTests(DBTestCase):
    def test_parse_and_validate(self):
        hours = parse_hours({"weekly": {"mon": ["10:00", "14:00"]}, "breaks": [["12:00", "12:30"]],
                             "holidays": ["2026-11-11"], "slot_minutes": 15})
        self.assertIsNone(hours.weekly["tue"])
        self.assertEqual(hours.slot_minutes, 15)
        with self.assertRaises(ValueError):
            parse_hours({"weekly": {"mon": ["14:00", "10:00"]}})
        with self.assertRaises(ValueError):
            parse_hours({"weekly": {"xyz": ["10:00", "11:00"]}})


class BookingServiceTests(DBTestCase):
    def setUp(self):
        super().setUp()
        self.cal = FakeCalendar()
        self.hours = BusinessHours(breaks=[(time(13), time(14))])
        self.svc = BookingService(self.cal, self.hours)
        self.day = next_weekday(1)       # вторник

    async def test_free_slots_respect_hours_breaks_and_external_busy(self):
        self.cal.external_busy = [(at(self.day, 9).astimezone(), at(self.day, 10).astimezone())]
        slots = (await self.svc.free_slots(self.day.date(), days=1, limit_per_day=0))[self.day.date().isoformat()]
        self.assertNotIn("09:00", slots)
        self.assertNotIn("09:30", slots)        # пересекается с занятым 9–10
        self.assertIn("10:00", slots)
        self.assertNotIn("12:30", slots)        # час встречи залез бы в перерыв
        self.assertNotIn("13:00", slots)
        self.assertIn("14:00", slots)
        self.assertNotIn("16:30", slots)        # не помещается до 17:00

    async def test_weekend_and_holiday_have_no_slots(self):
        saturday = next_weekday(5)
        self.assertEqual(await self.svc.free_slots(saturday.date(), days=1), {})
        self.hours.holidays.add(self.day.date())
        self.assertEqual(await self.svc.free_slots(self.day.date(), days=1), {})

    async def test_book_creates_event_and_blocks_the_slot(self):
        booking = await self.svc.book("u1", "Анна", "+48123", "Консультация", at(self.day, 10))
        self.assertEqual(booking.status, "confirmed")
        self.assertEqual(len(self.cal.events), 1)
        slots = (await self.svc.free_slots(self.day.date(), days=1, limit_per_day=0))[self.day.date().isoformat()]
        self.assertNotIn("10:00", slots)
        self.assertNotIn("10:30", slots)
        self.assertIn("11:00", slots)

    async def test_double_booking_is_refused(self):
        await self.svc.book("u1", "Анна", "", "Консультация", at(self.day, 10))
        with self.assertRaises(BookingError):
            await self.svc.book("u2", "Борис", "", "Консультация", at(self.day, 10, 30))

    async def test_simultaneous_requests_book_only_one(self):
        results = await asyncio.gather(
            self.svc.book("u1", "А", "", "x", at(self.day, 11)), self.svc.book("u2", "Б", "", "x", at(self.day, 11)),
            return_exceptions=True)
        self.assertEqual(sum(isinstance(r, BookingError) for r in results), 1)
        self.assertEqual(len(self.cal.events), 1)

    async def test_outside_hours_and_past_are_refused(self):
        with self.assertRaises(BookingError):
            await self.svc.book("u1", "А", "", "x", at(self.day, 7))
        with self.assertRaises(BookingError):
            await self.svc.book("u1", "А", "", "x", at(self.day, 13, 30))       # перерыв
        with self.assertRaises(BookingError):
            await self.svc.book("u1", "А", "", "x", now_utc() - timedelta(days=1))
        with self.assertRaises(BookingError):
            await self.svc.book("u1", "А", "", "x", at(next_weekday(1, 60), 10))   # дальше горизонта

    async def test_calendar_outage_saves_failed_booking_for_owner(self):
        self.cal.fail = True
        booking = await self.svc.book("u1", "Анна", "", "x", at(self.day, 10))
        self.assertEqual(booking.status, "failed")
        self.assertIn("Календарь недоступен", booking.note)

    async def test_cancel_deletes_event_and_frees_slot(self):
        booking = await self.svc.book("u1", "Анна", "", "x", at(self.day, 10))
        await self.svc.cancel(booking.id)
        self.assertEqual(self.cal.events, {})
        slots = (await self.svc.free_slots(self.day.date(), days=1, limit_per_day=0))[self.day.date().isoformat()]
        self.assertIn("10:00", slots)
        with self.assertRaises(BookingError):
            await self.svc.cancel(booking.id)

    async def test_cancel_keeps_booking_when_calendar_is_down(self):
        booking = await self.svc.book("u1", "Анна", "", "x", at(self.day, 10))
        self.cal.fail = True
        with self.assertRaises(BookingError):
            await self.svc.cancel(booking.id)
        self.assertEqual((await repo.get_booking(booking.id)).status, "confirmed")

    async def test_reschedule_flow_confirm(self):
        booking = await self.svc.book("u1", "Анна", "", "x", at(self.day, 10))
        awaiting = await self.svc.propose_reschedule(booking.id, at(self.day, 15))
        self.assertEqual(awaiting.status, "awaiting")
        slots = (await self.svc.free_slots(self.day.date(), days=1, limit_per_day=0))[self.day.date().isoformat()]
        self.assertNotIn("15:00", slots)         # предложенное время придержано
        self.assertNotIn("10:00", slots)         # старое тоже пока за клиентом
        done = await self.svc.confirm_reschedule(booking.id)
        self.assertEqual(done.status, "confirmed")
        self.assertEqual(done.start_at.replace(tzinfo=None), at(self.day, 15).astimezone(tz=None).astimezone(
            __import__("datetime").timezone.utc).replace(tzinfo=None))
        self.assertEqual(len(self.cal.events), 1)
        slots = (await self.svc.free_slots(self.day.date(), days=1, limit_per_day=0))[self.day.date().isoformat()]
        self.assertIn("10:00", slots)

    async def test_reschedule_decline_keeps_old_time(self):
        booking = await self.svc.book("u1", "Анна", "", "x", at(self.day, 10))
        await self.svc.propose_reschedule(booking.id, at(self.day, 15))
        back = await self.svc.decline_reschedule(booking.id)
        self.assertEqual(back.status, "confirmed")
        self.assertIsNone(back.proposed_start)
        self.assertEqual(len(self.cal.events), 1)

    async def test_reschedule_to_busy_time_is_refused(self):
        a = await self.svc.book("u1", "А", "", "x", at(self.day, 10))
        await self.svc.book("u2", "Б", "", "x", at(self.day, 15))
        with self.assertRaises(BookingError):
            await self.svc.propose_reschedule(a.id, at(self.day, 15))

    async def test_null_store_still_prevents_double_booking(self):
        svc = BookingService(NullStore(), self.hours)
        await svc.book("u1", "А", "", "x", at(self.day, 10))
        with self.assertRaises(BookingError):
            await svc.book("u2", "Б", "", "x", at(self.day, 10))
