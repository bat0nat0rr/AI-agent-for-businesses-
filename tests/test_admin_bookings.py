from datetime import time
from types import SimpleNamespace as NS
from unittest import mock

from app.booking import messages
from app.booking.hours import BusinessHours
from app.booking.service import BookingService
from app.channels.telegram import admin_bookings as bk
from app.channels.telegram import admin_bot as ab
from app.core import tools
from app.db import repository as repo
from tests.support import DBTestCase
from tests.test_admin_bot import ADMIN, FakeCallback
from tests.test_booking import FakeCalendar, at, next_weekday


def data_of(keyboard) -> list[str]:
    return [b.callback_data for row in keyboard.inline_keyboard for b in row]


class AdminBookingsTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cal = FakeCalendar()
        self.svc = BookingService(self.cal, BusinessHours(breaks=[(time(13), time(14))]))
        tools.set_booking_service(self.svc)
        self.addCleanup(tools.set_booking_service, None)
        self.written: list[tuple[str, str]] = []
        self.can_write = True

        async def send_to_client(uid, text):
            self.written.append((uid, text))
            return self.can_write

        old = bk.hooks.send_to_client
        bk.hooks.send_to_client = send_to_client
        self.addCleanup(setattr, bk.hooks, "send_to_client", old)
        self.composed = []

        async def fake_compose(kind, *, language, old, new=None, reason="", greet=True):
            self.composed.append((kind, reason))
            return f"[{kind}] {old} -> {new} ({reason or 'без причины'})"

        patcher = mock.patch.object(messages, "compose_client_message", fake_compose)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.offered = []

        async def fake_offer(uid, text, **kwargs):
            self.offered.append((uid, text, kwargs))
            return True

        offer_patcher = mock.patch.object(bk, "offer_manual_send", fake_offer)
        offer_patcher.start()
        self.addCleanup(offer_patcher.stop)
        await repo.get_or_create_user("501", "telegram")
        self.day = next_weekday(1)
        self.booking = await self.svc.book("501", "Анна", "+48123", "Консультация", at(self.day, 10))

    async def press(self, data: str, user: int = ADMIN) -> FakeCallback:
        callback = FakeCallback(user, data)
        await bk.on_booking_callback(callback)
        return callback

    async def test_list_tabs_show_bookings_and_unconfirmed(self):
        text, keyboard = await bk.render_list("up", 0)
        self.assertIn(f"bko:{self.booking.id}", data_of(keyboard))
        self.assertTrue({"bkl:up:0", "bkl:un:0", "bkl:past:0"} <= set(data_of(keyboard)))
        await self.svc.propose_reschedule(self.booking.id, at(self.day, 15))
        _, un = await bk.render_list("un", 0)
        self.assertIn(f"bko:{self.booking.id}", data_of(un))
        _, past = await bk.render_list("past", 0)
        self.assertNotIn(f"bko:{self.booking.id}", data_of(past))

    async def test_empty_list(self):
        text, _ = await bk.render_list("past", 0)
        self.assertIn("Пока пусто", text)

    async def test_panel_has_cancel_and_move_buttons(self):
        text, keyboard = await bk.render_panel(self.booking.id)
        self.assertIn("Анна", text)
        self.assertEqual(data_of(keyboard)[:2], [f"bkm:{self.booking.id}", f"bkc:{self.booking.id}"])

    async def push(self, *steps: str):
        callback = None
        for step in steps:
            callback = await self.press(step)
        return callback

    async def test_cancel_with_reason_preview_and_send(self):
        callback = await self.press(f"bkc:{self.booking.id}")
        reasons = data_of(callback.edits[-1][1])
        self.assertTrue({f"bkr:{self.booking.id}:fm", f"bkr:{self.booking.id}:na", f"bkr:{self.booking.id}:pl",
                         f"bkr:{self.booking.id}:no", f"bkr:{self.booking.id}:own"} <= set(reasons))
        callback = await self.press(f"bkr:{self.booking.id}:fm")
        self.assertIn("форс-мажор", callback.edits[-1][0])                     # предпросмотр с текстом от модели
        self.assertEqual(self.written, [])                                     # пока ничего не отправлено
        self.assertEqual((await repo.get_booking(self.booking.id)).status, "confirmed")
        callback = await self.press(f"bks:{self.booking.id}")
        booking = await repo.get_booking(self.booking.id)
        self.assertEqual(booking.status, "cancelled")
        self.assertEqual(booking.note, "форс-мажорные обстоятельства")         # причина сохранена для ответа клиенту «почему?»
        self.assertEqual(len(self.written), 1)
        self.assertIn("форс-мажор", self.written[0][1])
        self.assertIn("клиенту написали", callback.edits[-1][0])
        self.assertEqual(self.cal.events, {})

    async def test_cancel_without_reason_leaves_note_empty(self):
        await self.push(f"bkc:{self.booking.id}", f"bkr:{self.booking.id}:no", f"bks:{self.booking.id}")
        self.assertEqual((await repo.get_booking(self.booking.id)).note, "")

    async def test_cancel_without_message(self):
        await self.press(f"bkcy:{self.booking.id}:0")
        self.assertEqual(self.written, [])
        self.assertEqual((await repo.get_booking(self.booking.id)).status, "cancelled")

    async def test_cancel_when_client_unreachable_tells_owner(self):
        self.can_write = False
        callback = await self.push(f"bkc:{self.booking.id}", f"bkr:{self.booking.id}:pl", f"bks:{self.booking.id}")
        self.assertIn("отправьте его сами", callback.edits[-1][0])
        self.assertEqual((await repo.get_booking(self.booking.id)).status, "cancelled")      # запись отменена в любом случае
        self.assertEqual(len(self.offered), 1)
        self.assertIn("[cancel]", self.offered[0][1])             # текст из предпросмотра, который владелец отправит сам

    async def test_own_text_flow_via_reply(self):
        prompts = []

        async def answer(text, **kwargs):
            prompts.append(text)
            return NS(message_id=777)

        await self.press(f"bkc:{self.booking.id}")
        callback = FakeCallback(ADMIN, f"bkr:{self.booking.id}:own")
        callback.message.answer = answer
        await bk.on_booking_callback(callback)
        self.assertIn("ОТВЕТОМ", prompts[0])
        replies = []

        async def reply_answer(text, **kwargs):
            replies.append((text, kwargs))

        message = NS(text="Простите, срочно заболел специалист. Предложим другое время.", from_user=NS(id=ADMIN),
                     reply_to_message=NS(message_id=777), answer=reply_answer)
        self.assertTrue(await bk._is_text_reply(message))
        await bk.on_text_reply(message)
        self.assertIn("заболел", replies[0][0])
        await self.press(f"bks:{self.booking.id}")
        self.assertEqual(self.written[0][1], "Простите, срочно заболел специалист. Предложим другое время.")
        self.assertIn("заболел", (await repo.get_booking(self.booking.id)).note)

    async def test_strangers_reply_is_not_a_booking_text(self):
        message = NS(text="x", from_user=NS(id=999), reply_to_message=NS(message_id=777))
        self.assertFalse(await bk._is_text_reply(message))

    async def test_move_flow_days_times_reason_and_proposal(self):
        callback = await self.press(f"bkm:{self.booking.id}")
        day_buttons = [d for d in data_of(callback.edits[-1][1]) if d.startswith("bkd:")]
        self.assertTrue(day_buttons)
        key = self.day.strftime("%Y%m%d")
        callback = await self.press(f"bkd:{self.booking.id}:{key}")
        self.assertIn(f"bkt:{self.booking.id}:{key}:1500", data_of(callback.edits[-1][1]))
        await self.press(f"bkt:{self.booking.id}:{key}:1500")
        self.assertEqual((await repo.get_booking(self.booking.id)).status, "confirmed")    # пока только выбор причины
        await self.press(f"bkr:{self.booking.id}:na")
        callback = await self.press(f"bks:{self.booking.id}")
        booking = await repo.get_booking(self.booking.id)
        self.assertEqual(booking.status, "awaiting")
        self.assertEqual(len(self.written), 1)
        self.assertIn("[move]", self.written[0][1])
        self.assertIn("Ждём ответа", callback.edits[-1][0])

    async def test_move_not_sent_keeps_the_hold_and_hands_text_to_owner(self):
        self.can_write = False
        key = self.day.strftime("%Y%m%d")
        callback = await self.push(f"bkt:{self.booking.id}:{key}:1500", f"bkr:{self.booking.id}:no", f"bks:{self.booking.id}")
        booking = await repo.get_booking(self.booking.id)
        self.assertEqual(booking.status, "awaiting")                       # время придержано: владелец отправит текст сам
        self.assertIsNotNone(booking.proposed_start)
        self.assertEqual(len(self.offered), 1)
        self.assertEqual(self.offered[0][2]["booking_id"], self.booking.id)
        self.assertIn("отдельным сообщением", callback.edits[-1][0])
        self.assertIn(f"bkv:{self.booking.id}", data_of(callback.edits[-1][1]))      # и кнопка снять бронь

    async def test_owner_can_release_the_hold_if_he_will_not_write(self):
        self.can_write = False
        key = self.day.strftime("%Y%m%d")
        await self.push(f"bkt:{self.booking.id}:{key}:1500", f"bkr:{self.booking.id}:no", f"bks:{self.booking.id}")
        callback = await self.press(f"bkv:{self.booking.id}")
        booking = await repo.get_booking(self.booking.id)
        self.assertEqual(booking.status, "confirmed")
        self.assertIsNone(booking.proposed_start)
        self.assertIn("снята", callback.edits[-1][0])

    async def test_move_to_busy_time_is_refused_by_owner_screen(self):
        await self.svc.book("502", "Борис", "", "x", at(self.day, 15))
        key = self.day.strftime("%Y%m%d")
        callback = await self.push(f"bkt:{self.booking.id}:{key}:1500", f"bkr:{self.booking.id}:no", f"bks:{self.booking.id}")
        self.assertIn("недоступно", callback.edits[-1][0])
        self.assertEqual(self.written, [])

    async def test_strangers_cannot_press(self):
        await self.press(f"bkcy:{self.booking.id}:0", user=999)
        self.assertEqual((await repo.get_booking(self.booking.id)).status, "confirmed")

    async def test_booking_event_card_for_owner(self):
        sent = []

        async def fake_notify(text, **kwargs):
            sent.append((text, kwargs))
            return True

        with mock.patch.object(bk, "notify_owner", fake_notify):
            await bk.on_booking_event("booked", self.booking)
        self.assertEqual(sent[0][1]["kind"], "booking")
        keyboard = ab.build_keyboard("booking", "501", {"booking_id": self.booking.id})
        self.assertEqual(data_of(keyboard), [f"bko:{self.booking.id}"])

    async def test_bookings_router_is_registered_before_generic_callbacks(self):
        from pydantic import SecretStr
        for router in (bk.router, ab.router):       # роутер можно подключить лишь к одному диспетчеру: освобождаем до и после
            router._parent_router = None
            self.addCleanup(setattr, router, "_parent_router", None)
        with mock.patch.object(ab.settings, "TELEGRAM_BOT_TOKEN", SecretStr("123456:ABCdefGhIJKlmNoPQRsTUVwxyZ0123456789")):
            bot, dispatcher = ab.build_admin_bot()
        from app.core.notifications import set_owner_sender
        self.addCleanup(set_owner_sender, None)      # build_admin_bot подключает отправку карточек глобально
        order = [r.name for r in dispatcher.sub_routers]
        self.assertLess(order.index(bk.router.name), order.index(ab.router.name))
