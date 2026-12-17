import asyncio
from types import SimpleNamespace as NS
from unittest import mock

from app.channels.email import service as email_service
from app.channels.telegram import admin_bot as ab
from app.channels.telegram import client_router as cr
from app.config import settings
from app.core import budget, llm_engine
from app.core.timeutils import business_today_iso
from app.db import repository as r
from tests.support import DBTestCase, FakeClient, REAL_SLEEP, agent, make_event
from tests.test_admin_bot import ADMIN, FakeCallback, FakeMessage
from tests.test_email import EmailTestBase, raw_email
from tests.test_engine import FakeOpenAI, message
from tests.test_router import RouterTestBase


class BudgetModuleTests(DBTestCase):
    async def test_counter_is_atomic_under_concurrency(self):
        results = await asyncio.gather(*[r.incr_state("c") for _ in range(20)])
        self.assertEqual(sorted(results)[-1], 20)
        self.assertEqual(await r.get_state("c"), "20")

    async def test_budget_runs_out_at_the_limit(self):
        with mock.patch.object(settings, "GLOBAL_DAILY_REPLY_LIMIT", 2):
            self.assertTrue(await budget.has_budget())
            await budget.register_reply()
            self.assertTrue(await budget.has_budget())
            await budget.register_reply()
            self.assertFalse(await budget.has_budget())
            self.assertEqual((await budget.used_today(), await budget.daily_limit()), (2, 2))

    async def test_manual_bonus_raises_the_limit_and_accumulates(self):
        with mock.patch.object(settings, "GLOBAL_DAILY_REPLY_LIMIT", 2), mock.patch.object(settings, "GLOBAL_LIMIT_BONUS_STEP", 100):
            await budget.register_reply()
            await budget.register_reply()
            self.assertEqual(await budget.grant_bonus(), 102)
            self.assertTrue(await budget.has_budget())
            self.assertEqual(await budget.grant_bonus(), 202)           # повторное нажатие прибавляет ещё

    async def test_bonus_is_valid_only_for_the_day_it_was_given(self):
        with mock.patch.object(settings, "GLOBAL_DAILY_REPLY_LIMIT", 2):
            await r.set_state(budget.BONUS_DAY_KEY, "2000-01-01")        # бонус остался со вчерашнего дня
            await r.set_state(budget.BONUS_KEY, "1000")
            self.assertEqual(await budget.daily_limit(), 2)
            self.assertEqual(await budget.grant_bonus(10), 12)           # новый день начинается с нуля, а не с вчерашних 1000

    async def test_owner_is_notified_once_per_day(self):
        self.assertTrue(await budget.first_notification_today())
        self.assertFalse(await budget.first_notification_today())

    async def test_every_model_reply_is_counted_by_the_engine(self):
        fake = FakeOpenAI([message(parsed=agent("Ответ 1")), message(parsed=agent("Ответ 2"))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            await llm_engine.generate_agent_response("b1", "telegram", "привет")
            await llm_engine.generate_agent_response("b1", "telegram", "ещё вопрос")
        self.assertEqual(await budget.used_today(), 2)


class TelegramBudgetTests(RouterTestBase):
    async def test_exhausted_budget_keeps_the_bot_silent_and_keeps_messages_queued(self):
        client = FakeClient()
        with mock.patch.object(settings, "GLOBAL_DAILY_REPLY_LIMIT", 0):
            await cr._handle_event(client, make_event(101, "первый"))
            await cr._handle_event(client, make_event(102, "второй"))
            await REAL_SLEEP(1.0)
            await self.settle(101)
            await self.settle(102)
        self.assertEqual((client.sent, client.acks), ([], 0))                      # ни ответа, ни «прочитано»
        self.assertEqual(len(await r.get_pending_inbox("101")), 1)                 # сообщение не потеряно
        self.assertEqual([k for k, _ in self.notes].count("budget"), 1)            # владельцу одна карточка, а не две

    async def test_owner_bonus_lets_queued_messages_through(self):
        client = FakeClient()
        with mock.patch.object(settings, "GLOBAL_DAILY_REPLY_LIMIT", 0), mock.patch.object(settings, "GLOBAL_LIMIT_BONUS_STEP", 5):
            await cr._handle_event(client, make_event(103, "ждёт"))
            await self.settle(103)
            self.assertEqual(client.sent, [])
            await budget.grant_bonus()                                              # кнопка «+N» у владельца
            self.assertTrue(await cr.kick_pending(client, "103"))                   # фоновая проверка делает то же самое сама раз в минуту
            await self.settle(103)
        self.assertEqual(client.sent, ["re:ждёт"])


class EmailBudgetTests(EmailTestBase):
    async def test_exhausted_budget_leaves_mail_unread_until_the_limit_grows(self):
        self.mail.inbox["1"] = raw_email()
        with mock.patch.object(settings, "GLOBAL_DAILY_REPLY_LIMIT", 0), mock.patch.object(settings, "GLOBAL_LIMIT_BONUS_STEP", 5):
            _, created = await self.poll()
            self.assertEqual((created, self.mail.drafts, self.mail.seen), (0, {}, set()))
            await self.poll()                                                       # второй опрос: карточка владельцу всё ещё одна
            self.assertEqual([k for k, _ in self.texts].count("budget"), 1)
            await budget.grant_bonus()
            _, created = await self.poll()
        self.assertEqual(created, 1)


class AdminBudgetTests(DBTestCase):
    def test_budget_card_has_the_plus_button(self):
        keyboard = ab.build_keyboard("budget", None)
        self.assertEqual([b.callback_data for row in keyboard.inline_keyboard for b in row], ["gbonus"])
        self.assertIn("потолок", ab.format_card("budget", "Лимит исчерпан", None, None))

    async def test_plus_button_raises_the_limit_and_only_for_the_owner(self):
        with mock.patch.object(settings, "GLOBAL_DAILY_REPLY_LIMIT", 10), mock.patch.object(settings, "GLOBAL_LIMIT_BONUS_STEP", 100):
            callback = FakeCallback(ADMIN, "gbonus")
            await ab.on_callback(callback)
            self.assertIn("110", callback.edits[-1][0])
            self.assertEqual(await budget.daily_limit(), 110)

            stranger = FakeCallback(999, "gbonus")
            await ab.on_callback(stranger)
            self.assertEqual((await budget.daily_limit(), stranger.edits), (110, []))

    async def test_status_shows_usage_and_the_button(self):
        sent = []

        class Msg(FakeMessage):
            async def answer(self, text, **kwargs):
                sent.append((text, kwargs))

        await budget.register_reply()
        await ab.cmd_status(Msg(ADMIN))
        text, kwargs = sent[0]
        self.assertIn(f"Ответов сегодня: 1 из {settings.GLOBAL_DAILY_REPLY_LIMIT}", text)
        self.assertEqual(kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "gbonus")


class VoiceLimitTests(DBTestCase):
    def voice_event(self, duration, size=100_000):
        async def download_media(file=None):
            return b"audio"

        return NS(message=NS(voice=True, file=NS(duration=duration, size=size), download_media=download_media, text=""))

    async def extract(self, event):
        transcribed = []

        async def fake_transcribe(audio, language=None):
            transcribed.append(audio)
            return "расшифровка"

        with mock.patch.object(cr, "transcribe_audio_bytes", fake_transcribe):
            text = await cr._extract_text(event, "7")
        return text, transcribed

    async def test_voice_within_two_minutes_is_transcribed(self):
        text, transcribed = await self.extract(self.voice_event(duration=120))
        self.assertEqual(text, "[Голосовое сообщение]: расшифровка")
        self.assertEqual(transcribed, [b"audio"])

    async def test_longer_voice_is_not_downloaded_or_transcribed(self):
        text, transcribed = await self.extract(self.voice_event(duration=121))
        self.assertEqual(transcribed, [])
        self.assertIn("слишком длинное", text)
        self.assertIn("написать вопрос текстом", text)                              # модель получит указание вежливо попросить текст

    async def test_fake_duration_does_not_bypass_the_size_limit(self):
        text, transcribed = await self.extract(self.voice_event(duration=5, size=30_000_000))
        self.assertEqual(transcribed, [])
        self.assertIn("слишком длинное", text)
