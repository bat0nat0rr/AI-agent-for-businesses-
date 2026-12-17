from datetime import datetime, timedelta
from unittest import mock

from app.booking.hours import parse_hours
from app.config import settings
from app.core import pipeline, reply_mode
from app.core.timeutils import BUSINESS_TZ, as_utc, now_utc
from app.db import repository as r
from tests.support import REAL_SLEEP, wait_until
from tests.test_pipeline import FakeAdapter, PipelineTestBase, const


class DraftTestBase(PipelineTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cards: list[tuple[str, str | None, dict | None, str]] = []

        async def collecting_notify(text, *, kind="info", user_external_id=None, extra=None):
            self.notes.append((kind, user_external_id))
            self.cards.append((kind, user_external_id, extra, text))
            return True

        patcher = mock.patch.object(pipeline, "notify_owner", collecting_notify)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.adapter = FakeAdapter()
        self.uid, self.chat = "wa:48555100300", "48555100300@s.whatsapp.net"

    async def receive(self, text: str, message_id: str):
        await pipeline.accept_incoming(self.adapter, uid=self.uid, chat_ref=self.chat, message_id=message_id,
                                       received_at=now_utc(), extract_text=const(text))

    def draft_cards(self):
        return [card for card in self.cards if card[0] == "chat_draft"]


class ReplyModeTests(DraftTestBase):
    async def test_default_is_auto_and_choice_is_remembered(self):
        self.assertEqual(await reply_mode.get_reply_mode(), "auto")
        await reply_mode.set_reply_mode("draft")
        self.assertEqual(await reply_mode.get_reply_mode(), "draft")
        with self.assertRaises(ValueError):
            await reply_mode.set_reply_mode("что-то")

    async def test_env_default_is_used_until_switched(self):
        with mock.patch.object(settings, "REPLY_MODE", "draft"):
            self.assertEqual(await reply_mode.get_reply_mode(), "draft")
            await reply_mode.set_reply_mode("auto")
            self.assertEqual(await reply_mode.get_reply_mode(), "auto")


class SemiModeTests(DraftTestBase):
    """Полуавтономный режим: в рабочее время «Черновики», в нерабочее время, выходные и праздники бот отвечает сам."""
    HOURS = parse_hours({"weekly": {d: ["09:00", "17:00"] for d in ("mon", "tue", "wed", "thu", "fri")},
                         "breaks": [["13:00", "14:00"]], "holidays": ["2026-11-11"]})

    @staticmethod
    def at(day: int, hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 11, day, hour, minute, tzinfo=BUSINESS_TZ)   # 9 ноября 2026: понедельник

    def test_working_time_follows_schedule_weekends_and_holidays(self):
        cases = [
            (self.at(9, 9, 0), True), (self.at(9, 16, 59), True), (self.at(9, 13, 30), True),    # перерыв считается рабочим
            (self.at(9, 8, 59), False), (self.at(9, 17, 0), False), (self.at(9, 23, 0), False),  # до и после работы
            (self.at(14, 12), False), (self.at(15, 12), False),                                  # суббота и воскресенье
            (self.at(11, 12), False),                                                            # праздник в среду
        ]
        for moment, expected in cases:
            self.assertEqual(reply_mode.is_working_time(moment, self.HOURS), expected, moment)

    def test_schedule_is_shown_in_one_line(self):
        self.assertEqual(reply_mode.schedule_text(self.HOURS), "пн–пт 09:00–17:00")
        uneven = parse_hours({"weekly": {"mon": ["09:00", "17:00"], "tue": ["09:00", "17:00"], "thu": ["10:00", "15:00"]}})
        self.assertEqual(reply_mode.schedule_text(uneven), "пн–вт 09:00–17:00, чт 10:00–15:00")

    async def test_effective_mode_depends_on_time_only_in_semi(self):
        with mock.patch.object(reply_mode, "_hours", lambda: self.HOURS):
            for mode in ("auto", "draft"):
                await reply_mode.set_reply_mode(mode)
                self.assertEqual(await reply_mode.get_effective_mode(self.at(9, 12)), mode)
                self.assertEqual(await reply_mode.get_effective_mode(self.at(9, 22)), mode)
            await reply_mode.set_reply_mode("semi")
            self.assertEqual(await reply_mode.get_reply_mode(), "semi")
            self.assertEqual(await reply_mode.get_effective_mode(self.at(9, 12)), "draft")
            self.assertEqual(await reply_mode.get_effective_mode(self.at(9, 22)), "auto")
            self.assertEqual(await reply_mode.get_effective_mode(self.at(14, 12)), "auto")
            self.assertEqual(await reply_mode.get_effective_mode(self.at(11, 12)), "auto")

    async def test_unreadable_hours_file_falls_back_to_drafts(self):
        await reply_mode.set_reply_mode("semi")
        with mock.patch.object(reply_mode, "load_hours", mock.Mock(side_effect=ValueError("битый файл"))):
            self.assertEqual(await reply_mode.get_effective_mode(self.at(9, 22)), "draft")

    async def test_semi_in_working_time_prepares_card_and_sends_nothing(self):
        await reply_mode.set_reply_mode("semi")
        with mock.patch.object(reply_mode, "is_working_time", lambda moment=None, hours=None: True):
            await self.receive("Привет", "m1")
            await self.settle(self.uid)
        self.assertEqual(self.adapter.sent, [])
        self.assertEqual(len(self.draft_cards()), 1)
        self.assertEqual((await r.get_inbox_message(self.uid, "m1")).status, "drafted")

    async def test_semi_outside_working_time_sends_by_itself(self):
        await reply_mode.set_reply_mode("semi")
        with mock.patch.object(reply_mode, "is_working_time", lambda moment=None, hours=None: False):
            await self.receive("Привет", "m1")
            await self.settle(self.uid)
        self.assertEqual(self.adapter.sent, [(self.chat, "re:Привет")])
        self.assertEqual(self.draft_cards(), [])

    async def test_card_left_from_working_time_is_replaced_by_own_reply_in_the_evening(self):
        await reply_mode.set_reply_mode("semi")
        with mock.patch.object(reply_mode, "is_working_time", lambda moment=None, hours=None: True):
            await self.receive("Привет", "m1")
            await self.settle(self.uid)
        draft_id = self.draft_cards()[0][2]["draft_id"]
        with mock.patch.object(reply_mode, "is_working_time", lambda moment=None, hours=None: False):
            await self.receive("Вы тут?", "m2")
            await self.settle(self.uid)
        self.assertEqual((await r.get_chat_draft(draft_id)).status, "superseded")
        self.assertEqual(self.adapter.sent, [(self.chat, "re:Клиент прислал несколько сообщений подряд, ответь на каждое:\n1) Привет\n2) Вы тут?")])   # бот ответил сам на обе реплики одной пачкой


class DraftFlowTests(DraftTestBase):
    async def test_auto_mode_still_sends_by_itself(self):
        await self.receive("Привет", "m1")
        await self.settle(self.uid)
        self.assertEqual(self.adapter.sent, [(self.chat, "re:Привет")])
        self.assertEqual(self.draft_cards(), [])

    async def test_draft_mode_prepares_card_and_sends_nothing(self):
        await reply_mode.set_reply_mode("draft")
        await self.receive("Привет", "m1")
        await self.settle(self.uid)
        self.assertEqual(self.adapter.sent, [])
        cards = self.draft_cards()
        self.assertEqual(len(cards), 1)
        draft_id = cards[0][2]["draft_id"]
        self.assertIn("Привет", cards[0][3])
        self.assertIn("re:Привет", cards[0][3])
        draft = await r.get_chat_draft(draft_id)
        self.assertEqual((draft.status, draft.draft_text, draft.chat_ref, draft.preview_sent), ("pending", "re:Привет", self.chat, True))
        self.assertEqual((await r.get_inbox_message(self.uid, "m1")).status, "drafted")
        self.assertEqual((await r.get_conversation_state(self.uid))[0], 0)   # в историю ничего не записано, пока ответ не ушёл

    async def test_send_uses_edited_text_commits_history_once(self):
        await reply_mode.set_reply_mode("draft")
        await self.receive("Привет", "m1")
        await self.settle(self.uid)
        draft_id = self.draft_cards()[0][2]["draft_id"]

        self.assertIn("обновлён", await pipeline.edit_chat_draft(draft_id, "Добрый день! Чем помочь?"))
        self.assertIn("отправлен", await pipeline.send_chat_draft(self.adapter, draft_id))
        self.assertEqual(self.adapter.sent, [(self.chat, "Добрый день! Чем помочь?")])
        self.assertEqual((await r.get_inbox_message(self.uid, "m1")).status, "processed")
        self.assertEqual((await r.get_conversation_state(self.uid))[0], 2)
        self.assertEqual((await r.get_chat_draft(draft_id)).status, "sent")

        self.assertIn("уже обработан", await pipeline.send_chat_draft(self.adapter, draft_id))   # второе нажатие
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertIn("нельзя", await pipeline.edit_chat_draft(draft_id, "поздно"))

    async def test_failed_send_keeps_draft_for_retry(self):
        await reply_mode.set_reply_mode("draft")
        await self.receive("Привет", "m1")
        await self.settle(self.uid)
        draft_id = self.draft_cards()[0][2]["draft_id"]

        async def broken(chat_ref, text):
            raise RuntimeError("сеть")
        with mock.patch.object(self.adapter, "send_text", broken), self.assertLogs("app.core.pipeline", level="ERROR"):
            self.assertIn("Не удалось", await pipeline.send_chat_draft(self.adapter, draft_id))
        self.assertEqual((await r.get_chat_draft(draft_id)).status, "pending")
        self.assertIn("отправлен", await pipeline.send_chat_draft(self.adapter, draft_id))
        self.assertEqual(len(self.adapter.sent), 1)

    async def test_manual_reply_closes_draft_and_silences_bot_for_an_hour(self):
        await reply_mode.set_reply_mode("draft")
        await r.get_or_create_user(self.uid, "whatsapp")   # в боевом ходе клиента создаёт движок
        await self.receive("Привет", "m1")
        await self.settle(self.uid)
        draft_id = self.draft_cards()[0][2]["draft_id"]

        status = await pipeline.close_chat_draft_manual(draft_id)
        self.assertIn("сами", status)
        self.assertEqual((await r.get_chat_draft(draft_id)).status, "closed")
        user = await r.get_user(self.uid)
        self.assertTrue(r.is_pause_active(user))
        self.assertAlmostEqual((as_utc(user.pause_until) - now_utc()).total_seconds(), 3600, delta=10)
        self.assertEqual((await r.get_inbox_message(self.uid, "m1")).status, "paused_logged")
        self.assertEqual([m["content"] for m in await r.get_history_for_prompt(self.uid)], ["Привет"])
        self.assertEqual(self.adapter.sent, [])
        self.assertIn("обработан", await pipeline.send_chat_draft(self.adapter, draft_id))

    async def test_new_client_message_supersedes_waiting_draft(self):
        await reply_mode.set_reply_mode("draft")
        await self.receive("первое", "m1")
        await self.settle(self.uid)
        first_id = self.draft_cards()[0][2]["draft_id"]

        await self.receive("второе", "m2")
        await self.settle(self.uid)
        cards = self.draft_cards()
        self.assertEqual(len(cards), 2)
        second_id = cards[1][2]["draft_id"]
        self.assertEqual((await r.get_chat_draft(first_id)).status, "superseded")
        second = await r.get_chat_draft(second_id)
        self.assertEqual((second.status, second.draft_text), ("pending", "re:Клиент прислал несколько сообщений подряд, ответь на каждое:\n1) первое\n2) второе"))   # один ответ на всю пачку
        self.assertIn("заменён", await pipeline.send_chat_draft(self.adapter, first_id))
        self.assertEqual(self.adapter.sent, [])

    async def test_pause_set_before_draft_blocks_card(self):
        await reply_mode.set_reply_mode("draft")
        await r.get_or_create_user(self.uid, "whatsapp")
        await self.receive("вопрос", "m1")
        await REAL_SLEEP(0.15)
        await r.pause_bot(self.uid)
        await self.settle(self.uid)
        self.assertEqual(self.draft_cards(), [])
        self.assertEqual((await r.get_conversation_state(self.uid))[0], 1)


class OwnerSilenceTests(DraftTestBase):
    async def owner_writes(self, message_id: str):
        await pipeline.handle_owner_message(self.uid, self.chat, message_id, "это менеджер", now_utc())

    async def test_each_owner_message_restarts_the_hour(self):
        await r.get_or_create_user(self.uid, "whatsapp")
        await self.owner_writes("o1")
        user = await r.get_user(self.uid)
        self.assertAlmostEqual((as_utc(user.pause_until) - now_utc()).total_seconds(), 3600, delta=10)
        self.assertEqual([kind for kind, _ in self.notes].count("takeover"), 1)

        await r.pause_bot(self.uid, 0.1)                     # осталось 6 минут
        await self.owner_writes("o2")
        user = await r.get_user(self.uid)
        self.assertAlmostEqual((as_utc(user.pause_until) - now_utc()).total_seconds(), 3600, delta=10)
        self.assertEqual([kind for kind, _ in self.notes].count("takeover"), 1)   # повторно не уведомляем

    async def test_longer_or_permanent_pause_is_not_shortened(self):
        await r.get_or_create_user(self.uid, "whatsapp")
        await r.pause_bot(self.uid, 24)
        await self.owner_writes("o1")
        self.assertAlmostEqual((as_utc((await r.get_user(self.uid)).pause_until) - now_utc()).total_seconds(), 24 * 3600, delta=10)

        await r.pause_bot(self.uid, None)
        await self.owner_writes("o2")
        user = await r.get_user(self.uid)
        self.assertTrue(user.is_bot_paused)
        self.assertIsNone(user.pause_until)

    async def test_silence_length_is_configurable(self):
        await r.get_or_create_user(self.uid, "whatsapp")
        with mock.patch.object(settings, "OWNER_TAKEOVER_SILENCE_MINUTES", 30):
            await self.owner_writes("o1")
        user = await r.get_user(self.uid)
        self.assertAlmostEqual((as_utc(user.pause_until) - now_utc()).total_seconds(), 1800, delta=10)
