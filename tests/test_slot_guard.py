import json
from datetime import time
from unittest import mock

from app.booking.hours import BusinessHours
from app.booking.service import BookingService
from app.core import llm_engine, reply_checks as rc, tools
from app.db import repository as repo
from tests.support import DBTestCase, agent
from tests.test_booking import FakeCalendar, at, next_weekday


class SlotGuardTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.svc = BookingService(FakeCalendar(), BusinessHours(breaks=[(time(13), time(14))]))
        tools.set_booking_service(self.svc)
        self.addCleanup(tools.set_booking_service, None)
        self.day = next_weekday(1)
        await self.svc.book("other", "Занято", "+48555000000", "x", at(self.day, 11))        # вторник 11:00 занято
        await repo.get_or_create_user("u1", "telegram")

    async def guard(self, first, second=None, tool_log=None, hint_sink=None):
        results = iter([second] if second else [])

        async def fake_run(messages, external_id, has_awaiting, log, hold=False):
            return next(results)

        messages = [{"role": "system", "content": "x"}]
        with mock.patch.object(llm_engine, "_run_model", fake_run):
            result = await llm_engine._guard_reply(messages, "u1", False, first, tool_log if tool_log is not None else [], False)
        return result, messages

    def request(self, hhmm, reply, day=None):
        return agent(reply, requested_date=(day or self.day).date().isoformat(), requested_time=hhmm)

    async def test_busy_slot_accepted_by_the_model_is_corrected(self):
        accepted = self.request("11:00", "Записываю Вас на 11:00. Укажите телефон.")
        fixed = self.request("11:00", "К сожалению, 11:00 занято. Свободно: 09:00, 10:00. Какое время подходит?")
        result, sent = await self.guard(accepted, fixed)
        self.assertIn("занято", result.reply_to_user)
        self.assertIn("ЗАНЯТО", sent[-1]["content"])
        self.assertIn("09:00", sent[-1]["content"])                                          # в подсказке настоящий список свободных

    async def test_free_slot_refused_by_the_model_is_corrected(self):
        refused = self.request("10:00", "К сожалению, 10:00 занято.")
        fixed = self.request("10:00", "Отлично, записываю. Укажите телефон.")
        result, sent = await self.guard(refused, fixed)
        self.assertIn("записываю", result.reply_to_user)
        self.assertIn("СВОБОДНО", sent[-1]["content"])

    async def test_a_stubborn_model_gets_the_calendar_reply_instead(self):
        wrong = self.request("11:00", "Записываю Вас на 11:00.")
        result, _ = await self.guard(wrong, wrong)
        self.assertTrue(result.reply_to_user.startswith("К сожалению"))
        self.assertIn("09:00", result.reply_to_user)                                          # список свободных из календаря

    async def test_consistent_replies_are_left_alone(self):
        busy_ok = self.request("11:00", "К сожалению, 11:00 занято. Свободно: 09:00, 10:00.")
        result, sent = await self.guard(busy_ok)
        self.assertEqual(result.reply_to_user, busy_ok.reply_to_user)
        self.assertEqual(len(sent), 1)

    async def test_no_requested_time_means_no_check(self):
        result, sent = await self.guard(agent("К сожалению, мы не занимаемся открытием фирм."))
        self.assertEqual(len(sent), 1)

    async def test_the_clients_own_booking_time_is_not_a_conflict(self):
        await self.svc.book("u1", "Игорь", "+48555111222", "замена прав", at(self.day, 10))
        reply = self.request("10:00", "Да, у Вас запись на 10:00.")
        result, sent = await self.guard(reply)
        self.assertEqual(len(sent), 1)                                                         # без повторных попыток

    async def test_weekend_is_busy(self):
        saturday = next_weekday(5)
        reply = self.request("10:00", "Записываю Вас на субботу.", day=saturday)
        fixed = self.request("10:00", "К сожалению, в субботу не принимаем.", day=saturday)
        result, sent = await self.guard(reply, fixed)
        self.assertIn("не принимаем", result.reply_to_user)
        self.assertIn("не работает", sent[-1]["content"])

    async def test_correct_closed_day_reply_is_not_replaced(self):
        """Живой прогон на gpt-6-luna: верный ответ о выходном подменялся шаблоном «в этот день свободного времени нет»."""
        saturday = next_weekday(5)
        for language, text in (
                ("ru", "В субботу агентство не работает. Могу предложить понедельник в 09:00 или 10:00."),
                ("ru", "В субботу приёма нет. Ближайший рабочий день — понедельник: свободны 09:00, 09:30 и 10:00."),
                ("uk", "У суботу агентство не працює. Можу запропонувати понеділок о 09:00."),
                ("uk", "У суботу прийому немає. Найближчий день — понеділок."),
                ("pl", "W sobotę biuro jest nieczynne. Mogę zaproponować poniedziałek o 09:00."),
                ("pl", "W sobotę nie przyjmujemy. Najbliższy termin to poniedziałek."),
                ("en", "We are closed on Saturday. I can offer Monday at 09:00.")):
            with self.subTest(text=text):
                reply = self.request("11:00", text, day=saturday)
                reply.detected_language = language
                result, sent = await self.guard(reply)
                self.assertEqual(result.reply_to_user, text)
                self.assertEqual(len(sent), 1)                                                # без повторной платной попытки

    async def test_a_stubborn_model_on_a_day_off_gets_a_closed_day_reply(self):
        saturday = next_weekday(5)
        wrong = self.request("11:00", "Записываю Вас на субботу в 11:00.", day=saturday)
        result, _ = await self.guard(wrong, wrong)
        self.assertIn("не работает", result.reply_to_user)
        self.assertNotIn("свободного времени нет", result.reply_to_user)

    async def test_closed_day_words_do_not_count_as_refusal_of_a_free_slot(self):
        """На рабочий день с свободным временем упоминание выходных не является отказом."""
        reply = self.request("10:00", "10:00 свободно (в выходные мы не работаем). Укажите телефон.")
        result, sent = await self.guard(reply)
        self.assertEqual(len(sent), 1)

    def test_refusal_words(self):
        self.assertTrue(rc.refuses("К сожалению, на это время нет мест."))
        self.assertTrue(rc.refuses("Niestety ten termin jest zajęty."))
        self.assertFalse(rc.refuses("Записываю Вас на 10:00."))


class OneActiveBookingTests(DBTestCase):
    async def test_second_booking_is_refused_while_the_first_is_active(self):
        tools.set_booking_service(BookingService(FakeCalendar(), BusinessHours(breaks=[(time(13), time(14))])))
        self.addCleanup(tools.set_booking_service, None)
        day = next_weekday(1).date().isoformat()

        async def book(hhmm):
            return json.loads(await tools.execute_tool_call(
                "book_appointment", {"client_name": "Игорь", "contact": "+48 555 111 222", "service": "замена прав", "date": day, "time": hhmm},
                {"uid": "u1"}))

        self.assertTrue((await book("10:00"))["booked"])
        second = await book("12:00")
        self.assertFalse(second["booked"])
        self.assertIn("уже есть действующая запись", second["reason"])
        first = (await repo.list_bookings(("confirmed",)))[0][0]
        await tools.get_booking_service().cancel(first.id)
        self.assertTrue((await book("12:00"))["booked"])                                         # после отмены можно записаться снова


class ClosedDayTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.svc = BookingService(FakeCalendar(), BusinessHours())
        tools.set_booking_service(self.svc)
        self.addCleanup(tools.set_booking_service, None)
        await repo.get_or_create_user("u1", "telegram")

    async def test_request_for_a_day_off_gets_a_closed_day_hint_not_a_busy_one(self):
        saturday = next_weekday(5)
        accepted = agent("Записываю Вас на 10:00.", requested_date=saturday.date().isoformat(), requested_time="10:00")
        fixed = agent("В субботу мы не работаем. Могу предложить понедельник.", requested_date=saturday.date().isoformat(), requested_time="10:00")
        results = iter([fixed])

        async def fake_run(messages, external_id, has_awaiting, log, hold=False):
            return next(results)

        messages = [{"role": "system", "content": "x"}]
        with mock.patch.object(llm_engine, "_run_model", fake_run):
            await llm_engine._guard_reply(messages, "u1", False, accepted, [], False)
        self.assertIn("не работает", messages[-1]["content"])
        self.assertNotIn("ЗАНЯТО", messages[-1]["content"])

    async def test_calendar_note_lists_non_working_days(self):
        note = await llm_engine._calendar_note("Хочу записаться", llm_engine.now_utc())
        self.assertIn("НЕРАБОЧИЕ ДНИ", note)
        self.assertIn("не работает", note)


class CancelClaimGuardTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.svc = BookingService(FakeCalendar(), BusinessHours())
        tools.set_booking_service(self.svc)
        self.addCleanup(tools.set_booking_service, None)
        await repo.get_or_create_user("u1", "telegram")
        await self.svc.book("u1", "Анна", "+48 555 111 222", "x", at(next_weekday(1), 10))

    async def guard(self, first, second, tool_log=None):
        results = iter([second])

        async def fake_run(messages, external_id, has_awaiting, log, hold=False):
            return next(results)

        messages = [{"role": "system", "content": "x"}]
        with mock.patch.object(llm_engine, "_run_model", fake_run):
            result = await llm_engine._guard_reply(messages, "u1", False, first, tool_log or [], False)
        return result, messages

    async def test_cancel_claim_without_the_tool_is_retried_then_replaced(self):
        lie = agent("Ваша запись отменена.")
        result, sent = await self.guard(lie, lie)
        self.assertIn("cancel_my_appointment", sent[-1]["content"])
        self.assertIn("пока не отменена", result.reply_to_user)

    async def test_cancel_claim_backed_by_the_tool_passes(self):
        log = [{"name": "cancel_my_appointment", "result": json.dumps({"cancelled": True}, ensure_ascii=False)}]
        ok = agent("Ваша запись отменена.")
        result, sent = await self.guard(ok, ok, log)
        self.assertEqual(result.reply_to_user, "Ваша запись отменена.")
        self.assertEqual(len(sent), 1)
