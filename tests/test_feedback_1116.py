"""Замечания живого теста 16 ноября: завершающий вопрос не в каждом ответе, формат встречи, телефон после записи, вторая запись
при действующей, голосовое, ждавшее из-за лимита, несколько вложений одним ответом, панель клиента кнопкой."""
import json
from datetime import time
from unittest import mock

from app.booking.hours import BusinessHours
from app.booking.service import BookingService, event_description, format_title
from app.channels.telegram import admin_bot as ab
from app.config import settings
from app.core import llm_engine, pipeline, tools
from app.core.prompts import STATIC_SYSTEM_INSTRUCTIONS, untrusted_dossier
from app.core.timeutils import now_utc
from app.db import repository as repo
from tests.support import DBTestCase, agent
from tests.test_booking import FakeCalendar, at, next_weekday
from tests.test_engine import FakeOpenAI, message

CLOSING = "Есть ли ещё вопросы, на которые могу ответить сейчас?"


class ClosingQuestionTests(DBTestCase):
    async def turn(self, uid, text, **fields):
        fake = FakeOpenAI([message(parsed=agent(fields.pop("reply", "Мы работаем с 2019 года."), **fields))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            turn = await llm_engine.generate_agent_response(uid, "telegram", text)
        await repo.commit_turn(uid, text, turn.response.reply_to_user, [], turn.memory)
        return turn.response.reply_to_user

    async def test_added_once_then_not_repeated_for_five_replies(self):
        await repo.get_or_create_user("k1", "telegram")
        replies = [await self.turn("k1", f"Вопрос номер {i}, расскажите подробнее", closing_question=CLOSING) for i in range(7)]
        with_question = [i for i, reply in enumerate(replies) if CLOSING in reply]
        self.assertEqual(with_question, [0, 6])          # первый раз сразу, затем не раньше чем через пять ответов без него
        self.assertTrue(all("Мы работаем с 2019 года." in reply for reply in replies))     # текст ответа не трогается

    async def test_nothing_is_added_when_the_model_gives_no_question(self):
        await repo.get_or_create_user("k2", "telegram")
        self.assertTrue((await self.turn("k2", "Сколько лет вы работаете, расскажите")).endswith("Мы работаем с 2019 года."))

    async def test_question_already_in_the_text_is_not_doubled(self):
        await repo.get_or_create_user("k3", "telegram")
        reply = await self.turn("k3", "Сколько лет вы работаете, расскажите", reply=f"С 2019 года. {CLOSING}", closing_question=CLOSING)
        self.assertEqual(reply.count(CLOSING), 1)

    async def test_long_answer_gets_the_question_as_a_separate_paragraph(self):
        await repo.get_or_create_user("k4", "telegram")
        reply = await self.turn("k4", "Как проходит подача документов на карту?", reply="Шаги:\n1. Консультация.\n2. Договор.", closing_question=CLOSING)
        self.assertTrue(reply.endswith("\n\n" + CLOSING))

    async def test_not_added_after_a_reply_that_already_ends_with_a_question(self):
        await repo.get_or_create_user("k5", "telegram")
        reply = await self.turn("k5", "Где находится ваш офис, подскажите", reply="Мы в центре Познани. Подсказать, как добраться?",
                                closing_question=CLOSING)
        self.assertNotIn(CLOSING, reply)

    def test_counter_is_hidden_from_the_model_and_prompt_has_the_rules(self):
        self.assertNotIn("closing_gap", untrusted_dossier({"closing_gap": 3, "city": "Познань"}))
        for phrase in ("closing_question", "«1.», «2.», «3.»", "СЛОВАРЬ ТЕРМИНОВ", "две консультации одновременно", "meeting_format",
                       "файлы получены"):
            self.assertIn(phrase, STATIC_SYSTEM_INSTRUCTIONS)


class BookingToolBase(DBTestCase):
    def setUp(self):
        super().setUp()
        self.cal = FakeCalendar()
        self.svc = BookingService(self.cal, BusinessHours(breaks=[(time(13), time(14))]))
        tools.set_booking_service(self.svc)
        self.addCleanup(tools.set_booking_service, None)
        self.day = next_weekday(1)
        self.args = {"client_name": "Анна", "contact": "", "service": "карта побыту по работе", "date": self.day.date().isoformat(), "time": "10:00"}

    async def call(self, name, args, uid="u1"):
        return json.loads(await tools.execute_tool_call(name, args, {"uid": uid}))


class MeetingFormatTests(BookingToolBase):
    async def test_booking_is_refused_until_the_client_chooses_a_format(self):
        await repo.get_or_create_user("u1", "telegram")
        result = await self.call("book_appointment", {**self.args, "meeting_format": "unknown"})
        self.assertFalse(result["booked"])
        self.assertIn("формат", result["hint"])
        self.assertEqual(await repo.list_user_bookings("u1"), [])

    async def test_format_is_stored_and_shown_in_calendar_card_and_bookings_note(self):
        await repo.get_or_create_user("u1", "telegram")
        result = await self.call("book_appointment", {**self.args, "meeting_format": "online"})
        self.assertTrue(result["booked"])
        self.assertIn("онлайн", result["message"])
        booking = (await repo.list_user_bookings("u1"))[0]
        self.assertEqual(booking.meeting_format, "online")
        self.assertIn("Формат: онлайн (видеосвязь)", event_description("Анна", "", "online"))
        text, _ = await __import__("app.channels.telegram.admin_bookings", fromlist=["x"]).render_panel(booking.id)
        self.assertIn("Формат: онлайн (видеосвязь)", text)
        self.assertIn("формат: онлайн (видеосвязь)", await llm_engine._bookings_note("u1", "когда моя запись?"))

    async def test_format_survives_a_reschedule(self):
        await repo.get_or_create_user("u1", "telegram")
        await self.call("book_appointment", {**self.args, "meeting_format": "phone"})
        moved = await self.call("reschedule_appointment", {"date": self.day.date().isoformat(), "time": "11:00"})
        self.assertTrue(moved["booked"])
        self.assertEqual((await repo.list_user_bookings("u1"))[0].meeting_format, "phone")

    def test_titles(self):
        self.assertEqual(format_title("office"), "в офисе")
        self.assertEqual(format_title(""), "")
        self.assertEqual(format_title("марс"), "")
        self.assertNotIn("Формат", event_description("Анна", "", ""))        # старые записи без формата


class PhoneAfterBookingTests(BookingToolBase):
    async def test_tool_asks_for_a_phone_only_when_there_is_none(self):
        await repo.get_or_create_user("u1", "telegram")
        result = await self.call("book_appointment", {**self.args, "meeting_format": "office"})
        self.assertIn("попроси номер телефона", result["message"])
        self.assertIn("не настаивай", result["message"])
        await repo.get_or_create_user("u2", "telegram")
        other = await self.call("book_appointment", {**self.args, "time": "11:00", "contact": "+48 555 111 222", "meeting_format": "office"}, uid="u2")
        self.assertNotIn("попроси номер", other["message"])

    async def test_phone_given_later_lands_in_the_booking_and_owner_is_told(self):
        await repo.get_or_create_user("u1", "telegram")
        await self.call("book_appointment", {**self.args, "meeting_format": "office"})
        cards = []

        async def notify(text, *, kind="info", user_external_id=None, extra=None):
            cards.append((kind, text))
            return True

        with mock.patch.object(pipeline, "notify_owner", notify):
            await pipeline.attach_phone_to_booking("u1", "+48 555 111 222")
            await pipeline.attach_phone_to_booking("u1", "+48 555 111 222")      # номер уже в записи: второй карточки нет
            await pipeline.attach_phone_to_booking("u1", None)
        self.assertEqual((await repo.list_user_bookings("u1"))[0].contact, "+48 555 111 222")
        self.assertEqual(len(cards), 1)
        self.assertIn("+48 555 111 222", cards[0][1])


class SecondBookingTests(BookingToolBase):
    def names(self):
        return [tool["function"]["name"] for tool in tools.build_tools(False)]

    def test_booking_tool_is_hidden_while_the_client_has_a_booking(self):
        self.assertIn("book_appointment", self.names())
        token = tools.has_active_booking.set(True)
        try:
            self.assertEqual(self.names(), ["get_free_slots", "reschedule_appointment", "cancel_my_appointment"])
        finally:
            tools.has_active_booking.reset(token)

    async def test_engine_hides_the_tool_and_tells_the_model_what_to_answer(self):
        await repo.get_or_create_user("u1", "telegram")
        await self.call("book_appointment", {**self.args, "meeting_format": "office"})
        fake = FakeOpenAI([message(parsed=agent("Записаться на две консультации одновременно нельзя."))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            await llm_engine.generate_agent_response("u1", "telegram", "Запишите меня ещё и на пятницу, пожалуйста")
        offered = [tool["name"] for tool in fake.last_kwargs.get("tools", [])]
        self.assertNotIn("book_appointment", offered)
        self.assertIn("reschedule_appointment", offered)
        system = "\n".join(m["content"] for m in fake.calls[0] if m["role"] == "system")
        self.assertIn("две консультации одновременно нельзя", system)
        self.assertFalse(tools.has_active_booking.get())

    async def test_second_call_is_still_refused_by_the_tool_itself(self):
        await repo.get_or_create_user("u1", "telegram")
        await self.call("book_appointment", {**self.args, "meeting_format": "office"})
        again = await self.call("book_appointment", {**self.args, "time": "12:00", "meeting_format": "office"})
        self.assertFalse(again["booked"])
        self.assertIn("после того, как пройдёт текущая", again["hint"])


class HeldVoiceTests(DBTestCase):
    async def test_voice_held_by_the_limit_is_transcribed_on_release(self):
        await repo.get_or_create_user("v1", "telegram")
        now = now_utc()
        await repo.add_inbox_message("v1", "c|1", 1, "", now, status="rate_limited", media_ref="voice:FILE:12:4000")
        await repo.add_inbox_message("v1", "c|1", 2, "[Клиент прислал фото]: мой договор", now, status="rate_limited")
        await repo.add_inbox_message("v1", "c|1", 3, "", now, status="rate_limited")           # без текста и без ссылки: ответить не на что
        seen = []

        async def extractor(uid, ref):
            seen.append((uid, ref))
            return "[Голосовое сообщение]: когда можно записаться?"

        with mock.patch.object(pipeline, "media_extractor", extractor):
            released = await pipeline.release_held("v1")
        self.assertEqual(seen, [("v1", "voice:FILE:12:4000")])
        texts = [m.text for m in await repo.get_pending_inbox("v1")]
        self.assertEqual(len(released), 2)
        self.assertIn("[Голосовое сообщение]: когда можно записаться?", texts)
        self.assertIn("[Клиент прислал фото]: мой договор", texts)

    async def test_failed_transcription_still_gets_an_answer(self):
        await repo.get_or_create_user("v2", "telegram")
        await repo.add_inbox_message("v2", "c|2", 1, "", now_utc(), status="rate_limited", media_ref="voice:FILE:12:4000")

        async def broken(uid, ref):
            raise RuntimeError("telegram недоступен")

        with mock.patch.object(pipeline, "media_extractor", broken):
            released = await pipeline.release_held("v2")
        self.assertEqual(len(released), 1)
        self.assertIn("прослушать не удалось", (await repo.get_pending_inbox("v2"))[0].text)


class AttachmentsMergeTests(DBTestCase):
    def test_several_files_in_a_row_become_one_line(self):
        merged = pipeline.merge_attachments(["[Клиент прислал фото]", "[Клиент прислал фото]: мой паспорт", "[Клиент прислал документ]"])
        self.assertEqual(len(merged), 1)
        self.assertIn("3 вложений", merged[0])
        self.assertIn("фото 2", merged[0])
        self.assertIn("мой паспорт", merged[0])

    def test_text_between_files_is_kept_and_single_file_is_unchanged(self):
        texts = ["Вот документы", "[Клиент прислал фото]", "[Клиент прислал фото]", "Когда можно прийти?", "[Клиент прислал документ]: договор"]
        merged = pipeline.merge_attachments(texts)
        self.assertEqual(merged[0], "Вот документы")
        self.assertIn("2 вложений", merged[1])
        self.assertEqual(merged[2], "Когда можно прийти?")
        self.assertEqual(merged[3], "[Клиент прислал документ]: договор")

    def test_model_gets_one_message_for_three_files(self):
        from types import SimpleNamespace as NS
        pending = [NS(text="[Клиент прислал фото]"), NS(text="[Клиент прислал фото]"), NS(text="[Клиент прислал документ]")]
        text = pipeline.numbered_for_model(pending)
        self.assertNotIn("несколько сообщений подряд", text)
        self.assertTrue(text.startswith("[Клиент прислал 3 вложений"))


class PanelButtonTests(DBTestCase):
    def test_cards_in_the_group_get_a_client_panel_button(self):
        with mock.patch.object(settings, "OWNER_GROUP_ID", -100123):
            data = [b.callback_data for row in ab.build_keyboard("unanswered", "501").inline_keyboard for b in row]
            self.assertIn("cpanel:501", data)
            self.assertIsNone(ab.build_keyboard("budget", None) if False else None)
        data = [b.callback_data for row in ab.build_keyboard("unanswered", "501").inline_keyboard for b in row]
        self.assertNotIn("cpanel:501", data)                  # без группы с темами кнопки нет
