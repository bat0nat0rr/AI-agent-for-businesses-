"""Идущий диалог: быстрое чтение и печать по длине ответа, нумерация пачки сообщений, «Оставить боту» с перечитыванием недавнего."""
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest import mock

from app.config import settings
from app.core import pipeline
from app.core.timeutils import now_utc
from app.db import repository as r
from tests.support import DBTestCase


class FakeAdapter:
    channel = "telegram"

    def __init__(self):
        self.typed = []

    async def typing(self, chat_ref, seconds):
        self.typed.append(seconds)


class QuickTypingTests(DBTestCase):
    async def total(self, text, quick, factor=1.0):
        adapter = FakeAdapter()
        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        with mock.patch.object(settings, "HUMAN_TIMING_FACTOR", factor), mock.patch.object(pipeline.asyncio, "sleep", fake_sleep):
            await pipeline.simulate_human_typing(adapter, "c", text, quick=quick)
        return sum(adapter.typed) + sum(slept)

    async def test_short_reply_is_sent_fast_and_long_reply_slower(self):
        short = await self.total("Да, будет.", True)
        long_ = await self.total("x" * 150, True)
        self.assertLessEqual(short, 6.0)                       # короткий ответ: без обязательных 6 секунд
        self.assertGreater(long_, short + 10)                  # длинный печатается заметно дольше
        self.assertLessEqual(long_, 25.0 + 8.0)                # потолок прежний (25 секунд плюс последний подход)

    async def test_first_message_keeps_the_old_minimum(self):
        self.assertGreaterEqual(await self.total("Да.", False), 6.0)

    async def test_test_factor_scales_the_ceiling(self):
        self.assertLessEqual(await self.total("x" * 500, True, factor=0.2), 5.0 + 1.5)


class ActiveDialogTests(DBTestCase):
    async def test_dialog_is_active_only_after_a_recent_message(self):
        await r.get_or_create_user("a1", "telegram")
        self.assertFalse(await pipeline._dialog_active("a1"))
        await r.add_message("a1", "user", "Здравствуйте")
        self.assertTrue(await pipeline._dialog_active("a1"))
        with mock.patch.object(settings, "ACTIVE_DIALOG_MINUTES", 0.0):
            self.assertFalse(await pipeline._dialog_active("a1"))


class NumberedTextTests(DBTestCase):
    def test_single_message_goes_as_is_and_several_are_numbered(self):
        self.assertEqual(pipeline.numbered_for_model([NS(text="Район?")]), "Район?")
        text = pipeline.numbered_for_model([NS(text="Де ви знаходитесь?"), NS(text="Чи є час у вівторок?")])
        self.assertIn("ответь на каждое", text)
        self.assertIn("1) Де ви знаходитесь?\n2) Чи є час у вівторок?", text)


class KeepRecheckTests(DBTestCase):
    async def test_recent_client_messages_go_back_to_the_bot_with_a_directive(self):
        adapter = NS(channel="telegram")
        await r.get_or_create_user("k1", "telegram")
        await r.add_inbox_message("k1", "chat-1", "m1", "Привет", now_utc(), status="processed")
        await r.add_message("k1", "user", "Район?")
        await r.add_message("k1", "assistant", "Уточню у специалиста")
        with mock.patch.object(pipeline, "kick_pending", mock.AsyncMock(return_value=True)) as kick:
            self.assertTrue(await pipeline.recheck_after_keep(adapter, "k1"))
            kick.assert_awaited_once()
        pending = [m.text for m in await r.get_pending_inbox("k1")]
        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0].startswith("[Менеджер вернул диалог боту"))
        self.assertIn("- Район?", pending[0])
        self.assertIn("уточнишь его у менеджера", pending[0])

    async def test_nothing_recent_means_nothing_to_recheck(self):
        adapter = NS(channel="telegram")
        await r.get_or_create_user("k2", "telegram")
        await r.add_inbox_message("k2", "chat-2", "m1", "Привет", now_utc() - timedelta(minutes=30), status="processed")
        with mock.patch.object(pipeline, "kick_pending", mock.AsyncMock(return_value=True)) as kick:
            self.assertFalse(await pipeline.recheck_after_keep(adapter, "k2"))
            kick.assert_not_awaited()
        self.assertEqual(await r.get_pending_inbox("k2"), [])
