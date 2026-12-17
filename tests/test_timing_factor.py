from unittest import mock

from app.config import settings
from app.core import pipeline
from tests.support import DBTestCase


class FakeAdapter:
    channel = "telegram"

    def __init__(self):
        self.typed = []

    async def typing(self, chat_ref, seconds):
        self.typed.append(seconds)


class TimingFactorTests(DBTestCase):
    async def total(self, factor):
        adapter = FakeAdapter()
        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        with mock.patch.object(settings, "HUMAN_TIMING_FACTOR", factor), mock.patch.object(pipeline.asyncio, "sleep", fake_sleep):
            await pipeline.simulate_human_typing(adapter, "c", "x" * 150)
        return sum(adapter.typed) + sum(slept)

    async def test_default_factor_keeps_human_pace(self):
        self.assertEqual(type(settings).model_fields["HUMAN_TIMING_FACTOR"].default, 1.0)     # по умолчанию паузы как у человека
        self.assertGreaterEqual(await self.total(1.0), 18.0)      # 150 символов: около 20 секунд набора

    async def test_small_factor_shortens_typing_proportionally(self):
        self.assertLessEqual(await self.total(0.1), 4.5)
