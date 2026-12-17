import asyncio
import itertools
import time
import unittest
from types import SimpleNamespace

from app.core.schemas import AgentResponse, DossierUpdate
from app.core.timeutils import now_utc
from app.db.base import Base, engine, init_db

REAL_SLEEP = asyncio.sleep  # настоящий sleep: в тестах роутера "человеческие" паузы ускорены, а ожидание тестов — нет


class DBTestCase(unittest.IsolatedAsyncioTestCase):
    """Каждый тест получает свой event loop, поэтому пул соединений SQLite сбрасывается после теста."""

    async def asyncSetUp(self):
        # Тесты не должны зависеть от значений в рабочем .env (например, временно сокращённых для живой проверки)
        from unittest import mock
        from app.config import settings
        for name, value in (("OWNER_TAKEOVER_SILENCE_MINUTES", 60.0), ("HUMAN_TIMING_FACTOR", 1.0)):
            patcher = mock.patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Чистая БД для каждого теста: тесты не влияют друг на друга (например, восстановление после рестарта видит все pending)
        import app.db.models  # noqa: F401
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await init_db()

    async def asyncTearDown(self):
        await engine.dispose()


def agent(reply="Ответ", lang="ru", **kw) -> AgentResponse:
    fields = dict(
        internal_reasoning="r", detected_language=lang, starts_with_greeting=False, reply_to_user=reply,
        dossier_updates=DossierUpdate(), is_ready_for_manager=False, needs_human_escalation=False,
    )
    fields.update(kw)  # тесты могут переопределить любое поле, например needs_human_escalation=True
    return AgentResponse(**fields)


class FakeClient:
    """Подставной Telethon-клиент: запоминает, что бот отправил и отметил прочитанным."""

    def __init__(self, send_delay: float = 0.0):
        self.sent: list[str] = []
        self.acks = 0
        self.send_delay = send_delay

    async def send_read_acknowledge(self, chat):
        self.acks += 1

    async def send_message(self, entity, message):
        await REAL_SLEEP(self.send_delay)
        self.sent.append(message)
        return SimpleNamespace(id=next(_message_ids))  # как настоящий Telethon, возвращает отправленное сообщение

    async def get_entity(self, uid):
        return SimpleNamespace(phone=None)


_message_ids = itertools.count(1000)


def make_event(uid: int, text: str, date=None):
    message = SimpleNamespace(
        id=next(_message_ids), date=date or now_utc(), voice=None, sticker=None, gif=None, photo=None,
        video=None, video_note=None, audio=None, document=None, media=None, text=text
    )
    sender = SimpleNamespace(id=uid, bot=False, phone=None)

    async def get_sender():
        return sender

    return SimpleNamespace(message=message, get_sender=get_sender, chat_id=uid)


async def wait_until(condition, timeout: float = 10.0):
    start = time.monotonic()
    while not condition():
        if time.monotonic() - start > timeout:
            raise AssertionError("условие не выполнилось за отведённое время")
        await REAL_SLEEP(0.02)
