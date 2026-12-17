import json
from datetime import time

from openai.lib._parsing._completions import validate_input_tools

from app.booking.hours import BusinessHours
from app.booking.service import BookingService
from app.core import tools
from app.core.timeutils import as_utc
from app.db import repository as repo
from tests.support import DBTestCase
from tests.test_booking import FakeCalendar, at, next_weekday


class BookingToolsTests(DBTestCase):
    def setUp(self):
        super().setUp()
        self.cal = FakeCalendar()
        self.svc = BookingService(self.cal, BusinessHours(breaks=[(time(13), time(14))]))
        tools.set_booking_service(self.svc)
        self.addCleanup(tools.set_booking_service, None)
        self.events: list[tuple] = []

        async def listener(event, booking):
            self.events.append((event, booking.status))

        tools.booking_listeners.append(listener)
        self.addCleanup(tools.booking_listeners.remove, listener)
        self.day = next_weekday(1)
        self.ctx = {"uid": "u1"}

    async def call(self, name, args, ctx=None):
        return json.loads(await tools.execute_tool_call(name, args, ctx or self.ctx))

    def test_tool_sets_are_strict(self):
        validate_input_tools(tools.build_tools(False))
        validate_input_tools(tools.build_tools(True))
        names = [t["function"]["name"] for t in tools.build_tools(False)]
        self.assertEqual(names, ["get_free_slots", "book_appointment", "reschedule_appointment", "cancel_my_appointment"])
        self.assertIn("answer_reschedule", [t["function"]["name"] for t in tools.build_tools(True)])

    def test_without_service_only_legacy_stub(self):
        tools.set_booking_service(None)
        self.assertEqual(tools.build_tools(True), tools.tools_schema)

    async def test_free_slots_then_book(self):
        day = self.day.date().isoformat()
        slots = await self.call("get_free_slots", {"date_from": day, "days": 1})
        self.assertIn("10:00", slots["available"][day])
        res = await self.call("book_appointment", {"client_name": "Анна", "contact": "+48 555 111 222", "service": "замена водительских прав",
                                                   "date": day, "time": "10:00"})
        self.assertTrue(res["booked"])
        self.assertEqual(self.events, [("booked", "confirmed")])
        again = await self.call("book_appointment", {"client_name": "Борис", "contact": "+48 555 111 222", "service": "x", "date": day, "time": "10:00"},
                                {"uid": "u2"})
        self.assertFalse(again["booked"])
        self.assertIn("reason", again)

    async def test_calendar_failure_is_reported_honestly(self):
        self.cal.fail = True
        day = self.day.date().isoformat()
        res = await self.call("book_appointment", {"client_name": "А", "contact": "+48 555 111 222", "service": "x", "date": day, "time": "10:00"})
        self.assertFalse(res["booked"])
        self.assertEqual(self.events, [("failed", "failed")])

    async def test_bad_date_returns_error_not_exception(self):
        res = await self.call("book_appointment", {"client_name": "А", "contact": "+48 555 111 222", "service": "x", "date": "вчера", "time": "10"})
        self.assertIn("error", res)
        res = await self.call("get_free_slots", {"date_from": "завтра", "days": 3})
        self.assertIn("error", res)

    async def test_uid_comes_from_context_not_from_model(self):
        day = self.day.date().isoformat()
        await self.call("book_appointment", {"client_name": "А", "contact": "+48 555 111 222", "service": "x", "date": day, "time": "10:00"})
        booking = (await repo.list_bookings(("confirmed",)))[0][0]
        self.assertEqual(booking.user_external_id, "u1")

    async def test_answer_reschedule(self):
        booking = await self.svc.book("u1", "А", "", "x", at(self.day, 10))
        await self.svc.propose_reschedule(booking.id, at(self.day, 15))
        res = await self.call("answer_reschedule", {"accepted": True})
        self.assertTrue(res["done"])
        self.assertEqual((await repo.get_booking(booking.id)).status, "confirmed")
        self.assertEqual(self.events, [("accepted", "confirmed")])
        self.assertIn("error", await self.call("answer_reschedule", {"accepted": False}))   # ждать больше нечего

    async def test_answer_reschedule_decline(self):
        booking = await self.svc.book("u1", "А", "", "x", at(self.day, 10))
        await self.svc.propose_reschedule(booking.id, at(self.day, 15))
        await self.call("answer_reschedule", {"accepted": False})
        self.assertEqual(self.events, [("declined", "confirmed")])

    async def test_other_clients_awaiting_booking_is_not_touched(self):
        booking = await self.svc.book("u2", "Б", "", "x", at(self.day, 10))
        await self.svc.propose_reschedule(booking.id, at(self.day, 15))
        self.assertIn("error", await self.call("answer_reschedule", {"accepted": True}))       # u1: у него ничего не ждёт
        self.assertEqual((await repo.get_booking(booking.id)).status, "awaiting")

    async def book_for_u1(self, hour=10):
        day = self.day.date().isoformat()
        res = await self.call("book_appointment", {"client_name": "Анна", "contact": "+48 555 111 222", "service": "замена прав", "date": day, "time": f"{hour}:00"})
        self.assertTrue(res["booked"])
        self.events.clear()
        return day

    async def test_client_moves_own_booking_to_a_free_time(self):
        day = await self.book_for_u1(10)
        res = await self.call("reschedule_appointment", {"date": day, "time": "15:00"})
        self.assertTrue(res["booked"])
        self.assertTrue(res["rescheduled"])
        booking = (await repo.list_bookings(("confirmed",)))[0][0]
        self.assertEqual(as_utc(booking.start_at), as_utc(at(self.day, 15)))
        self.assertEqual((await repo.list_bookings(("confirmed",)))[1], 1)           # запись одна, не две
        self.assertEqual(self.events, [("rescheduled", "confirmed")])
        self.assertEqual(len(self.cal.events), 1)                                    # старое событие убрано, новое создано

    async def test_move_to_a_busy_time_keeps_the_old_booking(self):
        day = await self.book_for_u1(10)
        await self.svc.book("u2", "Б", "+48 555 000 000", "x", at(self.day, 15))
        res = await self.call("reschedule_appointment", {"date": day, "time": "15:00"})
        self.assertFalse(res["booked"])
        self.assertIn("недоступно", res["reason"])
        self.assertEqual(self.events, [])

    async def test_move_without_a_booking_is_refused(self):
        res = await self.call("reschedule_appointment", {"date": self.day.date().isoformat(), "time": "15:00"})
        self.assertFalse(res["booked"])

    async def test_calendar_failure_on_move_keeps_the_old_time(self):
        day = await self.book_for_u1(10)
        self.cal.fail = True
        res = await self.call("reschedule_appointment", {"date": day, "time": "15:00"})
        self.assertFalse(res["booked"])
        booking = (await repo.list_bookings(("confirmed",)))[0][0]
        self.assertEqual(as_utc(booking.start_at), as_utc(at(self.day, 10)))

    async def test_move_in_draft_mode_waits_for_the_owner_to_send_the_reply(self):
        day = await self.book_for_u1(10)
        res = await self.call("reschedule_appointment", {"date": day, "time": "15:00"}, {"uid": "u1", "hold": True})
        self.assertTrue(res["booked"])
        self.assertTrue(res["pending_move"])
        self.assertNotIn("needs_human_escalation=true", json.dumps(res, ensure_ascii=False))
        self.assertEqual(self.events, [])     # календарь не тронут, события «перенесена» нет
        booking = (await repo.list_bookings(("confirmed",)))[0][0]
        self.assertEqual(as_utc(booking.start_at), as_utc(at(self.day, 10)))
        self.assertEqual(res["move_booking_id"], booking.id)

    async def test_move_in_draft_mode_to_busy_time_is_refused_at_once(self):
        day = await self.book_for_u1(10)
        res = await self.call("reschedule_appointment", {"date": day, "time": "13:00"}, {"uid": "u1", "hold": True})   # перерыв
        self.assertFalse(res["booked"])

    async def test_client_cancels_own_booking_and_the_calendar_event_is_removed(self):
        await self.book_for_u1(10)
        self.assertEqual(len(self.cal.events), 1)
        res = await self.call("cancel_my_appointment", {"reason": "изменились планы"})
        self.assertTrue(res["cancelled"])
        self.assertEqual(len(self.cal.events), 0)
        self.assertEqual(self.events, [("cancelled_by_client", "cancelled")])
        booking = (await repo.list_user_bookings("u1"))[0]
        self.assertEqual(booking.status, "cancelled")
        self.assertIn("изменились планы", booking.note)
        again = await self.call("cancel_my_appointment", {"reason": ""})
        self.assertFalse(again["cancelled"])                                         # второй раз отменять нечего

    async def test_cancel_with_calendar_down_leaves_the_booking(self):
        await self.book_for_u1(10)
        self.cal.fail = True
        res = await self.call("cancel_my_appointment", {"reason": ""})
        self.assertFalse(res["cancelled"])
        self.assertEqual((await repo.list_user_bookings("u1"))[0].status, "confirmed")
        self.assertEqual(self.events, [])

    async def test_cancel_in_draft_mode_is_left_to_the_manager(self):
        await self.book_for_u1(10)
        res = await self.call("cancel_my_appointment", {"reason": ""}, {"uid": "u1", "hold": True})
        self.assertFalse(res["cancelled"])
        self.assertEqual((await repo.list_user_bookings("u1"))[0].status, "confirmed")

    async def test_cancel_only_touches_the_callers_booking(self):
        await self.svc.book("u2", "Б", "+48 555 000 000", "x", at(self.day, 11))
        res = await self.call("cancel_my_appointment", {"reason": ""})                # u1 записи не имеет
        self.assertFalse(res["cancelled"])
        self.assertEqual((await repo.list_user_bookings("u2"))[0].status, "confirmed")
