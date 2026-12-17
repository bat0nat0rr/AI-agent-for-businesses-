"""Автономный режим: запись сначала только удерживается, а событие в календаре появляется, когда ответ ушёл клиенту.
Если ответ не ушёл, удержанное время освобождается. Перенос по предложению владельца не теряет старое событие при сбое календаря."""
from datetime import time
from unittest import mock

from app.booking.hours import BusinessHours
from app.booking.service import BookingError, BookingService
from app.core import llm_engine, pipeline, reply_mode, tools
from app.core.timeutils import as_utc, now_utc
from app.db import repository as repo
from tests.support import REAL_SLEEP, agent
from tests.test_booking import FakeCalendar, at, next_weekday
from tests.test_pipeline import FakeAdapter, PipelineTestBase, const


class FailingAdapter(FakeAdapter):
    async def send_text(self, chat_ref: str, text: str):
        raise RuntimeError("send failed")


class AutoHoldTests(PipelineTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await reply_mode.set_reply_mode("auto")
        self.cal = FakeCalendar()
        self.svc = BookingService(self.cal, BusinessHours(breaks=[(time(13), time(14))]))
        tools.set_booking_service(self.svc)
        self.addCleanup(tools.set_booking_service, None)
        self.day = next_weekday(1)
        self.events: list[str] = []

        async def listener(event, booking):
            self.events.append(event)

        tools.booking_listeners.append(listener)
        self.addCleanup(tools.booking_listeners.remove, listener)
        self.kwargs: list[dict] = []

        async def fake_generate(external_id, channel, user_text, sender_phone=None, **kw):
            self.kwargs.append(kw)
            booking = await self.svc.book(external_id, "Анна", "", "карта побыту", at(self.day, 10), hold=kw.get("hold_bookings", False))
            await REAL_SLEEP(0.02)
            return llm_engine.AgentTurn(response=agent("Записала Вас"), memory={}, held_booking_ids=[booking.id])

        patcher = mock.patch.object(pipeline, "generate_agent_response", fake_generate)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_booking_is_confirmed_only_after_the_reply_is_sent(self):
        adapter = FakeAdapter()
        await pipeline.accept_incoming(adapter, uid="h1", chat_ref="c1", message_id="m1", received_at=now_utc(),
                                       extract_text=const("Запишите на вторник в 10"))
        await self.settle("h1")
        self.assertEqual(self.kwargs[0], {"hold_bookings": True, "draft_mode": False})
        self.assertEqual(len(adapter.sent), 1)
        booking = (await repo.list_user_bookings("h1"))[0]
        self.assertEqual(booking.status, "confirmed")
        self.assertTrue(booking.event_id)
        self.assertEqual(len(self.cal.events), 1)
        self.assertEqual(self.events, ["booked"])           # карточка владельцу только после отправки

    async def test_hold_is_released_when_the_reply_was_not_sent(self):
        adapter = FailingAdapter()
        await pipeline.accept_incoming(adapter, uid="h2", chat_ref="c2", message_id="m1", received_at=now_utc(),
                                       extract_text=const("Запишите на вторник в 10"))
        await self.settle("h2")
        pipeline.states["h2"].retry_task.cancel()            # быстрый повтор в этом тесте не нужен
        booking = (await repo.list_user_bookings("h2"))[0]
        self.assertEqual(booking.status, "cancelled")
        self.assertEqual(self.cal.events, {})                # в календаре ничего не появилось
        self.assertEqual(self.events, [])
        free = (await self.svc.free_slots(self.day.date(), days=1, limit_per_day=0))[self.day.date().isoformat()]
        self.assertIn("10:00", free)                         # время снова свободно

    async def test_released_hold_is_not_shown_to_the_model_as_a_cancelled_booking(self):
        booking = await self.svc.book("h3", "Анна", "", "x", at(self.day, 10), hold=True)
        await self.svc.release_hold(booking.id)
        note = await llm_engine._bookings_note("h3", "почему отменили мою запись?")
        self.assertNotIn("ОТМЕНЕНА", note)

    async def test_owner_proposed_move_keeps_the_old_event_when_calendar_fails(self):
        booking = await self.svc.book("h4", "Анна", "", "x", at(self.day, 10))
        await self.svc.propose_reschedule(booking.id, at(self.day, 15))
        self.cal.fail = True
        with self.assertRaises(BookingError):
            await self.svc.confirm_reschedule(booking.id)
        self.assertEqual(len(self.cal.events), 1)            # старое событие на месте, а не удалено
        self.cal.fail = False
        other = await self.svc.book("h5", "Олег", "", "x", at(self.day, 11))
        await self.svc.propose_reschedule(other.id, at(self.day, 16))
        done = await self.svc.confirm_reschedule(other.id)
        self.assertEqual(done.status, "confirmed")
        self.assertEqual(len(self.cal.events), 2)            # у второй записи одно событие: новое создано, старое удалено
        self.assertEqual(len([b for b in await repo.list_user_bookings("h5") if b.status == "confirmed"]), 1)


class ReadReceiptAndMoveTests(AutoHoldTests):
    """«Прочитано» ставится только когда ответ уйдёт сам; ответ, который ждёт менеджера, остаётся непрочитанным до его действия."""

    async def test_autoreply_marks_read(self):
        adapter = FakeAdapter()
        await pipeline.accept_incoming(adapter, uid="r1", chat_ref="c1", message_id="m1", received_at=now_utc(),
                                       extract_text=const("Здравствуйте"))
        await self.settle("r1")
        self.assertEqual(adapter.reads, 1)
        self.assertEqual(len(adapter.sent), 1)

    async def test_escalation_leaves_the_message_unread_until_the_owner_acts(self):
        async def escalating(external_id, channel, user_text, sender_phone=None, **kw):
            return llm_engine.AgentTurn(response=agent("Передаю менеджеру", needs_human_escalation=True), memory={})

        with mock.patch.object(pipeline, "generate_agent_response", escalating):
            adapter = FakeAdapter()
            await pipeline.accept_incoming(adapter, uid="r2", chat_ref="c2", message_id="m1", received_at=now_utc(),
                                           extract_text=const("Хочу поговорить с человеком"))
            await self.settle("r2")
        self.assertEqual(adapter.reads, 0)
        self.assertEqual(await repo.get_state(pipeline.unread_key("r2")), "c2")
        await pipeline.mark_read_after_owner_action(adapter, "r2")
        self.assertEqual(adapter.reads, 1)
        self.assertFalse(await repo.get_state(pipeline.unread_key("r2")))

    async def test_draft_mode_leaves_the_message_unread(self):
        await reply_mode.set_reply_mode("draft")
        adapter = FakeAdapter()
        await pipeline.accept_incoming(adapter, uid="r3", chat_ref="c3", message_id="m1", received_at=now_utc(),
                                       extract_text=const("Запишите на вторник в 10"))
        await self.settle("r3")
        self.assertEqual(adapter.reads, 0)
        self.assertEqual(adapter.sent, [])
        self.assertEqual(await repo.get_state(pipeline.unread_key("r3")), "c3")

    async def test_pending_move_is_applied_after_send(self):
        booking = await self.svc.book("r4", "Анна", "", "x", at(self.day, 10))
        await pipeline._apply_pending_moves("r4", [{"booking_id": booking.id, "start": at(self.day, 15).isoformat()}])
        moved = (await repo.list_user_bookings("r4"))[0]
        self.assertEqual(as_utc(moved.start_at), as_utc(at(self.day, 15)))
        self.assertIn("rescheduled", self.events)
