from datetime import timedelta

from app.core.timeutils import as_utc, now_utc
from app.db import repository as r
from tests.support import DBTestCase


class PauseTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await r.get_or_create_user("p1", "telegram")

    async def test_temporary_pause_lasts_default_hours(self):
        until = await r.pause_bot("p1", 24)
        self.assertTrue(r.is_pause_active(await r.get_user("p1")))
        self.assertAlmostEqual((until - now_utc()).total_seconds(), 24 * 3600, delta=5)

    async def test_extend_counts_from_end_of_current_pause(self):
        first_end = await r.pause_bot("p1", 24)
        new_end = await r.extend_pause("p1", 24)
        self.assertAlmostEqual((new_end - first_end).total_seconds(), 24 * 3600, delta=1)
        stored = await r.get_user("p1")
        self.assertAlmostEqual((as_utc(stored.pause_until) - first_end).total_seconds(), 24 * 3600, delta=1)

    async def test_extend_after_expiry_starts_from_now(self):
        await r.pause_bot("p1", -1)  # пауза уже кончилась, но ещё не снята фоновой проверкой
        new_end = await r.extend_pause("p1", 24)
        self.assertAlmostEqual((new_end - now_utc()).total_seconds(), 24 * 3600, delta=5)
        self.assertTrue(r.is_pause_active(await r.get_user("p1")))

    async def test_permanent_pause_cannot_be_extended_and_never_expires(self):
        await r.pause_bot("p1", None)
        self.assertIsNone(await r.extend_pause("p1", 24))
        self.assertEqual(await r.expire_pauses(now_utc() + timedelta(days=3650)), [])
        self.assertTrue(r.is_pause_active(await r.get_user("p1")))

    async def test_expired_pause_is_inactive_immediately_and_swept_later(self):
        await r.pause_bot("p1", -1)
        self.assertFalse(r.is_pause_active(await r.get_user("p1")))   # чтение считает паузу снятой сразу
        self.assertTrue((await r.get_user("p1")).is_bot_paused)  # а в БД её снимет фоновая проверка
        self.assertEqual(await r.expire_pauses(), ["p1"])
        user = await r.get_user("p1")
        self.assertFalse(user.is_bot_paused)
        self.assertIsNone(user.pause_until)
        self.assertEqual(await r.expire_pauses(), [])    # повторно уже нечего снимать

    async def test_resume_and_listing(self):
        await r.get_or_create_user("p2", "telegram")
        await r.pause_bot("p1", 24)
        await r.pause_bot("p2", None)
        self.assertEqual([u.external_id for u in await r.list_paused()], ["p1", "p2"])
        stats = await r.get_status_counts()
        self.assertEqual((stats["paused"], stats["paused_forever"]), (2, 1))
        await r.resume_bot("p1")
        self.assertEqual([u.external_id for u in await r.list_paused()], ["p2"])

    async def test_requeue_stale_returns_only_messages_with_text(self):
        now = now_utc() - timedelta(days=3)
        await r.add_inbox_message("p1", 1, 1, "вопрос", now, status="stale")
        await r.add_inbox_message("p1", 1, 2, "", now, status="stale")   # голосовое: текста нет
        ids = await r.requeue_stale("p1")
        self.assertEqual(len(ids), 1)
        pending = await r.get_pending_inbox("p1")
        self.assertEqual([m.text for m in pending], ["вопрос"])
        self.assertLess((now_utc() - as_utc(pending[0].received_at)).total_seconds(), 10)  # снова "свежее"
