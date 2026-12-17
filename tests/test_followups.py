"""Напоминание о встрече (за сутки и за 2 часа) и одно напоминание клиенту, который замолчал после ответа бота."""
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest import mock

from app.booking.hours import BusinessHours
from app.core import followups, pipeline, reply_mode
from app.core.timeutils import BUSINESS_TZ, as_utc, now_utc
from sqlalchemy import update

from app.db import repository as repo
from app.db.base import async_session
from app.db.models import Event
from tests.test_pipeline import FakeAdapter, PipelineTestBase

HOURS = BusinessHours()        # пн–пт 9:00–17:00, без праздников


def warsaw(day: int, hour: int, minute: int = 0) -> datetime:
    """Ноябрь 2026: 16-е понедельник, 17-е вторник, 20-е пятница, 21-е суббота."""
    return datetime(2026, 11, day, hour, minute, tzinfo=BUSINESS_TZ)


class FailingAdapter(FakeAdapter):
    async def send_text(self, chat_ref: str, text: str):
        raise RuntimeError("окно 24 часа закрыто")


class NudgeWindowTests(PipelineTestBase):
    def test_next_day_from_opening_until_the_hour_the_client_wrote(self):
        start, end = followups.nudge_window(warsaw(17, 15), HOURS)
        self.assertEqual(start, as_utc(warsaw(18, 9)))
        self.assertEqual(end, as_utc(warsaw(18, 14, 45)))            # раньше 15:00: бот ещё может писать

    def test_evening_message_gets_the_whole_next_working_day(self):
        start, end = followups.nudge_window(warsaw(17, 20), HOURS)
        self.assertEqual((start, end), (as_utc(warsaw(18, 9)), as_utc(warsaw(18, 17))))

    def test_early_morning_message_is_nudged_the_same_day_in_working_hours(self):
        start, end = followups.nudge_window(warsaw(17, 7), HOURS)
        self.assertEqual((start, end), (as_utc(warsaw(17, 11)), as_utc(warsaw(17, 17))))

    def test_no_nudge_when_the_next_day_is_a_day_off(self):
        self.assertIsNone(followups.nudge_window(warsaw(20, 15), HOURS))     # пятница 15:00, суббота выходной
        self.assertIsNone(followups.nudge_window(warsaw(21, 12), HOURS))     # суббота

    def test_window_never_leaves_working_hours(self):
        for hour in range(24):
            window = followups.nudge_window(warsaw(17, hour), HOURS)
            if window:
                for moment in window:
                    local = moment.astimezone(BUSINESS_TZ)
                    self.assertTrue(9 <= local.hour + local.minute / 60 <= 17, (hour, local))
                self.assertLess(window[1] - as_utc(warsaw(17, hour)), timedelta(hours=24))


class LeadNudgeTests(PipelineTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await reply_mode.set_reply_mode("auto")
        self.cards: list[tuple[str, dict | None]] = []

        async def fake_notify(text, *, kind="info", user_external_id=None, extra=None):
            self.cards.append((kind, extra))
            return True

        for target, name, value in [(followups, "notify_owner", fake_notify), (followups, "_hours", lambda: HOURS)]:
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def lead(self, uid: str, wrote_at: datetime, last_role: str = "assistant"):
        await repo.get_or_create_user(uid, "telegram")
        inbox_id = await repo.add_inbox_message(uid, f"c-{uid}", f"m-{uid}", "Сколько стоит карта побыту?", wrote_at)
        await repo.mark_inbox([inbox_id], "processed")
        await repo.add_message(uid, "user", "Сколько стоит карта побыту?")
        if last_role == "assistant":
            await repo.add_message(uid, "assistant", "Стоимость 1500 PLN.")

    async def test_silent_lead_gets_one_nudge_next_day_in_working_hours(self):
        adapter = FakeAdapter()
        await self.lead("n1", warsaw(17, 15))
        self.assertEqual(await followups.send_lead_nudges(adapter, now=as_utc(warsaw(17, 19))), 0)      # вечером того же дня нет
        self.assertEqual(await followups.send_lead_nudges(adapter, now=as_utc(warsaw(18, 8))), 0)       # до открытия нет
        self.assertEqual(await followups.send_lead_nudges(adapter, now=as_utc(warsaw(18, 9, 5))), 1)
        self.assertEqual(len(adapter.sent), 1)
        self.assertIn("интересовались", adapter.sent[0][1])
        self.assertEqual(await followups.send_lead_nudges(adapter, now=as_utc(warsaw(18, 10))), 0)      # второй раз не пишем
        self.assertEqual(len(adapter.sent), 1)
        self.assertEqual(await repo.get_last_message_role("n1"), "assistant")

    async def test_nothing_after_the_24_hour_window(self):
        adapter = FakeAdapter()
        await self.lead("n2", warsaw(17, 15))
        self.assertEqual(await followups.send_lead_nudges(adapter, now=as_utc(warsaw(18, 15, 30))), 0)
        self.assertEqual(adapter.sent, [])

    async def test_clients_who_must_not_be_nudged(self):
        adapter = FakeAdapter()
        now = as_utc(warsaw(18, 10))
        await self.lead("verified", warsaw(17, 15))
        await repo.set_verified_phone("verified", "555100200")              # действующий клиент агентства
        await self.lead("unanswered", warsaw(17, 15), last_role="user")     # последнее слово не за ботом
        await self.lead("paused", warsaw(17, 15))
        await repo.pause_bot("paused", None)                                # диалог ведёт владелец
        await self.lead("hot", warsaw(17, 15))
        await repo.create_event("hot_lead", "hot")                          # клиента уже передали владельцу
        async with async_session() as session:                              # событие произошло после сообщения клиента
            await session.execute(update(Event).where(Event.user_external_id == "hot").values(created_at=as_utc(warsaw(17, 16))))
            await session.commit()
        self.assertEqual(await followups.send_lead_nudges(adapter, now=now), 0)
        self.assertEqual(adapter.sent, [])

    async def test_switch_turns_nudges_off(self):
        adapter = FakeAdapter()
        await self.lead("n3", warsaw(17, 15))
        await followups.set_nudge_enabled(False)
        self.assertEqual(await followups.send_lead_nudges(adapter, now=as_utc(warsaw(18, 10))), 0)
        await followups.set_nudge_enabled(True)
        self.assertEqual(await followups.send_lead_nudges(adapter, now=as_utc(warsaw(18, 10))), 1)

    async def test_draft_mode_sends_the_nudge_to_the_owner_first(self):
        adapter = FakeAdapter()
        await reply_mode.set_reply_mode("draft")
        await self.lead("n4", warsaw(17, 15))
        self.assertEqual(await followups.send_lead_nudges(adapter, now=as_utc(warsaw(18, 10))), 1)
        self.assertEqual(adapter.sent, [])                                  # клиенту ничего не ушло
        kind, extra = self.cards[-1]
        self.assertEqual(kind, "chat_draft")
        self.assertEqual(await pipeline.send_chat_draft(adapter, extra["draft_id"]), "🚀 Ответ отправлен клиенту.")
        self.assertEqual(len(adapter.sent), 1)
        count, _ = await repo.get_conversation_state("n4")
        self.assertEqual(count, 3)                                          # пустой реплики клиента в истории не появилось


class BookingReminderTests(PipelineTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manual: list[tuple[str, str]] = []

        async def fake_offer(uid, text, *, purpose, booking_id=None, draft_id=None):
            self.manual.append((uid, purpose))
            return True

        patcher = mock.patch.object(followups, "offer_manual_send", fake_offer)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def booking(self, uid: str, starts_in_hours: float, created_hours_ago: float = 72):
        start = now_utc() + timedelta(hours=starts_in_hours)
        await repo.get_or_create_user(uid, "telegram")
        await repo.add_inbox_message(uid, f"c-{uid}", f"m-{uid}", "запишите", now_utc(), status="processed")
        booking = await repo.create_booking(uid, "Анна", "", "консультация", start, start + timedelta(hours=1))
        await repo.update_booking(booking.id, created_at=now_utc() - timedelta(hours=created_hours_ago))
        return booking

    def test_stage_depends_on_time_left_and_on_when_the_booking_was_made(self):
        now = now_utc()

        def stage(left: float, age: float):
            start = now + timedelta(hours=left)
            return followups.reminder_stage(NS(start_at=start, created_at=now - timedelta(hours=age)), now)

        self.assertEqual(stage(23, 72), "day")
        self.assertEqual(stage(1.5, 72), "soon")
        self.assertIsNone(stage(30, 72))             # ещё рано
        self.assertIsNone(stage(23, 2))              # записался только что: за сутки не напоминаем
        self.assertIsNone(stage(1.5, 1))             # записался час назад на ближайшее время
        self.assertIsNone(stage(-1, 72))             # встреча уже началась

    async def test_reminder_is_sent_once_per_stage(self):
        adapter = FakeAdapter()
        await self.booking("r1", 23)
        self.assertEqual(await followups.send_booking_reminders(adapter), 1)
        self.assertEqual(await followups.send_booking_reminders(adapter), 0)
        self.assertEqual(len(adapter.sent), 1)
        self.assertIn("Напоминаем о консультации", adapter.sent[0][1])
        self.assertEqual(await followups.send_booking_reminders(adapter, now=now_utc() + timedelta(hours=21.5)), 1)   # за 2 часа
        self.assertEqual(len(adapter.sent), 2)

    async def test_owner_gets_the_text_when_the_bot_cannot_write(self):
        await self.booking("r2", 23)
        self.assertEqual(await followups.send_booking_reminders(FailingAdapter()), 1)
        self.assertEqual(self.manual[0][0], "r2")
        self.assertIn("напоминание о встрече", self.manual[0][1])
        self.assertEqual(await followups.send_booking_reminders(FailingAdapter()), 0)      # владельца второй раз не тревожим

    async def test_reminder_waits_while_the_bot_is_answering_the_client(self):
        adapter = FakeAdapter()
        await self.booking("r3", 23)
        await repo.add_inbox_message("r3", "c-r3", "m2", "а где вы находитесь?", now_utc())   # ждёт ответа бота
        self.assertEqual(await followups.send_booking_reminders(adapter), 0)
        self.assertEqual(adapter.sent, [])

    async def test_cancelled_booking_is_not_reminded(self):
        adapter = FakeAdapter()
        booking = await self.booking("r4", 23)
        await repo.update_booking(booking.id, status="cancelled")
        self.assertEqual(await followups.send_booking_reminders(adapter), 0)
