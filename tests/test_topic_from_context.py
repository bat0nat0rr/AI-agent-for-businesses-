import json
from datetime import time

from app.booking.hours import BusinessHours
from app.booking.service import BookingService
from app.core import tools
from app.db import repository as repo
from tests.support import DBTestCase
from tests.test_booking import FakeCalendar, next_weekday


class TopicFromContextTests(DBTestCase):
    def setUp(self):
        super().setUp()
        tools.set_booking_service(BookingService(FakeCalendar(), BusinessHours(breaks=[(time(13), time(14))])))
        self.addCleanup(tools.set_booking_service, None)
        self.day = next_weekday(1).date().isoformat()

    async def book(self, service):
        return json.loads(await tools.execute_tool_call(
            "book_appointment", {"client_name": "Игорь", "contact": "+48 555 111 222", "service": service, "date": self.day, "time": "10:00"},
            {"uid": "u1"}))

    async def test_generic_topic_is_replaced_by_the_service_from_the_conversation(self):
        await repo.get_or_create_user("u1", "telegram")
        await repo.update_user_memory("u1", new_dossier_facts={"target_service": "Замена водительских прав"})
        result = await self.book("Консультация")
        self.assertTrue(result["booked"])
        saved = (await repo.list_bookings(("confirmed",)))[0][0]
        self.assertEqual(saved.service, "Замена водительских прав")

    async def test_without_context_the_bot_is_told_to_look_in_the_conversation_first(self):
        await repo.get_or_create_user("u1", "telegram")
        result = await self.book("консультация")
        self.assertFalse(result["booked"])
        self.assertIn("в разговоре", result["hint"])

    async def test_a_specific_topic_from_the_model_is_kept(self):
        await repo.get_or_create_user("u1", "telegram")
        await repo.update_user_memory("u1", new_dossier_facts={"target_service": "Подбор квартиры"})
        self.assertTrue((await self.book("замена прав"))["booked"])
        self.assertEqual((await repo.list_bookings(("confirmed",)))[0][0].service, "замена прав")
