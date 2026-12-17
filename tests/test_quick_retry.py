from unittest import mock

from app.channels.telegram import client_router as cr
from app.core import pipeline
from app.db import repository as r
from tests.support import REAL_SLEEP, FakeClient, make_event
from tests.test_router import RouterTestBase


class QuickRetryTests(RouterTestBase):
    async def test_one_off_failure_is_retried_soon_without_alarming_the_owner(self):
        client = FakeClient()
        self.fail_generation = True
        with mock.patch.object(pipeline, "QUICK_RETRY_SEC", 0.05):
            with self.assertLogs("app.core.pipeline", level="ERROR"):
                await cr._handle_event(client, make_event(50, "разовый сбой"))
                await self.settle(50)
            self.fail_generation = False                                       # к моменту повтора модель снова отвечает
            await self.settle(50)
            for _ in range(200):
                if client.sent:
                    break
                await REAL_SLEEP(0.05)
            await self.settle(50)
        self.assertEqual(client.sent, ["re:разовый сбой"])
        self.assertNotIn("error", [kind for kind, _ in self.notes])             # владельцу «Сбой» не пришёл

    async def test_the_owner_hears_about_it_only_after_all_attempts_fail(self):
        client = FakeClient()
        self.fail_generation = True
        kick = lambda uid: cr.kick_pending(client, uid)
        with self.assertLogs("app.core.pipeline", level="ERROR"):
            await cr._handle_event(client, make_event(51, "всегда падает"))
            await self.settle(51)
            await pipeline.retry_stalled_inbox(kick)
            await self.settle(51)
            self.assertNotIn(("error", "51"), self.notes)                       # две попытки из трёх
            await pipeline.retry_stalled_inbox(kick)
            await self.settle(51)
        self.assertIn(("error", "51"), self.notes)
        self.assertEqual(await r.get_pending_inbox("51"), [])
