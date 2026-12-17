"""Уборка общей темы группы, время и разделение реплик в карточках, обращение только по имени."""
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import patch

from app.channels.telegram import general_cleanup as gc
from app.core import pipeline
from app.core.prompts import build_greeting_directive
from app.db import repository as repo
from tests.support import DBTestCase

GROUP = -100777


class FakeBot:
    def __init__(self):
        self.deleted: list[int] = []

    async def delete_messages(self, chat_id, message_ids):
        assert chat_id == GROUP
        self.deleted.extend(message_ids)


class CleanupTests(DBTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch.object(gc.settings, "OWNER_GROUP_ID", GROUP)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_clear_keeps_panel_and_deletes_the_rest(self):
        for message_id in (10, 11, 12):
            await gc.record(message_id)
        await gc.record(11)                                   # повтор не дублирует запись
        bot = FakeBot()

        async def keep():
            return {10}

        self.assertEqual(await gc.clear(bot, keep), 2)
        self.assertEqual(sorted(bot.deleted), [11, 12])
        self.assertEqual(await gc.clear(bot, keep), 0)         # второй раз убирать нечего: список очищен, панель осталась
        self.assertEqual([item[0] for item in await gc._load()], [10])

    async def test_auto_cleanup_skips_fresh_messages(self):
        await gc.record(20)
        items = await gc._load()
        items.append([21, int(time.time()) - 3 * 3600])
        await gc._save(items)
        bot = FakeBot()
        await gc.clear(bot, None, min_age_seconds=gc.AUTO_MIN_AGE_SECONDS)
        self.assertEqual(bot.deleted, [21])                    # свежее сообщение осталось

    def test_only_general_thread_is_tracked(self):
        self.assertTrue(gc.in_general(GROUP, None))
        self.assertTrue(gc.in_general(GROUP, 1))
        self.assertFalse(gc.in_general(GROUP, 18))              # тема клиента
        self.assertFalse(gc.in_general(555, None))              # другой чат

    async def test_sent_and_incoming_messages_are_recorded(self):
        async def make_request(bot, method):
            return NS(message_id=31)

        await gc.RecordSent()(make_request, None, NS(chat_id=GROUP, message_thread_id=None))
        await gc.RecordSent()(make_request, None, NS(chat_id=GROUP, message_thread_id=18))     # в теме клиента не запоминаем

        async def handler(event, data):
            return "ok"

        event = NS(chat=NS(id=GROUP), message_thread_id=None, is_topic_message=False, message_id=32)
        await gc.RecordIncoming()(handler, event, {})
        self.assertEqual(sorted(item[0] for item in await gc._load()), [31, 32])


class DisplayTests(DBTestCase):
    def test_incoming_messages_are_split_with_time(self):
        pending = [NS(text="Можем на 11:00?", received_at=datetime(2026, 11, 14, 16, 52, tzinfo=timezone.utc)),
                   NS(text="Спасибо", received_at=datetime(2026, 11, 14, 16, 53, tzinfo=timezone.utc))]
        view = pipeline.incoming_view(pending)
        self.assertIn("🕒 14.11 17:52\nМожем на 11:00?", view)    # время по Варшаве (UTC+1)
        self.assertIn("\n\n🕒 14.11 17:53\nСпасибо", view)

    async def test_client_panel_shows_replies_as_separate_blocks_with_time(self):
        from app.channels.telegram.admin_views import render_client_panel
        await repo.get_or_create_user("p1", "telegram")
        await repo.add_message("p1", "user", "Здравствуйте")
        await repo.add_message("p1", "assistant", "Добрый день")
        text, _ = await render_client_panel("p1")
        self.assertIn("<b>👤 Клиент · ", text)
        self.assertIn("</b>\nЗдравствуйте\n\n<b>🤖 Бот/Вы · ", text)

    def test_greeting_directive_uses_first_name_only(self):
        directive = build_greeting_directive(True, "Бондаренко Глеб")
        self.assertIn("только ИМЯ", directive)
        self.assertIn("без фамилии", directive)
