import json
from datetime import time
from types import SimpleNamespace as NS
from unittest import mock

from app.booking.hours import BusinessHours
from app.booking.service import BookingService
from app.channels.telegram import admin_bot as ab
from app.core import llm_engine, manual_send, pipeline, reply_checks as rc, tools
from app.core.notifications import set_card_retirer
from app.db import repository as repo
from tests.support import DBTestCase, agent
from tests.test_admin_bot import ADMIN, FakeCallback
from tests.test_booking import FakeCalendar, at, next_weekday


def data_of(keyboard):
    return [b.callback_data for row in keyboard.inline_keyboard for b in row]


class BookingNoteTests(DBTestCase):
    async def test_cancelled_bookings_are_hidden_unless_the_client_asks_about_cancellation(self):
        svc = BookingService(FakeCalendar(), BusinessHours())
        old = await svc.book("u1", "Анна", "+48555111222", "замена прав", at(next_weekday(1), 10))
        await svc.cancel(old.id)
        await svc.book("u1", "Анна", "+48555111222", "замена прав", at(next_weekday(2), 10))
        plain = await llm_engine._bookings_note("u1", "Какие у меня записи?")
        self.assertIn("замена прав", plain)
        self.assertNotIn("ОТМЕНЕНА", plain)                                    # прошлую запись без вопроса об отмене не упоминаем
        asked = await llm_engine._bookings_note("u1", "Почему мою запись отменили?")
        self.assertIn("ОТМЕНЕНА", asked)

    async def test_only_the_latest_cancelled_booking_with_its_own_reason(self):
        svc = BookingService(FakeCalendar(), BusinessHours())
        first = await svc.book("u1", "А", "+48555111222", "замена прав", at(next_weekday(1), 10))
        await svc.cancel(first.id)
        await repo.update_booking(first.id, note="форс-мажор")
        second = await svc.book("u1", "А", "+48555111222", "замена прав", at(next_weekday(1), 11))
        await svc.cancel(second.id)                                           # причины нет
        note = await llm_engine._bookings_note("u1", "Почему отменили?")
        self.assertEqual(note.count("ОТМЕНЕНА"), 1)
        self.assertIn("причина НЕ указана", note)
        self.assertNotIn("форс-мажор", note)                                   # причина старой записи не переносится на новую


class HeldBookingTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cal = FakeCalendar()
        self.svc = BookingService(self.cal, BusinessHours(breaks=[(time(13), time(14))]))
        tools.set_booking_service(self.svc)
        self.addCleanup(tools.set_booking_service, None)
        self.events = []

        async def listener(event, booking):
            self.events.append(event)

        tools.booking_listeners.append(listener)
        self.addCleanup(tools.booking_listeners.remove, listener)
        self.day = next_weekday(1).date().isoformat()

    async def hold(self):
        result = json.loads(await tools.execute_tool_call(
            "book_appointment", {"client_name": "Игорь", "contact": "+48 555 111 222", "service": "замена прав", "date": self.day, "time": "10:00"},
            {"uid": "u1", "hold": True}))
        return result

    async def test_draft_mode_holds_the_time_without_a_calendar_event(self):
        result = await self.hold()
        self.assertTrue(result["booked"])
        booking = await repo.get_booking(result["hold_id"])
        self.assertEqual(booking.status, "held")
        self.assertEqual(self.cal.events, {})                                  # события в календаре нет
        self.assertEqual(self.events, [])                                      # карточки «новая запись» тоже ещё нет
        slots = await self.svc.free_slots(next_weekday(1).date(), days=1, limit_per_day=0)
        self.assertNotIn("10:00", slots[self.day])                             # но время занято
        self.assertEqual((await repo.list_bookings(("confirmed", "awaiting")))[1], 0)   # в «Записях» пока не показывается

    async def test_confirmed_when_the_owner_sends_the_draft(self):
        hold_id = (await self.hold())["hold_id"]
        await pipeline._confirm_held([hold_id])
        self.assertEqual((await repo.get_booking(hold_id)).status, "confirmed")
        self.assertEqual(len(self.cal.events), 1)
        self.assertEqual(self.events, ["booked"])

    async def test_released_when_the_draft_is_not_sent(self):
        hold_id = (await self.hold())["hold_id"]
        await pipeline._release_held([hold_id])
        self.assertEqual((await repo.get_booking(hold_id)).status, "cancelled")
        slots = await self.svc.free_slots(next_weekday(1).date(), days=1, limit_per_day=0)
        self.assertIn("10:00", slots[self.day])                                # время снова свободно
        self.assertEqual(self.cal.events, {})

    async def test_old_holds_are_released_by_maintenance(self):
        from datetime import timedelta
        from sqlalchemy import update
        from app.db.base import async_session
        from app.db.models import Booking
        from app.core.timeutils import now_utc
        hold_id = (await self.hold())["hold_id"]
        async with async_session() as session:
            await session.execute(update(Booking).where(Booking.id == hold_id).values(created_at=now_utc() - timedelta(hours=30)))
            await session.commit()
        self.assertEqual(await repo.release_old_held(24), 1)
        self.assertEqual((await repo.get_booking(hold_id)).status, "cancelled")


class ManualSendFinishTests(DBTestCase):
    async def test_button_marks_a_pending_text_as_sent_and_remembers_it(self):
        await repo.get_or_create_user("u1", "telegram")
        with mock.patch.object(manual_send, "notify_owner", mock.AsyncMock(return_value=True)):
            await manual_send.offer_manual_send("u1", "Предлагаем перенести запись.", purpose="x")
        status, _ = await ab.apply_action("mdone", "u1")
        self.assertIn("продолжает работу", status)
        history = [m["content"] for m in await repo.get_history_for_prompt("u1", include_private=True)]
        self.assertEqual(history, ["Предлагаем перенести запись."])
        self.assertIsNone(await manual_send.get_pending("u1"))
        again, _ = await ab.apply_action("mdone", "u1")
        self.assertIn("Нечего подтверждать", again)                            # повторное нажатие ничего не ломает

    async def test_draft_that_could_not_be_sent_is_closed_by_the_button(self):
        await repo.get_or_create_user("u1", "telegram")
        draft = await repo.create_chat_draft("u1", "telegram", "c|u1", "Вопрос клиента", "Ответ бота", [], {})
        with mock.patch.object(manual_send, "notify_owner", mock.AsyncMock(return_value=True)):
            await manual_send.offer_manual_send("u1", "Ответ бота", purpose="x", draft_id=draft.id)
        await ab.apply_action("mdone", "u1")
        self.assertEqual((await repo.get_chat_draft(draft.id)).status, "sent")
        history = [m["content"] for m in await repo.get_history_for_prompt("u1", include_private=True)]
        self.assertEqual(history, ["Вопрос клиента", "Ответ бота"])

    async def test_card_has_the_done_button_and_the_booking_button(self):
        keyboard = ab.build_keyboard("manual_info", "u1", {"booking_id": 7})
        self.assertEqual(data_of(keyboard), ["mdone:u1", "bko:7"])
        self.assertEqual(data_of(ab.build_keyboard("manual_info", "u1", None)), ["mdone:u1"])

    async def test_owner_pasting_the_text_finishes_it_without_silencing_the_bot(self):
        from app.core.timeutils import now_utc
        await repo.get_or_create_user("u1", "telegram")
        with mock.patch.object(manual_send, "notify_owner", mock.AsyncMock(return_value=True)):
            await manual_send.offer_manual_send("u1", "Текст для клиента", purpose="x")
        await pipeline.handle_owner_message("u1", "c|u1", "m1", "Текст  для клиента", now_utc())
        self.assertFalse(repo.is_pause_active(await repo.get_user("u1")))
        self.assertIsNone(await manual_send.get_pending("u1"))


class PauseCardCleanupTests(DBTestCase):
    async def test_returning_the_bot_deletes_old_pause_cards_but_keeps_the_pressed_one(self):
        deleted = []

        class Bot:
            async def send_message(self, **kwargs):
                Bot.counter += 1
                return NS(message_id=Bot.counter)

            async def delete_message(self, chat_id, message_id):
                deleted.append(message_id)

        Bot.counter = 100
        ab._bot_holder["bot"] = Bot()
        self.addCleanup(ab._bot_holder.clear)
        await repo.get_or_create_user("u1", "telegram")
        for kind in ("takeover", "pause_reminder", "info"):
            await ab.deliver_card(ab._bot_holder["bot"], "текст", kind, "u1", None)    # info карточкой паузы не считается
        await ab.apply_action("res", "u1", keep_message_id=101)
        self.assertEqual(deleted, [102])                                        # 101 — карточка, на которую нажали, её не трогаем
        await ab.apply_action("res", "u1")
        self.assertEqual(deleted, [102, 101])

    async def test_card_retirer_is_called_when_pause_cards_are_replaced(self):
        retired = []

        async def retirer(uid):
            retired.append(uid)

        set_card_retirer(retirer)
        self.addCleanup(set_card_retirer, None)
        from app.core.notifications import retire_cards
        await retire_cards("u1")
        self.assertEqual(retired, ["u1"])


class CardTextTests(DBTestCase):
    def test_cards_start_with_a_client_line_then_a_blank_line_then_the_point(self):
        card = ab.format_card("escalation", "Почему: клиент недоволен", NS(name="Анна", phone="+48500"), "123")
        lines = card.split("\n")
        self.assertTrue(lines[0].startswith("<b>"))
        self.assertTrue(lines[1].startswith("👤 Клиент:"))
        self.assertEqual(lines[2], "")
        self.assertIn("Почему", lines[3])

    def test_draft_card_tells_what_to_do(self):
        text = pipeline.draft_card_text("Сколько стоит?", "От 650 PLN.")
        self.assertIn("💬 Клиент написал", text)
        self.assertIn("🤖 Бот ответит", text)
        self.assertIn("Отправьте как есть", text)
