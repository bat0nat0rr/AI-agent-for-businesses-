import json
from datetime import datetime, time, timedelta
from unittest import mock

from app.booking import messages
from app.booking.hours import BusinessHours
from app.booking.service import BookingService
from app.config import settings
from app.core import llm_engine, reply_checks as rc, tools
from app.core.timeutils import BUSINESS_TZ, human_date, human_when, now_utc
from app.db import repository as repo
from tests.support import DBTestCase, agent
from tests.test_booking import FakeCalendar, at, next_weekday


class HumanDateTests(DBTestCase):
    def test_no_year_and_weekday_names(self):
        moment = datetime(2026, 11, 9, 10, 30, tzinfo=BUSINESS_TZ)
        self.assertEqual(human_date(moment), "понедельник, 9 ноября")
        self.assertEqual(human_when(moment), "понедельник, 9 ноября, 10:30")
        self.assertNotIn("2026", human_when(moment))

    def test_prompt_has_a_calendar_so_weekdays_are_not_guessed(self):
        text = llm_engine._now_text(now_utc())
        self.assertIn("(сегодня)", text)
        self.assertEqual(text.count("(сегодня)"), 1)
        self.assertGreaterEqual(sum(day in text for day in ("понедельник", "вторник", "среда", "четверг", "пятница")), 5)


class BookingToolFixesTests(DBTestCase):
    def setUp(self):
        super().setUp()
        tools.set_booking_service(BookingService(FakeCalendar(), BusinessHours(breaks=[(time(13), time(14))])))
        self.addCleanup(tools.set_booking_service, None)
        self.day = next_weekday(1).date().isoformat()

    async def book(self, **args):
        data = {"client_name": "Игорь", "contact": "+48 555 111 222", "service": "замена водительских прав", "date": self.day, "time": "10:00"}
        data.update(args)
        return json.loads(await tools.execute_tool_call("book_appointment", data, {"uid": "u1"}))

    async def test_generic_topic_is_refused_and_specific_topic_is_stored(self):
        for topic in ("", "Консультация", "  консультация "):
            result = await self.book(service=topic)
            self.assertFalse(result["booked"])
            self.assertIn("тема", result["reason"])
        result = await self.book()
        self.assertTrue(result["booked"])
        self.assertNotIn("2026", result["when"])                       # дата без года
        saved = (await repo.list_bookings(("confirmed",)))[0][0]
        self.assertEqual(saved.service, "замена водительских прав")

    async def test_booking_without_a_phone_is_accepted(self):
        # Телефон у клиента не выпрашиваем: связь с ним уже есть в чате, в записи остаётся пометка канала
        result = await self.book(contact="")
        self.assertTrue(result["booked"])
        self.assertEqual((await repo.list_user_bookings("u1"))[0].contact, "Telegram (этот чат)")

    async def test_free_slots_come_with_day_names(self):
        result = json.loads(await tools.execute_tool_call("get_free_slots", {"date_from": self.day, "days": 1}, {"uid": "u1"}))
        self.assertIn(self.day, result["day_names"])
        self.assertIn(result["day_names"][self.day].split(",")[0], ("понедельник", "вторник", "среда", "четверг", "пятница"))


class GreetingTests(DBTestCase):
    def test_greeting_is_stripped_in_all_languages(self):
        self.assertEqual(messages.strip_greeting("Здравствуйте! К сожалению, запись отменена."), "К сожалению, запись отменена.")
        self.assertEqual(messages.strip_greeting("Вітаю! Ваш запис скасовано."), "Ваш запис скасовано.")
        self.assertEqual(messages.strip_greeting("Dzień dobry! Wizyta odwołana."), "Wizyta odwołana.")
        self.assertEqual(messages.strip_greeting("Hello! Your appointment is cancelled."), "Your appointment is cancelled.")
        self.assertEqual(messages.strip_greeting("Без приветствия"), "Без приветствия")

    def test_template_without_greeting(self):
        text = messages.template("cancel", "ru", greet=False, old="12.11 10:30")
        self.assertTrue(text.startswith("К сожалению"))
        self.assertTrue(messages.template("cancel", "ru", old="12.11 10:30").startswith("Здравствуйте"))

    async def test_greeting_only_after_two_hours_of_silence(self):
        self.assertTrue(await messages.greeting_needed("nobody"))                 # диалога ещё не было
        await repo.get_or_create_user("u1", "telegram")
        await repo.add_message("u1", "assistant", "привет")
        self.assertFalse(await messages.greeting_needed("u1"))                    # только что писали
        with mock.patch.object(messages, "now_utc", lambda: now_utc() + timedelta(hours=3)):
            self.assertTrue(await messages.greeting_needed("u1"))

    async def test_model_text_loses_its_greeting_when_the_dialogue_is_live(self):
        async def create(**_):
            return mock.Mock(choices=[mock.Mock(message=mock.Mock(content="Здравствуйте! Предлагаем перенести запись с 10.11 10:00 на 11.11 12:00. Подойдёт?"))])

        client = mock.Mock(chat=mock.Mock(completions=mock.Mock(create=create)))
        with mock.patch.object(llm_engine, "openai_client", client):
            text = await messages.compose_client_message("move", language="ru", old="10.11 10:00", new="11.11 12:00", greet=False)
        self.assertTrue(text.startswith("Предлагаем"))


class RateLimitTests(DBTestCase):
    async def test_owner_bonus_lifts_the_hourly_limit_too(self):
        await repo.get_or_create_user("u1", "telegram")
        with mock.patch.object(settings, "RATE_LIMIT_PER_HOUR", 2):
            for i in range(2):
                await repo.add_inbox_message("u1", "c", f"m{i}", "текст", now_utc())
            self.assertFalse((await repo.check_rate_limit("u1")).allowed)
            await repo.grant_bonus_daily_limit("u1")
            self.assertTrue((await repo.check_rate_limit("u1")).allowed)         # бот снова отвечает


class NoNeedlessEscalationTests(DBTestCase):
    async def test_questions_about_cancellation_do_not_call_the_manager(self):
        svc = BookingService(FakeCalendar(), BusinessHours())
        booking = await svc.book("u1", "Анна", "", "замена прав", at(next_weekday(1), 10))
        await svc.cancel(booking.id)
        for note in (await llm_engine._bookings_note("u1", "Почему отменили запись?"), await llm_engine._bookings_note("nobody", "Мою запись отменили?")):
            self.assertNotIn("needs_human_escalation=true", note)
        self.assertIn("не ставь", await llm_engine._bookings_note("u1", "Почему отменили запись?"))
        self.assertNotIn("2026", await llm_engine._bookings_note("u1", "Почему отменили запись?"))       # даты без года


class GuardReplyTests(DBTestCase):
    async def run_guard(self, first, retries, tool_log=None):
        results = iter(retries)

        async def fake_run(messages, external_id, has_awaiting, log, hold=False):
            return next(results)

        messages_list = [{"role": "system", "content": "x"}]
        with mock.patch.object(llm_engine, "_run_model", fake_run):
            result = await llm_engine._guard_reply(messages_list, "u1", False, first, tool_log if tool_log is not None else [])
        return result, messages_list

    async def test_unbacked_booking_claim_is_retried_and_replaced_with_the_fixed_reply(self):
        first = agent("Запись на консультацию успешно оформлена на 13 ноября в 10:00.")
        fixed = agent("Подскажите, пожалуйста, как к Вам обращаться?")
        result, sent = await self.run_guard(first, [fixed])
        self.assertEqual(result.reply_to_user, "Подскажите, пожалуйста, как к Вам обращаться?")
        self.assertIn("book_appointment", sent[-1]["content"])

    async def test_claim_that_survives_the_retry_becomes_a_safe_reply(self):
        claim = "Запись на консультацию подтверждена на 10:00."
        result, _ = await self.run_guard(agent(claim), [agent(claim)])
        self.assertEqual(result.reply_to_user, rc.SAFE_REPLIES["ru"])
        self.assertFalse(result.needs_human_escalation)

    async def test_real_booking_in_this_turn_is_not_touched(self):
        log = [{"name": "book_appointment", "result": json.dumps({"booked": True}, ensure_ascii=False)}]
        result, _ = await self.run_guard(agent("Запись на консультацию успешно оформлена на 12 ноября в 10:30."), [], log)
        self.assertIn("успешно оформлена", result.reply_to_user)

    async def test_mixed_languages_trigger_one_rewrite(self):
        mixed = agent("W przypadku karty pobytu po biznesie, będziemy musieli złożyć dokumenty w urzędzie. Сроки составляют 5-8 месяцев.")
        clean = agent("Для карты побыту по бизнесу нужно подать документы в urząd. Сроки: 5-8 месяцев.")
        result, sent = await self.run_guard(mixed, [clean])
        self.assertEqual(result.reply_to_user, clean.reply_to_user)
        self.assertIn("русский", sent[-1]["content"])

    async def test_clean_reply_makes_no_extra_model_calls(self):
        result, sent = await self.run_guard(agent("Замена прав стоит 650 PLN."), [])
        self.assertEqual(result.reply_to_user, "Замена прав стоит 650 PLN.")
        self.assertEqual(len(sent), 1)
