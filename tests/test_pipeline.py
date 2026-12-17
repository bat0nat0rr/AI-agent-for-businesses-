import asyncio
from datetime import timedelta
from unittest import mock

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings
from app.core import llm_engine, pipeline
from app.core.timeutils import now_utc
from app.db import repository as r
from app.db.base import migrate_inbox_schema
from tests.support import REAL_SLEEP, DBTestCase, agent, wait_until

SPEEDUP = 25


class FakeAdapter:
    """Подставной канал не из Telegram: идентификаторы строковые, телефон приходит от самого канала."""
    channel = "whatsapp"

    def __init__(self, send_delay: float = 0.0):
        self.sent: list[tuple[str, str]] = []
        self.reads = 0
        self.phones: dict[str, str] = {}
        self.send_delay = send_delay

    async def send_text(self, chat_ref: str, text: str):
        await REAL_SLEEP(self.send_delay)
        self.sent.append((chat_ref, text))
        return f"out-{len(self.sent)}"

    async def typing(self, chat_ref: str, seconds: float) -> None:
        return None

    async def mark_read(self, chat_ref: str) -> None:
        self.reads += 1

    async def get_sender_phone(self, uid: str):
        return self.phones.get(uid)


def const(value):
    async def extract():
        return value
    return extract


class PipelineTestBase(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        pipeline.states.clear()
        self.notes: list[tuple[str, str | None]] = []
        self.generated: list[tuple[str, str, str]] = []

        async def fast_sleep(seconds, *args, **kwargs):
            await REAL_SLEEP(seconds / SPEEDUP)

        async def fake_notify(text, *, kind="info", user_external_id=None, extra=None):
            self.notes.append((kind, user_external_id))
            return True

        async def fake_generate(external_id, channel, user_text, sender_phone=None, **kw):
            self.generated.append((external_id, channel, user_text))
            await REAL_SLEEP(0.05)
            return llm_engine.AgentTurn(response=agent(f"re:{user_text}"), memory={})

        async def fake_typing(adapter, chat_ref, reply_text, quick=False):
            await REAL_SLEEP(0.01)

        for target, name, value in [
            (asyncio, "sleep", fast_sleep),
            (pipeline, "notify_owner", fake_notify),
            (pipeline, "generate_agent_response", fake_generate),
            (pipeline, "simulate_human_typing", fake_typing),
        ]:
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in [("DEBOUNCE_SECONDS", 15.0), ("HUMAN_DELAY_MIN_SEC", 25), ("HUMAN_DELAY_MAX_SEC", 50)]:
            patcher = mock.patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def settle(self, uid: str):
        def idle():
            state = pipeline.states[uid]
            return (not state.task or state.task.done()) and not state.followup
        await wait_until(idle, timeout=15)


class PipelineTests(PipelineTestBase):
    async def test_reply_goes_through_adapter_with_string_ids(self):
        adapter = FakeAdapter()
        uid, chat = "wa:48555100200", "48555100200@s.whatsapp.net"
        await pipeline.accept_incoming(adapter, uid=uid, chat_ref=chat, message_id="wamid.HBgL1",
                                       received_at=now_utc(), extract_text=const("Привет"))
        await self.settle(uid)
        self.assertEqual(adapter.sent, [(chat, "re:Привет")])
        self.assertEqual(adapter.reads, 1)
        self.assertEqual(self.generated, [(uid, "whatsapp", "Привет")])
        row = await r.get_inbox_message(uid, "wamid.HBgL1")
        self.assertEqual((row.status, row.channel, row.chat_ref), ("processed", "whatsapp", chat))
        self.assertEqual((await r.get_conversation_state(uid))[0], 2)

    async def test_duplicate_string_message_id_is_ignored(self):
        adapter = FakeAdapter()
        uid, chat = "wa:48555100201", "48555100201@s.whatsapp.net"
        for _ in range(2):
            await pipeline.accept_incoming(adapter, uid=uid, chat_ref=chat, message_id="wamid.DUP",
                                           received_at=now_utc(), extract_text=const("дубль"))
        await self.settle(uid)
        self.assertEqual(adapter.sent, [(chat, "re:дубль")])

    async def test_stale_message_is_not_answered_and_text_is_kept(self):
        adapter = FakeAdapter()
        uid = "wa:48555100202"
        await pipeline.accept_incoming(adapter, uid=uid, chat_ref="c", message_id="m-old",
                                       received_at=now_utc() - timedelta(days=3), preview="давно",
                                       extract_text=const("давно"))
        await REAL_SLEEP(0.2)
        self.assertEqual(adapter.sent, [])
        self.assertIn(("stale", uid), self.notes)
        self.assertEqual((await r.get_inbox_message(uid, "m-old")).text, "давно")

    async def test_kick_pending_answers_to_stored_chat_ref(self):
        adapter = FakeAdapter()
        uid = "ig:178414000000001"
        await r.add_inbox_message(uid, "thread-77", "mid.X1", "ждал ответа", now_utc(), channel="instagram")
        self.assertTrue(await pipeline.kick_pending(adapter, uid))
        await self.settle(uid)
        self.assertEqual(adapter.sent, [("thread-77", "re:ждал ответа")])

    async def test_known_phone_is_passed_to_generation(self):
        adapter = FakeAdapter()
        uid = "wa:48555100203"
        calls = []

        async def spy_generate(external_id, channel, user_text, sender_phone=None, **kw):
            calls.append(sender_phone)
            return llm_engine.AgentTurn(response=agent("ok"), memory={})

        with mock.patch.object(pipeline, "generate_agent_response", spy_generate):
            await pipeline.accept_incoming(adapter, uid=uid, chat_ref="c3", message_id="m3", received_at=now_utc(),
                                           extract_text=const("привет"), sender_phone="48555100203")
            await self.settle(uid)
        self.assertEqual(calls, ["48555100203"])


class InboxMigrationTests(DBTestCase):
    async def test_old_inbox_schema_is_rebuilt_with_data(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        try:
            async with engine.begin() as conn:
                await conn.execute(text(
                    "CREATE TABLE inbox (id INTEGER PRIMARY KEY AUTOINCREMENT, user_external_id VARCHAR(128) NOT NULL, "
                    "chat_id BIGINT NOT NULL, telegram_message_id BIGINT NOT NULL, text TEXT NOT NULL, status VARCHAR(20) NOT NULL, "
                    "attempts INTEGER NOT NULL, received_at DATETIME NOT NULL, created_at DATETIME NOT NULL, "
                    "CONSTRAINT uq_inbox_user_message UNIQUE (user_external_id, telegram_message_id))"))
                await conn.execute(text("CREATE INDEX ix_inbox_user_external_id ON inbox (user_external_id)"))
                await conn.execute(text("CREATE INDEX ix_inbox_status ON inbox (status)"))
                await conn.execute(text("CREATE INDEX ix_inbox_received_at ON inbox (received_at)"))
                await conn.execute(text(
                    "INSERT INTO inbox (user_external_id, chat_id, telegram_message_id, text, status, attempts, received_at, created_at) "
                    "VALUES ('42', 42, 9001, 'старое', 'pending', 1, '2026-11-01 10:00:00', '2026-11-01 10:00:00')"))
                await conn.run_sync(migrate_inbox_schema)
                rows = (await conn.execute(text(
                    "SELECT user_external_id, channel, chat_ref, external_message_id, text, status, attempts FROM inbox"))).all()
                self.assertEqual(rows, [("42", "telegram", "42", "9001", "старое", "pending", 1)])
                # Повторный запуск на уже новой схеме ничего не ломает
                await conn.run_sync(migrate_inbox_schema)
                self.assertEqual((await conn.execute(text("SELECT COUNT(*) FROM inbox"))).scalar(), 1)
                with self.assertRaises(Exception):  # уникальность (клиент, id сообщения) сохранилась
                    await conn.execute(text(
                        "INSERT INTO inbox (user_external_id, channel, chat_ref, external_message_id, text, status, attempts, "
                        "received_at, created_at) VALUES ('42', 'telegram', '42', '9001', 'дубль', 'pending', 0, "
                        "'2026-11-01 10:00:00', '2026-11-01 10:00:00')"))
        finally:
            await engine.dispose()
