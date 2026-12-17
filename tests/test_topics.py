"""Темы клиентов в группе владельца, перенос истории и цитаты клиента."""
import asyncio
import csv
import json
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import update
from aiogram.methods import SendMessage

from app.channels.telegram import admin_bot as ab
from app.channels.telegram import admins, business, topics
from app.config import settings
from app.core import history_import as hi
from app.core import notifications
from app.core.timeutils import now_utc
from app.db.base import async_session
from app.db.models import User
from app.db import repository as r
from app.knowledge import business_data
from tests.support import DBTestCase

GROUP = -1001234567890


def bad_request(text: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=SendMessage(chat_id=1, text="x"), message=text)


class FakeBot:
    """Группа с темами: помнит созданные темы и отправленные сообщения; сбои задаются списком."""

    def __init__(self):
        self.topics: dict[int, str] = {}
        self.sent: list[dict] = []
        self.created = 0
        self.reopened: list[int] = []
        self.closed: list[int] = []
        self.renamed: list[tuple[int, str]] = []
        self.deleted_threads: set[int] = set()
        self.closed_threads: set[int] = set()
        self.fail_group = False

    async def create_forum_topic(self, chat_id, name):
        await asyncio.sleep(0)
        self.created += 1
        thread = 100 + self.created
        self.topics[thread] = name
        return NS(message_thread_id=thread)

    async def edit_forum_topic(self, chat_id, message_thread_id, name):
        self.renamed.append((message_thread_id, name))
        self.topics[message_thread_id] = name

    async def reopen_forum_topic(self, chat_id, message_thread_id):
        self.reopened.append(message_thread_id)
        self.closed_threads.discard(message_thread_id)

    async def close_forum_topic(self, chat_id, message_thread_id):
        self.closed.append(message_thread_id)
        self.closed_threads.add(message_thread_id)

    async def send_message(self, **kwargs):
        thread = kwargs.get("message_thread_id")
        if kwargs.get("chat_id") == GROUP:
            if self.fail_group:
                raise RuntimeError("группа недоступна")
            if thread in self.deleted_threads:
                raise bad_request("Bad Request: message thread not found")
            if thread in self.closed_threads:
                raise bad_request("Bad Request: TOPIC_CLOSED")
        self.sent.append(kwargs)
        return NS(message_id=len(self.sent))

    def group_texts(self, thread=None):
        return [m["text"] for m in self.sent if m.get("chat_id") == GROUP and (thread is None or m.get("message_thread_id") == thread)]


class GroupCase(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for name, value in (("OWNER_GROUP_ID", GROUP), ("TOPIC_ARCHIVE_DAYS", 30)):
            patcher = mock.patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.bot = FakeBot()

    async def make_user(self, uid, name=None, messages=()):
        await r.get_or_create_user(uid, "telegram")
        if name:
            async with async_session() as session:
                await session.execute(update(User).where(User.external_id == uid).values(name=name))
                await session.commit()
        for role, text in messages:
            await r.add_message(uid, role, text)


class RefTests(GroupCase):
    def test_group_has_its_own_ref_slot(self):
        private = admins.make_ref(1, 55)
        grouped = admins.make_ref(GROUP, 55)
        self.assertNotEqual(private, grouped)
        self.assertEqual(admins.split_ref(grouped), (GROUP, 55))
        self.assertEqual(admins.split_ref(private), (1, 55))

    def test_without_group_refs_are_unchanged(self):
        with mock.patch.object(settings, "OWNER_GROUP_ID", 0):
            self.assertEqual(admins.make_ref(1, 55), 55)
            self.assertEqual(admins.split_ref(55), (1, 55))


class TopicTests(GroupCase):
    async def test_title_uses_name_or_id(self):
        await self.make_user("501", name="Анна")
        user = await r.get_user("501")
        self.assertEqual(topics.topic_title(user, "501"), "Анна · 501")
        self.assertEqual(topics.topic_title(None, "502"), "Клиент 502")
        self.assertTrue(topics.topic_title(None, "x@y.com").startswith("✉️"))
        self.assertLessEqual(len(topics.topic_title(NS(name="я" * 300), "1")), 120)

    async def test_parallel_cards_create_one_topic(self):
        await self.make_user("501")
        threads = await asyncio.gather(*(topics.ensure_topic(self.bot, "501") for _ in range(5)))
        self.assertEqual(len(set(threads)), 1)
        self.assertEqual(self.bot.created, 1)

    async def test_new_topic_gets_history_of_old_client(self):
        await self.make_user("501", name="Анна", messages=[("user", "Здравствуйте, нужна карта побыту"), ("assistant", "Добрый день!")])
        thread = await topics.ensure_topic(self.bot, "501")
        texts = self.bot.group_texts(thread)
        self.assertEqual(len(texts), 1)
        self.assertIn("История до этой темы", texts[0])
        self.assertIn("нужна карта побыту", texts[0])

    async def test_client_without_history_gets_empty_topic(self):
        await self.make_user("501")
        thread = await topics.ensure_topic(self.bot, "501")
        self.assertEqual(self.bot.group_texts(thread), [])

    async def test_topic_is_renamed_when_name_becomes_known(self):
        await self.make_user("501")
        thread = await topics.ensure_topic(self.bot, "501")
        await self.make_user("501", name="Анна")
        await topics.ensure_topic(self.bot, "501")
        self.assertEqual(self.bot.renamed, [(thread, "Анна · 501")])
        await topics.ensure_topic(self.bot, "501")
        self.assertEqual(len(self.bot.renamed), 1)

    async def test_deleted_topic_is_recreated(self):
        await self.make_user("501")
        first = await topics.ensure_topic(self.bot, "501")
        self.bot.deleted_threads.add(first)
        await topics.send_in_topic(self.bot, "501", lambda t: self.bot.send_message(chat_id=GROUP, message_thread_id=t, text="привет"))
        self.assertEqual(self.bot.created, 2)
        self.assertEqual(self.bot.group_texts(), ["привет"])

    async def test_closed_topic_is_reopened_on_new_event(self):
        await self.make_user("501")
        thread = await topics.ensure_topic(self.bot, "501")
        old = now_utc() - timedelta(days=40)
        await r.set_state("topiclast:501", old.isoformat())
        self.assertEqual(await topics.archive_idle_topics(self.bot), 1)
        self.assertEqual(self.bot.closed, [thread])
        await topics.send_in_topic(self.bot, "501", lambda t: self.bot.send_message(chat_id=GROUP, message_thread_id=t, text="снова"))
        self.assertEqual(self.bot.reopened, [thread])
        self.assertEqual(self.bot.group_texts(), ["снова"])

    async def test_recent_topic_is_not_archived(self):
        await self.make_user("501")
        await topics.ensure_topic(self.bot, "501")
        self.assertEqual(await topics.archive_idle_topics(self.bot), 0)


class DeliveryTests(GroupCase):
    async def test_client_card_goes_to_topic_not_private_chat(self):
        await self.make_user("501", name="Анна")
        await ab.deliver_card(self.bot, "Нужен менеджер", "escalation", "501", None)
        private = [m for m in self.bot.sent if m["chat_id"] != GROUP]
        self.assertEqual(private, [])
        card = [m for m in self.bot.sent if m["chat_id"] == GROUP][-1]
        self.assertIn("Нужен менеджер", card["text"])
        self.assertIsNotNone(card["message_thread_id"])
        self.assertIsNotNone(card["reply_markup"])

    async def test_card_without_client_stays_private(self):
        await ab.deliver_card(self.bot, "Бюджет исчерпан", "budget", None, None)
        self.assertEqual([m["chat_id"] for m in self.bot.sent], [1])

    async def test_failed_group_falls_back_to_private_chat(self):
        await self.make_user("501", name="Анна")
        self.bot.fail_group = True
        await ab.deliver_card(self.bot, "Нужен менеджер", "escalation", "501", None)
        self.assertEqual([m["chat_id"] for m in self.bot.sent], [1])

    async def test_group_disabled_keeps_old_behavior(self):
        await self.make_user("501", name="Анна")
        with mock.patch.object(settings, "OWNER_GROUP_ID", 0):
            await ab.deliver_card(self.bot, "Нужен менеджер", "escalation", "501", None)
        self.assertEqual([m["chat_id"] for m in self.bot.sent], [1])
        self.assertEqual(self.bot.created, 0)

    async def test_pause_card_ref_in_topic_can_be_deleted_later(self):
        await self.make_user("501", name="Анна")
        await ab.deliver_card(self.bot, "Бот на паузе", "takeover", "501", None)
        stored = json.loads(await r.get_state("pausecards:501"))
        self.assertEqual(admins.split_ref(stored[0])[0], GROUP)

    async def test_auto_reply_is_mirrored_silently_into_topic(self):
        await self.make_user("501", name="Анна")
        await ab.log_turn_to_topic(self.bot, "501", "сколько стоит?", "1800 PLN")
        message = [m for m in self.bot.sent if m["chat_id"] == GROUP][-1]
        self.assertIn("сколько стоит?", message["text"])
        self.assertIn("1800 PLN", message["text"])
        self.assertTrue(message["disable_notification"])

    async def test_log_turn_is_noop_without_logger_and_swallows_errors(self):
        notifications.set_turn_logger(None)
        await notifications.log_turn("501", "a", "b")

        async def broken(uid, a, b):
            raise RuntimeError("сбой")

        notifications.set_turn_logger(broken)
        try:
            await notifications.log_turn("501", "a", "b")
        finally:
            notifications.set_turn_logger(None)


class ReplyContextTests(DBTestCase):
    def message(self, text="да, согласен", **extra):
        fields = dict(text=text, caption=None, chat=NS(id=77), reply_to_message=None, quote=None)
        fields.update(extra)
        return NS(**fields)

    def test_no_reply_no_context(self):
        self.assertEqual(business.reply_context(self.message()), "")
        self.assertEqual(business._with_context(self.message(), "да"), "да")

    def test_reply_to_agency_message(self):
        original = NS(text="Консультация в четверг в 10:00?", caption=None, from_user=NS(id=1))
        message = self.message(reply_to_message=original)
        context = business.reply_context(message)
        self.assertIn("агентства", context)
        self.assertIn("Консультация в четверг", context)
        self.assertEqual(business._with_context(message, "да"), context + "\nда")

    def test_reply_to_own_message_and_quote_fragment(self):
        original = NS(text="длинное сообщение клиента про документы", caption=None, from_user=NS(id=77))
        message = self.message(reply_to_message=original, quote=NS(text="про документы"))
        context = business.reply_context(message)
        self.assertIn("клиента", context)
        self.assertIn("про документы", context)
        self.assertNotIn("длинное", context)

    def test_long_quote_is_trimmed_and_whitespace_collapsed(self):
        original = NS(text="слово\n" * 400, caption=None, from_user=NS(id=1))
        context = business.reply_context(self.message(reply_to_message=original))
        self.assertLess(len(context), business.QUOTE_MAX_CHARS + 80)
        self.assertNotIn("\n", context)

    def test_reply_to_photo_without_text(self):
        original = NS(text=None, caption=None, from_user=NS(id=1), photo=[NS()])
        self.assertIn("фото без текста", business.reply_context(self.message(reply_to_message=original)))

    def test_edit_keeps_context(self):
        original = NS(text="Вам удобно в 10:00?", caption=None, from_user=NS(id=1))
        edited = self.message("да, удобно", reply_to_message=original)
        self.assertIn("Вам удобно в 10:00?", business._edited_text(edited))

    async def test_extract_text_adds_context_before_text(self):
        original = NS(text="Подтвердите время", caption=None, from_user=NS(id=1))
        message = self.message("подтверждаю", reply_to_message=original)
        text = await business._extract_text(NS(), message, "77")
        self.assertTrue(text.startswith("[Клиент отвечает на сообщение агентства"))
        self.assertTrue(text.endswith("подтверждаю"))

    def test_prompt_has_reference_rule(self):
        from app.core import prompts
        source = Path(prompts.__file__).read_text(encoding="utf-8")
        self.assertIn("ССЫЛКИ НА ПРОШЛОЕ", source)
        self.assertIn("не угадывай", source.lower())


class ImportTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.crm = Path(self.tmp.name) / "crm.csv"
        with open(self.crm, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=hi.CRM_COLUMNS, lineterminator="\r\n")
            writer.writeheader()
            writer.writerow({"phone": "+48555100200", "client_name": "Старый", "service_name": "x"})
        patcher = mock.patch.object(business_data, "CRM_CLIENTS_FILE", self.crm)
        patcher.start()
        self.addCleanup(patcher.stop)
        business_data._CRM_CACHE["mtime"] = None

    EXPORT = {"name": "Ольга", "type": "personal_chat", "id": 321, "messages": [
        {"id": 1, "type": "service", "date": "2026-10-01T10:00:00", "action": "phone_call"},
        {"id": 2, "type": "message", "date": "2026-10-01T10:01:00", "from": "Ольга", "from_id": "user321", "text": "Здравствуйте"},
        {"id": 3, "type": "message", "date": "2026-10-01T10:05:00", "from": "Агентство", "from_id": "user1",
         "text": [{"type": "bold", "text": "Добрый"}, " день"]},
        {"id": 4, "type": "message", "date": "2026-10-01T10:06:00", "from": "Ольга", "from_id": "user321", "text": "", "photo": "p.jpg"},
        {"id": 5, "type": "message", "date": "2026-10-01T10:07:00", "from": "Ольга", "from_id": "user321", "text": ""},
    ]}

    def test_parse_export(self):
        rows = hi.parse_telegram_export(self.EXPORT, 321)
        self.assertEqual([(x["role"], x["content"]) for x in rows], [
            ("user", "Здравствуйте"), ("assistant", "Добрый день"), ("user", "[Клиент прислал фото]")])
        self.assertEqual(rows[0]["created_at"].utcoffset(), timedelta(0))
        self.assertEqual(rows[0]["created_at"].hour, 8)     # 10:01 по Варшаве (CEST) это 08:01 UTC

    def test_parse_rejects_export_without_messages(self):
        with self.assertRaises(ValueError):
            hi.parse_telegram_export({"chats": {}}, 1)

    async def test_import_creates_verified_client_with_private_history(self):
        rows = hi.parse_telegram_export(self.EXPORT, 321)
        result = await hi.import_client("321", rows, name="Ольга", language="ru", phone="+48 555 100 200")
        self.assertEqual(result["messages"], 3)
        self.assertTrue(result["verified"])
        user = await r.get_user("321")
        self.assertEqual(user.verified_phone, "555100200")
        self.assertEqual(user.name, "Ольга")
        history, total = await r.get_recent_messages_dated("321", 10)
        self.assertEqual(total, 3)
        self.assertEqual(history[0]["content"], "Здравствуйте")
        self.assertEqual(await r.get_history_for_prompt("321", include_private=False), [])      # закрыты, пока нет подтверждения

    async def test_import_refuses_phone_not_in_crm(self):
        with self.assertRaises(ValueError):
            await hi.import_client("321", [], phone="+48 554 222 333")
        self.assertIsNone(await r.get_user("321"))

    async def test_second_import_does_not_double_history(self):
        rows = hi.parse_telegram_export(self.EXPORT, 321)
        await hi.import_client("321", rows)
        with self.assertRaises(ValueError):
            await hi.import_client("321", rows)
        self.assertEqual(await hi.count_messages("321"), 3)
        await hi.import_client("321", rows, append=True)
        self.assertEqual(await hi.count_messages("321"), 6)

    def test_crm_upsert_and_tagged_removal(self):
        from app.tools.demo_history import demo_crm_rows
        hi.upsert_crm_rows(demo_crm_rows())
        self.assertEqual(len(hi._read_crm()), 4)
        self.assertIsNotNone(business_data.find_client_in_business_crm("+48555000101"))
        self.assertIsNotNone(business_data.find_client_by_telegram_id("9000000002"))
        hi.upsert_crm_rows(demo_crm_rows())              # повторная запись не плодит строки
        self.assertEqual(len(hi._read_crm()), 4)
        self.assertEqual(hi.remove_tagged_crm_rows(), 3)
        self.assertEqual([x["phone"] for x in hi._read_crm()], ["+48555100200"])

    async def test_demo_clients_are_verified_old_clients_with_history(self):
        from app.tools.demo_history import DEMO_CLIENTS, demo_crm_rows, demo_rows
        hi.upsert_crm_rows(demo_crm_rows())
        for client in DEMO_CLIENTS:
            result = await hi.import_client(client["uid"], demo_rows(client), name=client["name"], language=client["language"],
                                            phone=client["phone"])
            self.assertTrue(result["verified"])
        user = await r.get_user("9000000001")
        self.assertTrue(user.verified_phone)
        self.assertTrue(business_data.is_old_client(business_data.find_client_by_telegram_id("9000000001")))
        for client in DEMO_CLIENTS:
            await hi.delete_client(client["uid"])
        self.assertIsNone(await r.get_user("9000000001"))


class FormAndDigestTests(DBTestCase):
    async def test_digest_has_whole_summary_and_html_parse_mode(self):
        uid = "7001"
        await r.get_or_create_user(uid, "telegram")
        for index in range(3):
            await r.add_message(uid, "user", f"вопрос {index}")
        long_summary = "\n".join(f"- пункт {n}: " + "слово " * 29 + "слово." for n in range(40))   # заметно длиннее прежних 1500 знаков
        async with async_session() as session:
            await session.execute(update(User).where(User.external_id == uid).values(conversation_summary=long_summary))
            await session.commit()
        chunks = await topics.history_digest(uid)
        text = "\n".join(chunks)
        self.assertIn("пункт 39", text)                       # сводка не обрезана посреди фразы
        self.assertTrue(all(len(chunk) <= topics.DIGEST_CHUNK + 50 for chunk in chunks))
        bot = FakeBot()
        settings_group = settings.OWNER_GROUP_ID
        settings.OWNER_GROUP_ID = GROUP
        try:
            await topics.post_digest(bot, uid, 5)
        finally:
            settings.OWNER_GROUP_ID = settings_group
        self.assertTrue(bot.sent and all(item.get("parse_mode") == "HTML" for item in bot.sent))


class ControlPanelTests(GroupCase):
    async def test_panel_is_created_once_pinned_and_recreated_by_force(self):
        bot = FakeBot()
        pinned, deleted = [], []

        async def pin_chat_message(**kwargs):
            pinned.append(kwargs["message_id"])

        async def unpin_chat_message(**kwargs):
            return True

        async def delete_message(**kwargs):
            deleted.append(kwargs["message_id"])

        bot.pin_chat_message, bot.unpin_chat_message, bot.delete_message = pin_chat_message, unpin_chat_message, delete_message
        await ab.ensure_control_panel(bot)
        await ab.ensure_control_panel(bot)                  # повторный запуск бота панель не дублирует
        panels = [m for m in bot.sent if "Панель управления" in m["text"]]
        self.assertEqual(len(panels), 1)
        self.assertEqual(len(pinned), 1)
        self.assertIsNone(panels[0].get("message_thread_id"))      # общая тема группы
        names = [b.callback_data for row in panels[0]["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(sorted(n.split(":")[1] for n in names), sorted(["clients", "paused", "status", "mode", "bookings", "report", "help", "clean"]))
        await ab.ensure_control_panel(bot, force=True)
        self.assertEqual(len([m for m in bot.sent if "Панель управления" in m["text"]]), 2)
        self.assertEqual(len(deleted), 1)

    async def test_view_buttons_show_screens(self):
        target = type("T", (), {"out": [], "answer": None})()

        async def answer(text, reply_markup=None, **kwargs):
            target.out.append(text)

        target.answer = answer
        for name in ("status", "mode", "help", "clients"):
            await ab.show_view(target, name)
        self.assertEqual(len(target.out), 4)
        self.assertTrue(any("Клиентов в базе" in t for t in target.out))
