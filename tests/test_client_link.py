"""Изоляция клиентов и привязка к базе: до подтверждения личности модель не получает ничего из CRM, номер у клиента не просят,
владелец привязывает аккаунт один раз; чужие бизнес-подключения не обслуживаются; выгрузка не исполняется как формулы."""
import json
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest import mock

from app.channels.telegram import admin_bot, business
from app.config import settings
from app.core import llm_engine, pipeline, tools
from app.core.client_profile import client_stage
from app.core.export import safe_cell
from app.core.prompts import NOT_LINKED_CRM_BLOCK, build_system_prompt
from app.core.timeutils import now_utc
from app.db import repository as r
from app.knowledge import business_data
from app.knowledge.business_data import crm_card_view, find_client_by_telegram_id, find_client_in_business_crm
from tests.support import DBTestCase, agent
from tests.test_business import CONN, OWNER, BusinessTestBase, msg
from tests.test_engine import FakeOpenAI, crm_section, message

CRM_PHONE = "555100200"


class UnverifiedSeesNothingTests(DBTestCase):
    def test_card_view_is_empty_until_identity_is_confirmed(self):
        card = find_client_in_business_crm(CRM_PHONE)
        self.assertIsNone(crm_card_view(card, verified=False))
        self.assertIn("current_stage", crm_card_view(card, verified=True))

    async def test_named_phone_reveals_neither_stage_nor_presence_in_the_base(self):
        await r.get_or_create_user("a1", "telegram")
        await r.get_or_create_user("a2", "telegram")
        found = FakeOpenAI([message(parsed=agent("Уточню у специалиста."))])
        with mock.patch.object(llm_engine, "openai_client", found):
            turn = await llm_engine.generate_agent_response("a1", "telegram", f"Мой номер {CRM_PHONE}, как моё дело?")
        missing = FakeOpenAI([message(parsed=agent("Уточню у специалиста."))])
        with mock.patch.object(llm_engine, "openai_client", missing):
            await llm_engine.generate_agent_response("a2", "telegram", "Мой номер 559222333, как моё дело?")
        section = crm_section(found.calls[0][0]["content"])
        self.assertEqual(section.strip(), "БИЗНЕСА ПО ЭТОМУ КЛИЕНТУ ===\n" + NOT_LINKED_CRM_BLOCK)
        self.assertNotIn("отпечат", section)
        # Найденный и ненайденный номер дают модели одинаковый раздел: по ответу нельзя понять, клиент ли этот человек
        self.assertEqual(section, crm_section(missing.calls[0][0]["content"]))
        self.assertEqual(turn.verification_phone, CRM_PHONE)      # владельцу при этом уходит запрос подтверждения

    async def test_link_request_is_raised_only_for_unlinked_client(self):
        await r.get_or_create_user("a3", "telegram")
        fake = FakeOpenAI([message(parsed=agent("Уточню у специалиста.", asks_about_own_case=True))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            turn = await llm_engine.generate_agent_response("a3", "telegram", "Когда мои отпечатки?")
        self.assertTrue(turn.link_request)
        await r.set_verified_phone("a3", CRM_PHONE)
        fake = FakeOpenAI([message(parsed=agent("Отпечатки 12 ноября.", asks_about_own_case=True))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            turn = await llm_engine.generate_agent_response("a3", "telegram", "Когда мои отпечатки?")
        self.assertFalse(turn.link_request)
        self.assertIn("отпечат", crm_section(fake.calls[0][0]["content"]))

    def test_prompt_never_tells_the_model_to_ask_for_a_phone(self):
        prompt = build_system_prompt("прайс", None, None, {}, "", "сейчас")
        self.assertNotIn("попроси клиента написать свой номер", prompt)
        self.assertIn("Телефон не проси", prompt)
        self.assertIn("НЕ проси номер телефона", prompt)


class TelegramIdColumnTests(DBTestCase):
    async def test_id_from_the_table_links_the_account_without_any_question(self):
        rows = [dict(find_client_in_business_crm(CRM_PHONE), telegram_id="777001")]
        with mock.patch.object(business_data, "_load_crm_rows", lambda: rows):
            self.assertIsNone(find_client_by_telegram_id("777002"))
            self.assertIsNone(find_client_by_telegram_id(""))
            self.assertIsNone(find_client_by_telegram_id("abc"))
            await r.get_or_create_user("777001", "telegram")
            fake = FakeOpenAI([message(parsed=agent("Отпечатки 12 ноября."))])
            with mock.patch.object(llm_engine, "openai_client", fake):
                turn = await llm_engine.generate_agent_response("777001", "telegram", "Когда мои отпечатки?")
        self.assertEqual(turn.memory["verified_phone"], CRM_PHONE)
        self.assertIn("ПОДТВЕРЖДЕНА", crm_section(fake.calls[0][0]["content"]))


class ClientStageTests(DBTestCase):
    def stage(self, row, verified, days_ago=None, just=False):
        now = now_utc()
        user = NS(verified_at=None if days_ago is None else now - timedelta(days=days_ago))
        return client_stage(user, row, verified, now, just_verified=just)

    def test_stage_follows_link_age_and_old_client_mark(self):
        row = {"phone": CRM_PHONE, "old_client": ""}
        self.assertEqual(self.stage(None, False), "lead")
        self.assertEqual(self.stage(row, False), "lead")
        self.assertEqual(self.stage(row, True, days_ago=1), "new_client")
        self.assertEqual(self.stage(row, True, days_ago=settings.NEW_CLIENT_DAYS + 1), "existing")
        self.assertEqual(self.stage(row, True, just=True), "new_client")
        self.assertEqual(self.stage(row, True), "existing")                       # подтверждён до появления отметки времени
        self.assertEqual(self.stage({"phone": CRM_PHONE, "old_client": "Да"}, True, days_ago=0, just=True), "existing")

    def test_stage_is_written_into_the_prompt(self):
        self.assertIn("ДЕЙСТВУЮЩИЙ КЛИЕНТ", build_system_prompt("прайс", None, None, {}, "", "сейчас", client_stage="existing").split("ДИНАМИЧЕСКОЕ ДОСЬЕ")[1])
        self.assertIn("НОВЫЙ", build_system_prompt("прайс", None, None, {}, "", "сейчас").split("ДИНАМИЧЕСКОЕ ДОСЬЕ")[1])

    async def test_confirmation_time_is_stored_and_cleared(self):
        await r.get_or_create_user("s1", "telegram")
        await r.set_verified_phone("s1", CRM_PHONE)
        self.assertIsNotNone((await r.get_user("s1")).verified_at)
        await r.set_verified_phone("s1", None)
        self.assertIsNone((await r.get_user("s1")).verified_at)


class OwnerLinkTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.followups: list[str] = []

        async def followup(uid):
            self.followups.append(uid)
            return True

        patcher = mock.patch.object(admin_bot.hooks, "followup_after_link", followup)
        patcher.start()
        self.addCleanup(patcher.stop)
        await r.get_or_create_user("l1", "telegram")

    async def test_owner_reply_with_phone_links_the_client(self):
        status = await admin_bot.link_client_by_phone("l1", "+48 555 100 200")
        self.assertTrue(status.startswith("✅"))
        self.assertEqual((await r.get_user("l1")).verified_phone, CRM_PHONE)
        self.assertEqual(self.followups, ["l1"])

    async def test_wrong_or_unknown_number_links_nothing(self):
        for text in ("это он", "559 222 333"):
            status = await admin_bot.link_client_by_phone("l1", text)
            self.assertFalse(status.startswith("✅"))
        self.assertIsNone((await r.get_user("l1")).verified_phone)
        self.assertEqual(self.followups, [])

    async def test_link_card_remembers_its_client(self):
        bot = NS(send_message=mock.AsyncMock(return_value=NS(message_id=4242)))
        await admin_bot.deliver_card(bot, pipeline.LINK_CARD_TEXT, "link", "l1", None)
        self.assertEqual(await r.get_state(admin_bot.link_card_key(4242)), "l1")

    async def test_followup_puts_the_waiting_question_back_in_the_queue(self):
        adapter = NS(channel="telegram")
        await r.add_inbox_message("l1", "chat-1", "m1", "Когда отпечатки?", now_utc(), status="processed")
        with mock.patch.object(pipeline, "kick_pending", mock.AsyncMock(return_value=True)) as kick:
            self.assertFalse(await pipeline.followup_after_link(adapter, "l1"))     # клиент ничего не ждал
            await r.set_state(pipeline.link_wait_key("l1"), "1")
            self.assertTrue(await pipeline.followup_after_link(adapter, "l1"))
            kick.assert_awaited_once()
        self.assertEqual([m.text for m in await r.get_pending_inbox("l1")], [pipeline.LINK_FOLLOWUP_TEXT])
        self.assertFalse(await r.get_state(pipeline.link_wait_key("l1")))


class ForeignBusinessConnectionTests(BusinessTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        business._grandfathered = None
        self.addCleanup(setattr, business, "_grandfathered", None)
        self.accepted = mock.AsyncMock()
        self.owner_messages = mock.AsyncMock()
        for name, fake in (("accept_incoming", self.accepted), ("handle_owner_message", self.owner_messages)):
            patcher = mock.patch.object(pipeline, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_connection_that_worked_before_is_still_served(self):
        await business.handle_message(self.bot, msg(555))
        self.accepted.assert_awaited_once()

    async def test_stranger_connection_is_ignored_and_owner_is_warned(self):
        await business._grandfathered_owners()
        stranger = NS(id="conn-evil", user=NS(id=666), is_enabled=True, rights=NS(can_reply=True, can_read_messages=True))
        await business.handle_connection(stranger)
        self.assertEqual([kind for kind, _ in self.biz_notes], ["error"])
        self.assertIn("666", self.biz_notes[0][1])
        await business.handle_message(self.bot, msg(555, business_connection_id="conn-evil"))               # «клиент» в чужом чате
        await business.handle_message(self.bot, msg(555, from_id=666, business_connection_id="conn-evil"))   # сам посторонний «владелец»
        self.accepted.assert_not_awaited()
        self.owner_messages.assert_not_awaited()

    async def test_configured_second_account_is_allowed(self):
        await business._grandfathered_owners()
        with mock.patch.object(settings, "BUSINESS_OWNER_IDS", "111, 666"):
            self.assertTrue(await business.is_allowed_owner(666))
        self.assertFalse(await business.is_allowed_owner(666))
        self.assertTrue(await business.is_allowed_owner(settings.ADMIN_TELEGRAM_ID))
        self.assertFalse(await business.is_allowed_owner(None))

    async def test_unknown_owner_means_nothing_is_processed(self):
        with mock.patch.object(business, "owner_id_for", mock.AsyncMock(return_value=None)):
            await business.handle_message(self.bot, msg(555, from_id=OWNER))
        self.accepted.assert_not_awaited()
        self.owner_messages.assert_not_awaited()

    async def test_third_party_in_the_chat_is_not_a_client(self):
        await business.handle_message(self.bot, msg(555, from_id=999))
        self.accepted.assert_not_awaited()
        await business.handle_message(self.bot, msg(555, from_id=OWNER))
        self.owner_messages.assert_awaited_once()


class ExportFormulaTests(DBTestCase):
    def test_cells_that_look_like_formulas_become_text(self):
        for bad in ("=HYPERLINK(\"http://x\")", "+48555100200", "-1+1", "@SUM(A1)"):
            self.assertEqual(safe_cell(bad), "'" + bad)
        self.assertEqual(safe_cell("Добрый день"), "Добрый день")
        self.assertEqual(safe_cell(5), 5)

    async def test_client_text_in_the_export_is_neutralised(self):
        import io
        import zipfile
        from app.core.export import build_export_zip
        await r.get_or_create_user("e1", "telegram")
        await r.add_message("e1", "user", "=cmd|' /C calc'!A0")
        archive = zipfile.ZipFile(io.BytesIO(await build_export_zip()))
        self.assertIn("'=cmd|", archive.read("messages.csv").decode("utf-8-sig"))


class BookingWithoutPhoneTests(DBTestCase):
    async def test_booking_does_not_require_a_phone(self):
        from datetime import time
        from app.booking.hours import BusinessHours
        from app.booking.service import BookingService
        from tests.test_booking import FakeCalendar, next_weekday
        tools.set_booking_service(BookingService(FakeCalendar(), BusinessHours(breaks=[(time(13), time(14))])))
        self.addCleanup(tools.set_booking_service, None)
        await r.get_or_create_user("b1", "telegram")
        day = next_weekday(1).date().isoformat()
        result = json.loads(await tools.execute_tool_call(
            "book_appointment", {"client_name": "Анна", "contact": "", "service": "замена прав", "date": day, "time": "10:00"}, {"uid": "b1"}))
        self.assertTrue(result["booked"])
        self.assertEqual((await r.list_user_bookings("b1"))[0].contact, "Telegram (этот чат)")
