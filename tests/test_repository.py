from datetime import timedelta

from app.core.timeutils import business_day_start_utc, now_utc
from app.db import repository as r
from tests.support import DBTestCase


class RepositoryTests(DBTestCase):
    async def test_dossier_details_are_appended_not_overwritten(self):
        await r.get_or_create_user("r1", "telegram")
        await r.commit_turn("r1", "q", "a", [], {"name": "Анна", "language": "pl",
                                                  "new_dossier_facts": {"important_details": "номер работодателя"}})
        await r.update_user_memory("r1", new_dossier_facts={"important_details": "виза до мая", "city": "Познань"})
        await r.update_user_memory("r1", new_dossier_facts={"important_details": "виза до мая"})  # дубль игнорируется
        user = await r.get_user("r1")
        self.assertEqual(user.dossier["important_details"], "номер работодателя; виза до мая")
        self.assertEqual(user.dossier["city"], "Познань")

    async def test_conversation_state_counts_history_not_inbox(self):
        await r.get_or_create_user("r2", "telegram")
        await r.add_inbox_message("r2", 2, 1, "привет", now_utc())  # входящее ещё не делает диалог "продолжением"
        self.assertEqual((await r.get_conversation_state("r2"))[0], 0)
        await r.commit_turn("r2", "q", "a", [], {})
        count, last = await r.get_conversation_state("r2")
        self.assertEqual(count, 2)
        self.assertIsNotNone(last.tzinfo)

    async def test_inbox_dedupe_and_failure_counter(self):
        now = now_utc()
        first = await r.add_inbox_message("r3", 3, 100, "hello", now)
        self.assertIsNotNone(first)
        self.assertIsNone(await r.add_inbox_message("r3", 3, 100, "дубль", now))
        self.assertTrue(await r.inbox_message_exists("r3", 100))
        for _ in range(2):
            await r.mark_inbox_failed([first])
        self.assertEqual(len(await r.get_pending_inbox("r3")), 1)  # после 2 сбоев ещё в очереди
        await r.mark_inbox_failed([first])
        self.assertEqual(await r.get_pending_inbox("r3"), [])      # 3-я попытка -> failed

    async def test_hourly_limit_and_single_notification(self):
        now = now_utc()
        for k in range(25):
            await r.add_inbox_message("r4", 4, k, "m", now)
        verdict = await r.check_rate_limit("r4")
        self.assertFalse(verdict.allowed)
        self.assertTrue(verdict.first_violation)
        self.assertEqual(verdict.window, "hour")
        await r.add_inbox_message("r4", 4, 99, "", now, status="rate_limited")
        self.assertFalse((await r.check_rate_limit("r4")).first_violation)  # владельцу пишем один раз
        self.assertTrue((await r.check_rate_limit("r4-other")).allowed)

    async def test_daily_limit_and_bonus(self):
        await r.get_or_create_user("r5", "telegram")
        day_start = business_day_start_utc()
        for k in range(60):
            await r.add_inbox_message("r5", 5, k, "m", day_start + timedelta(minutes=k))
        later = day_start + timedelta(hours=5)  # час уже "остыл", остаётся суточный лимит
        if business_day_start_utc(later) != day_start:
            self.skipTest("граница суток по Варшаве")
        verdict = await r.check_rate_limit("r5", later)
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.window, "day")

    async def test_pause_and_verified_phone(self):
        await r.get_or_create_user("r6", "telegram")
        await r.pause_bot("r6")
        await r.set_verified_phone("r6", "555100200")
        user = await r.get_user("r6")
        self.assertTrue(user.is_bot_paused)
        self.assertEqual(user.verified_phone, "555100200")
