from datetime import timedelta
from types import SimpleNamespace as NS
from unittest import mock

from app.channels.telegram import admin_bot as ab
from app.channels.telegram.business import BusinessAdapter
from app.core import manual_send, pipeline, window_test
from app.core.timeutils import now_utc
from app.db import repository as repo
from tests.support import DBTestCase
from tests.test_admin_bot import ADMIN
from tests.test_admin_menu import Msg


class OfferTests(DBTestCase):
    async def test_two_messages_info_first_then_bare_text(self):
        sent = []

        async def fake_notify(text, **kwargs):
            sent.append((kwargs["kind"], text, kwargs.get("extra")))
            return True

        with mock.patch.object(manual_send, "notify_owner", fake_notify):
            ok = await manual_send.offer_manual_send("u1", "Здравствуйте! Предлагаем перенести запись.", purpose="перенести запись", booking_id=7)
        self.assertTrue(ok)
        self.assertEqual([k for k, _, _ in sent], ["manual_info", "manual_text"])
        self.assertIn("24 часов", sent[0][1])
        self.assertIn("перенести запись", sent[0][1])
        self.assertEqual(sent[0][2], {"booking_id": 7})
        self.assertEqual(sent[1][1], "Здравствуйте! Предлагаем перенести запись.")     # ровно то, что уйдёт клиенту, без добавок

    async def test_pending_text_matches_once_ignoring_whitespace(self):
        with mock.patch.object(manual_send, "notify_owner", mock.AsyncMock(return_value=True)):
            await manual_send.offer_manual_send("u1", "Добрый  день!\nПерезапишемся?", purpose="x")
        pending = await manual_send.get_pending("u1")
        self.assertFalse(manual_send.same_text(pending["text"], "Другой текст"))
        self.assertTrue(manual_send.same_text(pending["text"], "Добрый день! Перезапишемся?"))    # пробелы и переносы не важны
        await manual_send.clear_pending("u1")
        self.assertIsNone(await manual_send.get_pending("u1"))

    async def test_delivery_failure_is_reported(self):
        with mock.patch.object(manual_send, "notify_owner", mock.AsyncMock(side_effect=[True, False])):
            self.assertFalse(await manual_send.offer_manual_send("u1", "текст", purpose="x"))


class OwnerSendsManualTextTests(DBTestCase):
    async def test_manual_text_does_not_silence_the_bot_but_other_text_does(self):
        await repo.get_or_create_user("u1", "telegram")
        with mock.patch.object(manual_send, "notify_owner", mock.AsyncMock(return_value=True)):
            await manual_send.offer_manual_send("u1", "Предлагаем перенести запись на 10.11 12:00.", purpose="x")
        with mock.patch.object(pipeline, "notify_owner", mock.AsyncMock(return_value=True)):
            await pipeline.handle_owner_message("u1", "c|u1", "m1", "Предлагаем перенести запись на 10.11 12:00.", now_utc())
            self.assertFalse(repo.is_pause_active(await repo.get_user("u1")))          # бот отвечает на «Да» клиента
            history = [m["content"] for m in await repo.get_history_for_prompt("u1", include_private=True)]
            self.assertEqual(history, ["Предлагаем перенести запись на 10.11 12:00."])
            await pipeline.handle_owner_message("u1", "c|u1", "m2", "Привет, это я написал сам", now_utc())
            self.assertTrue(repo.is_pause_active(await repo.get_user("u1")))           # обычное сообщение владельца по-прежнему перехват


class WindowTestModeTests(DBTestCase):
    async def test_switch_expires_and_can_be_turned_off(self):
        self.assertFalse(await window_test.is_active())
        await window_test.activate(minutes=5)
        self.assertTrue(await window_test.is_active())
        await window_test.deactivate()
        self.assertFalse(await window_test.is_active())
        await repo.set_state(window_test.KEY, (now_utc() - timedelta(minutes=1)).isoformat())
        self.assertFalse(await window_test.is_active())        # забытый режим сам выключается

    async def test_adapter_refuses_without_sending_when_active(self):
        bot = NS(send_message=mock.AsyncMock(return_value=NS(message_id=5)))
        adapter = BusinessAdapter(bot)
        await window_test.activate()
        with self.assertRaises(RuntimeError):
            await adapter.send_text("conn|42", "привет")
        bot.send_message.assert_not_called()                    # клиенту ничего не ушло
        await window_test.deactivate()
        self.assertEqual(await adapter.send_text("conn|42", "привет"), "5")

    async def test_command_turns_it_on_and_off_for_admin_only(self):
        message = Msg()
        await ab.cmd_window_test(message, NS(args="on"))
        self.assertTrue(await window_test.is_active())
        self.assertIn("включён", message.replies[0][0])
        await ab.cmd_window_test(Msg(), NS(args="off"))
        self.assertFalse(await window_test.is_active())
        await ab.cmd_window_test(Msg(user_id=999), NS(args="on"))
        self.assertFalse(await window_test.is_active())


class CardDeliveryTests(DBTestCase):
    async def test_manual_text_goes_as_plain_text_without_header_or_markup(self):
        sent = []

        class Bot:
            async def send_message(self, **kwargs):
                sent.append(kwargs)

        await ab.deliver_card(Bot(), "Текст <клиенту> & всё", "manual_text", "u1", None)
        self.assertEqual(sent[0]["text"], "Текст <клиенту> & всё")             # ровно то, что уйдёт клиенту, без <code> и экранирования
        self.assertIsNone(sent[0]["parse_mode"])                              # без разметки: пересылается и копируется как обычное сообщение
        self.assertNotIn("reply_markup", sent[0])
        self.assertEqual(sent[0]["chat_id"], ADMIN)

    def test_info_card_opens_the_booking_when_there_is_one(self):
        keyboard = ab.build_keyboard("manual_info", "u1", {"booking_id": 7})
        self.assertEqual([b.callback_data for row in keyboard.inline_keyboard for b in row], ["mdone:u1", "bko:7"])


class DraftFailureFallbackTests(DBTestCase):
    async def test_failed_draft_send_offers_manual_text_and_keeps_draft(self):
        await repo.get_or_create_user("u1", "telegram")
        draft = await repo.create_chat_draft("u1", "telegram", "c|u1", "Вопрос", "Ответ клиенту", [1], {})

        class Adapter:
            channel = "telegram"

            async def typing(self, chat_ref, seconds):
                pass

            async def send_text(self, chat_ref, text):
                raise RuntimeError("window closed")

        offered = []

        async def fake_offer(uid, text, **kwargs):
            offered.append((uid, text))

        with mock.patch.object(pipeline, "offer_manual_send", fake_offer):
            status = await pipeline.send_chat_draft(Adapter(), draft.id)
        self.assertEqual(offered, [("u1", "Ответ клиенту")])
        self.assertIn("отдельным сообщением", status)
        self.assertEqual((await repo.get_chat_draft(draft.id)).status, "pending")
