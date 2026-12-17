import asyncio
from types import SimpleNamespace as NS
from unittest import mock

import main as app_main
from app.channels.telegram import admin_bot, business
from app.config import settings
from app.core import pipeline
from tests.support import DBTestCase


class FakeSession:
    async def close(self):
        pass


class FakeBot:
    session = FakeSession()


class StartupModeTests(DBTestCase):
    async def run_main(self, mode: str):
        started: list[str] = []

        async def fake_admin(bot, dispatcher):
            started.append("admin")      # админ-бот «поработал» и завершился: main() после этого остановится

        async def fake_loop(kick):
            started.append("maintenance")
            await asyncio.sleep(3600)

        async def no_recover(adapter):
            started.append(f"recover:{type(adapter).__name__}")

        async def no_init():
            return None

        build = mock.Mock(return_value=(FakeBot(), object()))
        old = (admin_bot.hooks.kick_processing, admin_bot.hooks.send_chat_draft, admin_bot.hooks.close_chat_draft)
        self.addCleanup(lambda: (setattr(admin_bot.hooks, "kick_processing", old[0]),
                                 setattr(admin_bot.hooks, "send_chat_draft", old[1]),
                                 setattr(admin_bot.hooks, "close_chat_draft", old[2])))
        with mock.patch.object(settings, "TELEGRAM_MODE", mode), \
                mock.patch.object(app_main, "init_db", no_init), \
                mock.patch.object(settings, "BOOKING_BACKEND", "none"), \
                mock.patch.object(admin_bot, "build_admin_bot", build), \
                mock.patch.object(admin_bot, "run_admin_bot", fake_admin), \
                mock.patch.object(app_main, "maintenance_loop", fake_loop), \
                mock.patch.object(pipeline, "recover_pending_inbox", no_recover), \
                mock.patch.object(app_main.signal, "SIGTERM", None), mock.patch.object(app_main.signal, "SIGINT", None), \
                mock.patch.object(settings, "GMAIL_ADDRESS", None), \
                mock.patch("builtins.print"):   # в консоли без UTF-8 эмодзи в приветствии не печатаются
            await asyncio.wait_for(app_main.main(), timeout=10)
        return started, build

    async def test_business_mode_never_starts_telethon(self):
        def boom(*args, **kwargs):
            raise AssertionError("Telethon не должен запускаться в режиме business")

        with mock.patch.object(app_main, "_connect_userbot", boom):
            started, build = await self.run_main("business")
        self.assertIn("admin", started)
        self.assertIn("recover:BusinessAdapter", started)
        self.assertEqual(build.call_args.args[0], (business.router,))        # бизнес-обработчики подключены к админ-боту
        self.assertTrue(callable(admin_bot.hooks.send_chat_draft))
        self.assertTrue(callable(admin_bot.hooks.close_chat_draft))

    async def test_userbot_mode_connects_telethon_and_uses_its_adapter(self):
        class FakeAdapter:
            channel = "telegram"

        class FakeClient:
            async def run_until_disconnected(self):
                return None

            async def disconnect(self):
                return None

        async def fake_connect():
            return FakeClient(), FakeAdapter()

        with mock.patch.object(app_main, "_connect_userbot", fake_connect):
            started, build = await self.run_main("userbot")
        self.assertIn("recover:FakeAdapter", started)
        self.assertEqual(build.call_args.args[0], ())

    async def test_unknown_mode_is_refused(self):
        with self.assertRaises(SystemExit):
            await self.run_main("telegram-business")
