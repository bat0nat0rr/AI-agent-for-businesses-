from unittest import mock

from app.channels.telegram import admin_bot as ab
from app.channels.telegram import client_router as cr
from app.config import settings
from app.core import pipeline
from app.core.timeutils import now_utc
from app.db import repository as r
from tests.support import REAL_SLEEP, FakeClient, make_event
from tests.test_router import RouterTestBase


class RateLimitHoldTests(RouterTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.gen_delay = 0.01
        patcher = mock.patch.object(settings, "RATE_LIMIT_PER_HOUR", 2)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = FakeClient()
        old = ab.hooks.kick_processing
        ab.hooks.kick_processing = lambda uid: cr.kick_pending(self.client, uid)
        self.addCleanup(setattr, ab.hooks, "kick_processing", old)

    async def write(self, uid, *texts):
        for text in texts:
            await cr._handle_event(self.client, make_event(uid, text))

    async def test_last_allowed_message_is_answered_and_owner_is_told_after_it(self):
        await self.write(20, "1", "2")
        await self.settle(20)
        self.assertEqual(self.client.sent, ["re:Клиент прислал несколько сообщений подряд, ответь на каждое:\n1) 1\n2) 2"])
        self.assertEqual([k for k, _ in self.notes].count("rate_limit_reached"), 1)
        self.assertEqual([k for k, _ in self.notes].count("rate_limit"), 0)       # второй карточки ещё нет: клиент не писал сверх лимита

    async def test_messages_over_the_limit_wait_with_their_text(self):
        await self.write(21, "1", "2")
        await self.settle(21)
        await self.write(21, "3", "4")
        await self.settle(21)
        self.assertEqual(self.client.sent, ["re:Клиент прислал несколько сообщений подряд, ответь на каждое:\n1) 1\n2) 2"])                          # бот молчит
        held = [(m.status, m.text) for m in await self.inbox(21) if m.status == "rate_limited"]
        self.assertEqual(held, [("rate_limited", "3"), ("rate_limited", "4")])
        self.assertEqual([k for k, _ in self.notes].count("rate_limit"), 1)       # одна карточка «клиент пишет дальше»

    async def inbox(self, uid):
        from sqlalchemy import select
        from app.db.base import async_session
        from app.db.models import InboxMessage
        async with async_session() as session:
            return list((await session.execute(select(InboxMessage).where(InboxMessage.user_external_id == str(uid)))).scalars().all())

    async def test_owner_plus_button_answers_what_was_sent_while_waiting(self):
        await r.get_or_create_user("22", "telegram")       # в проде строка клиента появляется при первом ответе; здесь ответы подставные
        await self.write(22, "1", "2")
        await self.settle(22)
        await self.write(22, "3", "4")
        await self.settle(22)
        status, _ = await ab.apply_action("bonus", "22")
        await self.settle(22)
        self.assertIn("2", status)
        self.assertEqual(self.client.sent, ["re:Клиент прислал несколько сообщений подряд, ответь на каждое:\n1) 1\n2) 2", "re:Клиент прислал несколько сообщений подряд, ответь на каждое:\n1) 3\n2) 4"])               # ответ и на ожидавшие, и дальше
        await self.write(22, "5")
        await self.settle(22)
        self.assertEqual(self.client.sent[-1], "re:5")                           # лимит действительно поднят

    async def test_when_the_window_frees_up_the_bot_answers_by_itself(self):
        await self.write(23, "1", "2")
        await self.settle(23)
        await self.write(23, "3")
        await self.settle(23)
        self.assertEqual(self.client.sent, ["re:Клиент прислал несколько сообщений подряд, ответь на каждое:\n1) 1\n2) 2"])
        async def kick(uid):
            return await cr.kick_pending(self.client, uid)
        await pipeline.release_ready_rate_limited(kick)                          # лимит ещё занят: ничего не происходит
        self.assertEqual(self.client.sent, ["re:Клиент прислал несколько сообщений подряд, ответь на каждое:\n1) 1\n2) 2"])
        with mock.patch.object(settings, "RATE_LIMIT_PER_HOUR", 50):             # окно освободилось
            await pipeline.release_ready_rate_limited(kick)
            await self.settle(23)
        self.assertEqual(self.client.sent, ["re:Клиент прислал несколько сообщений подряд, ответь на каждое:\n1) 1\n2) 2", "re:3"])

    async def test_held_rows_do_not_extend_the_block_and_empty_ones_are_dropped(self):
        await r.get_or_create_user("30", "telegram")
        for i in range(2):
            await r.add_inbox_message("30", 1, f"p{i}", "ок", now_utc())
        await r.add_inbox_message("30", 1, "h1", "ждёт", now_utc(), status="rate_limited")
        await r.add_inbox_message("30", 1, "h2", "", now_utc(), status="rate_limited")          # например, голосовое: текста нет
        self.assertFalse((await r.check_rate_limit("30")).allowed)
        self.assertEqual(await r.get_users_with_held_messages(), ["30"])
        with mock.patch.object(settings, "RATE_LIMIT_PER_HOUR", 3):
            self.assertTrue((await r.check_rate_limit("30")).allowed)              # held-сообщения в счёт не идут
        released = await r.release_rate_limited("30")
        self.assertEqual(len(released), 1)
        self.assertEqual(sorted(m.status for m in await self.inbox(30) if m.external_message_id.startswith("h")), ["pending", "stale"])

    async def test_the_last_allowed_message_is_flagged(self):
        await r.get_or_create_user("31", "telegram")
        await r.add_inbox_message("31", 1, "a", "1", now_utc())
        verdict = await r.check_rate_limit("31")
        self.assertTrue(verdict.allowed)
        self.assertEqual(verdict.reached, "hour")                                  # лимит 2: второе сообщение последнее
        await r.add_inbox_message("31", 1, "b", "2", now_utc())
        self.assertFalse((await r.check_rate_limit("31")).allowed)
