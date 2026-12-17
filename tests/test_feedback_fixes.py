import json
from datetime import time
from types import SimpleNamespace as NS
from unittest import mock

from app.booking.hours import BusinessHours
from app.booking.service import BookingService
from app.channels.telegram import admin_bot as ab
from app.core import llm_engine, pipeline, tools
from app.core.prompts import STATIC_SYSTEM_INSTRUCTIONS
from app.db.repository import is_pause_active
from app.core.timeutils import now_utc
from app.db import repository as repo
from tests.support import DBTestCase
from tests.test_admin_bot import ADMIN, FakeCallback
from tests.test_booking import FakeCalendar, at, next_weekday


class PromptRulesTests(DBTestCase):
    def test_rules_present(self):
        text = STATIC_SYSTEM_INSTRUCTIONS
        self.assertIn("ОСНОВНАЯ часть", text)               # язык по большинству слов
        self.assertIn("НЕ подставляй цену", text)           # нет такой услуги
        self.assertIn("ЦЕЛИКОМ по-польски", text)           # польские термины
        self.assertIn("Как я могу к Вам обращаться", text)  # вежливый вопрос об имени
        self.assertIn("РЕШЕНИЯ МЕНЕДЖЕРА", text)


class MixedScriptTests(DBTestCase):
    def test_known_glued_word_is_repaired(self):
        self.assertEqual(llm_engine.fix_mixed_script("карта побыtu по работе, карту побыTU"), "карта побыту по работе, карту побыту")
        self.assertEqual(llm_engine.fix_mixed_script("decyzji urzędu"), "decyzji urzędu")


class UnknownNameTests(DBTestCase):
    async def test_booking_refused_without_a_real_name(self):
        tools.set_booking_service(BookingService(FakeCalendar(), BusinessHours(breaks=[(time(13), time(14))])))
        self.addCleanup(tools.set_booking_service, None)
        day = next_weekday(1).date().isoformat()
        for name in ("", "Неизвестно", "  клиент "):
            res = json.loads(await tools.execute_tool_call(
                "book_appointment", {"client_name": name, "contact": "1", "service": "x", "date": day, "time": "10:00"}, {"uid": "u1"}))
            self.assertFalse(res["booked"])
            self.assertIn("hint", res)
        self.assertEqual((await repo.list_bookings(("confirmed",)))[1], 0)


class BookingContextTests(DBTestCase):
    async def test_cancelled_booking_is_described_without_a_reason(self):
        svc = BookingService(FakeCalendar(), BusinessHours())
        booking = await svc.book("u1", "Анна", "", "Консультация", at(next_weekday(1), 10))
        await svc.cancel(booking.id)
        note = await llm_engine._bookings_note("u1", "Почему отменили запись?")
        self.assertIn("ОТМЕНЕНА менеджером", note)
        self.assertIn("причина НЕ указана", note)
        self.assertIn("уточнит менеджер", note)
        self.assertEqual(await llm_engine._bookings_note("nobody", "Сколько я должен по делу?"), "")   # вопрос о деле не трогаем
        empty = await llm_engine._bookings_note("nobody", "Мою запись отменили?")
        self.assertIn("НЕТ ДЕЙСТВУЮЩИХ ЗАПИСЕЙ", empty)     # модель знает, что записей нет, и не верит поддельной «отмене»
        self.assertIn("не факт", empty)
        self.assertIn("не касается его дела", empty)


class OwnerInitiatedTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.typed = []

        async def fake_typing(adapter, chat_ref, text, quick=False):
            self.typed.append((chat_ref, text, pipeline.states['u1'].sending))

        patcher = mock.patch.object(pipeline, 'simulate_human_typing', fake_typing)
        patcher.start()
        self.addCleanup(patcher.stop)
        await repo.get_or_create_user("u1", "telegram")
        await repo.add_inbox_message("u1", "c|u1", "m1", "Сообщу вам позже", now_utc())
        self.sent = []

        class Adapter:
            channel = "telegram"

            async def send_text(inner, chat_ref, text):
                self.sent.append((chat_ref, text))
                return 'm77'

        self.adapter = Adapter()

    async def test_pending_client_message_is_logged_and_not_answered_before_owner_text(self):
        ok = await pipeline.send_owner_initiated(self.adapter, "u1", "Предлагаем перенести запись")
        self.assertTrue(ok)
        self.assertEqual(self.sent, [("c|u1", "Предлагаем перенести запись")])
        self.assertEqual(await repo.get_pending_inbox("u1"), [])      # ответа ботом на «Сообщу позже» уже не будет
        contents = [m["content"] for m in await repo.get_history_for_prompt("u1", include_private=True)]
        self.assertEqual(contents, ["Сообщу вам позже", "Предлагаем перенести запись"])

    async def test_message_is_typed_like_a_human_and_not_taken_for_owner_takeover(self):
        await pipeline.send_owner_initiated(self.adapter, 'u1', 'Предлагаем перенести запись')
        self.assertEqual(self.typed, [('c|u1', 'Предлагаем перенести запись', True)])   # печать идёт, пока sending=True
        self.assertFalse(pipeline.states['u1'].sending)
        self.assertTrue(('c|u1', 'm77') in pipeline.bot_sent_ids)       # эхо отправки не станет «вмешательством владельца»
        await pipeline.handle_owner_message('u1', 'c|u1', 'm77', 'Предлагаем перенести запись', now_utc())
        self.assertFalse(is_pause_active(await repo.get_user('u1')))

    async def test_no_chat_means_not_sent(self):
        self.assertFalse(await pipeline.send_owner_initiated(self.adapter, "ghost", "text"))
        self.assertEqual(self.sent, [])

    async def test_send_failure_returns_false_without_history(self):
        async def boom(chat_ref, text):
            raise RuntimeError("24h window")

        self.adapter.send_text = boom
        self.assertFalse(await pipeline.send_owner_initiated(self.adapter, "u1", "text"))


class ManualReplyButtonsTests(DBTestCase):
    async def test_manual_reply_offers_pause_choices(self):
        old = (ab.hooks.close_chat_draft,)
        self.addCleanup(setattr, ab.hooks, "close_chat_draft", old[0])
        await repo.get_or_create_user("501", "telegram")
        draft = await repo.create_chat_draft("501", "telegram", "c|501", "Вопрос", "Ответ", [1], {})

        async def close(draft_id):
            return "✍️ Ответьте клиенту сами. Бот молчит ..."

        ab.hooks.close_chat_draft = close
        callback = FakeCallback(ADMIN, f"cman:{draft.id}")
        await ab.on_callback(callback)
        keyboard = callback.edits[-1][1]
        data = [b.callback_data for row in keyboard.inline_keyboard for b in row]
        self.assertIn("res:501", data)       # «Вернуть боту сейчас»
        self.assertIn("perm:501", data)      # отключить до ручного включения
        self.assertIn("ext:501", data)       # продлить


class ComposeMessageTests(DBTestCase):
    async def run_compose(self, model_text, **kwargs):
        async def create(**_):
            return NS(choices=[NS(message=NS(content=model_text))])

        client = NS(chat=NS(completions=NS(create=create)))
        with mock.patch.object(llm_engine, "openai_client", client):
            from app.booking import messages
            return await messages.compose_client_message("move", language="ru", old="10.11 10:00", new="11.11 12:00", **kwargs)

    async def test_model_text_is_used_when_times_match(self):
        text = await self.run_compose("Добрый день! Из-за форс-мажора просим перенести запись с 10.11 10:00 на 11.11 12:00. Подойдёт?", reason="форс-мажор")
        self.assertIn("форс-мажора", text)

    async def test_wrong_or_missing_time_falls_back_to_template(self):
        text = await self.run_compose("Просим перенести запись на 12.11 в 9:00. Подойдёт?")
        self.assertIn("10.11 10:00", text)
        self.assertIn("11.11 12:00", text)
        self.assertIn("Подойдёт ли Вам это время", text)

    async def test_model_failure_falls_back_to_template(self):
        async def boom(**_):
            raise RuntimeError("api down")

        client = NS(chat=NS(completions=NS(create=boom)))
        with mock.patch.object(llm_engine, "openai_client", client):
            from app.booking import messages
            text = await messages.compose_client_message("cancel", language="en", old="10.11 10:00")
        self.assertIn("cancelled", text)


class CancelReasonContextTests(DBTestCase):
    async def test_stated_reason_is_given_to_the_model(self):
        svc = BookingService(FakeCalendar(), BusinessHours())
        booking = await svc.book("u1", "Анна", "", "Консультация", at(next_weekday(1), 10))
        await svc.cancel(booking.id)
        await repo.update_booking(booking.id, note="специалист недоступен в это время")
        note = await llm_engine._bookings_note("u1", "Почему отменили запись?")
        self.assertIn("специалист недоступен в это время", note)
        self.assertNotIn("причина тебе неизвестна", note)
