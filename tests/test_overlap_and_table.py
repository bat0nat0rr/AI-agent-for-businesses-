"""Перенос на время, пересекающееся с собственной записью клиента; таблица свободного времени на любое сообщение; кэш календаря."""
import json
from datetime import time

from app.booking.hours import BusinessHours
from app.booking.service import BookingError, BookingService
from app.core import llm_engine, tools
from app.core.timeutils import to_business_tz
from app.db import repository as repo
from tests.support import DBTestCase
from tests.test_booking import FakeCalendar, at, next_weekday


class GoogleLikeCalendar(FakeCalendar):
    """Как настоящий Google: занятое время включает и события, созданные самим ботом."""

    def __init__(self):
        super().__init__()
        self.busy_calls = 0

    async def busy(self, start, end):
        self.busy_calls += 1
        return [(s, e) for _, s, e in self.events.values()] + list(self.external_busy)


class OverlapMoveTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cal = GoogleLikeCalendar()
        self.svc = BookingService(self.cal, BusinessHours(breaks=[(time(13), time(14))]))
        self.day = next_weekday(1)
        tools.set_booking_service(self.svc)
        self.addCleanup(tools.set_booking_service, None)
        await repo.get_or_create_user("u1", "telegram")
        self.booking = await self.svc.book("u1", "Анна", "+48 555 111 222", "x", at(self.day, 10))

    async def test_client_moves_to_a_time_overlapping_own_booking(self):
        moved = await self.svc.move(self.booking.id, at(self.day, 10, 30))
        self.assertEqual(to_business_tz(moved.start_at).strftime("%H:%M"), "10:30")
        self.assertEqual(len(self.cal.events), 1)                          # в календаре по-прежнему одно событие

    async def test_owner_proposal_may_overlap_own_booking(self):
        proposed = await self.svc.propose_reschedule(self.booking.id, at(self.day, 10, 30))
        self.assertEqual(proposed.status, "awaiting")

    async def test_other_clients_booking_still_blocks_the_move(self):
        await repo.get_or_create_user("u2", "telegram")
        await self.svc.book("u2", "Борис", "+48 555 111 333", "x", at(self.day, 11))
        with self.assertRaises(BookingError):
            await self.svc.move(self.booking.id, at(self.day, 10, 30))      # 10:30-11:30 задевает чужую запись на 11:00

    async def test_table_for_a_moving_client_shows_overlapping_starts_but_not_the_current_one(self):
        key = self.day.date().isoformat()
        plain = (await self.svc.free_slots(self.day.date(), days=1, limit_per_day=0))[key]
        mine = (await self.svc.free_slots(self.day.date(), days=1, limit_per_day=0, for_booking=self.booking.id))[key]
        self.assertNotIn("10:30", plain)
        self.assertIn("10:30", mine)
        self.assertIn("09:30", mine)
        self.assertNotIn("10:00", mine)                                     # на то же самое время переносить нечего

    async def test_free_slots_tool_uses_the_clients_own_booking(self):
        result = json.loads(await tools.execute_tool_call(
            "get_free_slots", {"date_from": self.day.date().isoformat(), "days": 1}, {"uid": "u1"}))
        self.assertIn("10:30", result["available"][self.day.date().isoformat()])


class CalendarTableAlwaysTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cal = GoogleLikeCalendar()
        self.svc = BookingService(self.cal, BusinessHours())
        tools.set_booking_service(self.svc)
        self.addCleanup(tools.set_booking_service, None)

    async def test_table_is_given_for_any_message_in_any_language(self):
        for text in ("Добрий день", "Mam pytanie o cenę", "у середу зможете?", "ok"):
            note = await llm_engine._calendar_note(text, llm_engine.now_utc())
            self.assertIn("СВОБОДНОЕ ВРЕМЯ ДЛЯ ЗАПИСИ", note)

    async def test_no_table_when_booking_is_off(self):
        tools.set_booking_service(None)
        self.assertEqual(await llm_engine._calendar_note("Добрий день", llm_engine.now_utc()), "")

    async def test_calendar_is_asked_once_for_repeated_tables_but_always_fresh_when_booking(self):
        now = llm_engine.now_utc()
        await llm_engine._calendar_note("а", now)
        await llm_engine._calendar_note("б", now)
        self.assertEqual(self.cal.busy_calls, 1)                            # второй раз взято из кэша на 90 секунд
        before = self.cal.busy_calls
        await self.svc.book("u1", "Анна", "+48 555 111 222", "x", at(next_weekday(1), 10))
        self.assertGreater(self.cal.busy_calls, before)                     # запись проверяет настоящий календарь, не кэш
