"""Почта: ответ на письмо всегда черновик, поэтому по письму модель не может записать, перенести или отменить запись.
Раньше запись попадала в календарь сразу, хотя владелец ещё не отправил (и мог удалить) письмо с подтверждением."""
import json
from datetime import time
from unittest import mock

from app.booking.hours import BusinessHours
from app.booking.service import BookingService
from app.core import llm_engine, tools
from app.core.prompts import EMAIL_CHANNEL_RULES
from app.db import repository as repo
from tests.support import DBTestCase, agent
from tests.test_booking import FakeCalendar, next_weekday
from tests.test_engine import FakeOpenAI, function_call, message


def tool_call(name: str, arguments: dict):
    return function_call("call_1", name, json.dumps(arguments, ensure_ascii=False))


class EmailViewOnlyTests(DBTestCase):
    def setUp(self):
        super().setUp()
        self.cal = FakeCalendar()
        tools.set_booking_service(BookingService(self.cal, BusinessHours(breaks=[(time(13), time(14))])))
        self.addCleanup(tools.set_booking_service, None)
        self.day = next_weekday(1).date().isoformat()
        self.booking_args = {"client_name": "Анна", "contact": "", "service": "замена водительских прав", "date": self.day, "time": "10:00"}

    def names(self):
        return [tool["function"]["name"] for tool in tools.build_tools(True)]

    def test_view_only_shows_only_free_slots(self):
        token = tools.view_only.set(True)
        try:
            self.assertEqual(self.names(), ["get_free_slots"])
        finally:
            tools.view_only.reset(token)
        self.assertIn("book_appointment", self.names())           # вне почты набор прежний

    async def test_changing_tools_are_refused_even_if_the_model_calls_them(self):
        token = tools.view_only.set(True)
        try:
            for name, args in (("book_appointment", self.booking_args), ("reschedule_appointment", {"date": self.day, "time": "11:00"}),
                               ("cancel_my_appointment", {"reason": ""}), ("answer_reschedule", {"accepted": True})):
                result = json.loads(await tools.execute_tool_call(name, args, {"uid": "anna@example.com"}))
                self.assertFalse(result.get("booked") or result.get("cancelled") or result.get("done"), name)
                self.assertIn("менеджер", result["reason"])
            slots = json.loads(await tools.execute_tool_call("get_free_slots", {"date_from": self.day, "days": 1}, {"uid": "anna@example.com"}))
            self.assertIn("10:00", slots["available"][self.day])   # смотреть свободное время по-прежнему можно
        finally:
            tools.view_only.reset(token)
        self.assertEqual(await repo.list_user_bookings("anna@example.com"), [])
        self.assertEqual(self.cal.events, {})

    async def test_email_turn_offers_the_model_no_booking_tools_and_books_nothing(self):
        await repo.get_or_create_user("anna@example.com", "email")
        fake = FakeOpenAI([message(tool_calls=[tool_call("book_appointment", self.booking_args)]),
                           message(parsed=agent("Свободно во вторник в 10:00 или 11:00. Запись оформит менеджер после Вашего ответа."))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            turn = await llm_engine.generate_agent_response("anna@example.com", "email", "Тема письма: запись\n\nЗапишите меня на вторник в 10:00")
        offered = [tool["name"] for tool in fake.last_kwargs.get("tools", [])]
        self.assertEqual(offered, ["get_free_slots"])
        self.assertEqual(turn.held_booking_ids, [])
        self.assertEqual(await repo.list_user_bookings("anna@example.com"), [])
        self.assertEqual(self.cal.events, {})
        self.assertFalse(tools.view_only.get())                   # после хода режим снят

    async def test_telegram_turn_still_gets_all_tools(self):
        await repo.get_or_create_user("t1", "telegram")
        fake = FakeOpenAI([message(parsed=agent("Здравствуйте."))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            await llm_engine.generate_agent_response("t1", "telegram", "Здравствуйте")
        offered = [tool["name"] for tool in fake.last_kwargs.get("tools", [])]
        self.assertEqual(offered, ["get_free_slots", "book_appointment", "reschedule_appointment", "cancel_my_appointment"])

    def test_email_rules_tell_the_model_who_books(self):
        self.assertIn("запись оформит менеджер", EMAIL_CHANNEL_RULES)

    def test_dead_stub_is_gone(self):
        self.assertFalse(hasattr(tools, "register_consultation_lead"))
