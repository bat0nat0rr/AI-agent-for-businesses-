import csv
import io
import json
import zipfile
from datetime import datetime, time, timedelta
from types import SimpleNamespace as NS
from unittest import mock

from app.booking.hours import BusinessHours
from app.channels.telegram import admin_bot as ab
from app.core import events, pipeline, report
from app.core.export import build_export_zip
from app.core.timeutils import BUSINESS_TZ, now_utc
from sqlalchemy import update

from app.db import repository as repo
from app.db.base import async_session
from app.db.models import User
from tests.support import DBTestCase
from tests.test_admin_bot import ADMIN, FakeCallback
from tests.test_admin_menu import Msg


async def set_name(uid: str, name: str) -> None:
    async with async_session() as session:
        await session.execute(update(User).where(User.external_id == uid).values(name=name))
        await session.commit()


def local(day: datetime, hh: int, mm: int = 0) -> datetime:
    return day.replace(hour=hh, minute=mm)


def monday(weeks_back: int = 1) -> datetime:
    today = datetime.now(BUSINESS_TZ).date()
    day = today - timedelta(days=today.weekday() + 7 * weeks_back)
    return datetime.combine(day, time(0), tzinfo=BUSINESS_TZ)


class ReportBase(DBTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(report, "_hours", lambda: BusinessHours(breaks=[(time(13), time(14))]))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def inquiry(self, uid, name, when, text="Здравствуйте", status="processed"):
        await repo.get_or_create_user(uid, "telegram")
        if name:
            await set_name(uid, name)
        row_id = await repo.add_inbox_message(uid, f"c|{uid}", f"m{when.timestamp()}", text, when, status="pending")
        await repo.mark_inbox([row_id], status)


class OutsideHoursTests(ReportBase):
    def test_weekend_holiday_and_evening_are_outside(self):
        hours = BusinessHours(breaks=[(time(13), time(14))], holidays={monday(2).date() + timedelta(days=1)})
        mon = monday(2)
        self.assertFalse(report.is_outside_hours(local(mon, 10), hours))
        self.assertFalse(report.is_outside_hours(local(mon, 13, 30), hours))          # перерыв считается рабочим временем
        self.assertTrue(report.is_outside_hours(local(mon, 8, 59), hours))
        self.assertTrue(report.is_outside_hours(local(mon, 17), hours))
        self.assertTrue(report.is_outside_hours(local(mon + timedelta(days=5), 11), hours))   # суббота
        self.assertTrue(report.is_outside_hours(local(mon + timedelta(days=1), 11), hours))   # праздник


class ReportTests(ReportBase):
    async def test_counts_outside_hours_voice_clients_and_previous_week(self):
        end = now_utc()
        start = end - timedelta(days=7)
        mon = monday(1)
        await self.inquiry("u1", None, (start + timedelta(hours=1)).astimezone(BUSINESS_TZ))
        await self.inquiry("u1", None, (start + timedelta(hours=2)).astimezone(BUSINESS_TZ), text="[Голосовое сообщение]: привет")
        await self.inquiry("u2", None, (start + timedelta(days=2)).astimezone(BUSINESS_TZ))
        await self.inquiry("u3", None, (start - timedelta(days=2)).astimezone(BUSINESS_TZ))        # прошлая неделя
        data = await report.build_report(end)
        self.assertEqual(data.inquiries, 3)
        self.assertEqual(data.voice, 1)
        self.assertEqual(data.clients, 2)
        self.assertEqual(data.prev_inquiries, 1)
        self.assertLessEqual(data.outside, 3)

    async def test_events_and_bookings_are_summarised_in_text(self):
        await events.record_event("hot_lead", "u1")
        await events.record_event("hot_lead", "u2")
        await events.record_event("bot_reply", "u1")
        await events.record_event("draft_edited", "u1")
        text = report.format_report(await report.build_report())
        self.assertIn("горячих лидов передано вам: 2", text)
        self.assertIn("ответов бота: 1", text)
        self.assertIn("черновиков изменено вами: 1", text)
        self.assertIn("не измеряет", text)             # честная оговорка про «спасённые» обращения

    async def test_text_warns_when_events_started_later_than_period(self):
        await events.record_event("bot_reply", "u1")
        data = await report.build_report(now_utc() + timedelta(days=3))        # период начался раньше первого события
        self.assertIn("записываются с", report.format_report(data))

    async def test_empty_period_does_not_crash(self):
        text = report.format_report(await report.build_report())
        self.assertIn("Обращений: 0", text)


class CsvTests(ReportBase):
    async def test_csv_has_names_but_no_texts_or_phones(self):
        when = (now_utc() - timedelta(hours=3)).astimezone(BUSINESS_TZ)
        await self.inquiry("u1", "Анна", when, text="Мой телефон +48 555 100 200, секретный вопрос")
        await self.inquiry("u2", None, when + timedelta(minutes=1), text="[Голосовое сообщение]: привет")
        data = await report.build_csv(now_utc() - timedelta(days=1), now_utc() + timedelta(days=1))
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        decoded = data.decode("utf-8-sig")
        self.assertNotIn("555 100 200", decoded)
        self.assertNotIn("секретный", decoded)
        rows = list(csv.reader(io.StringIO(decoded), delimiter=";"))
        self.assertEqual(rows[0], ["время", "клиент", "канал", "вне рабочих часов", "тип", "статус"])
        self.assertEqual(len(rows), 3)
        self.assertEqual({r[4] for r in rows[1:]}, {"текст", "голосовое"})
        self.assertEqual({r[1] for r in rows[1:]}, {"Анна", report.NO_NAME})


class WeeklyTests(ReportBase):
    async def test_sent_once_on_monday_after_nine_and_marked_only_when_delivered(self):
        sent = []

        async def deliver(text, **kwargs):
            sent.append(kwargs.get("kind"))
            return self.deliver_ok

        self.deliver_ok = False
        mon = monday(1).replace(hour=9, minute=30).astimezone()
        with mock.patch.object(report, "notify_owner", deliver):
            self.assertFalse(await report.send_weekly_report_if_due(mon))         # не доставлено: отметки нет
            self.deliver_ok = True
            self.assertTrue(await report.send_weekly_report_if_due(mon))
            self.assertFalse(await report.send_weekly_report_if_due(mon + timedelta(hours=2)))   # в тот же день второй раз не шлём
            self.assertFalse(await report.send_weekly_report_if_due(mon.replace(hour=8) + timedelta(days=1)))   # вторник
        self.assertEqual(sent, ["report", "report"])

    async def test_not_before_nine(self):
        with mock.patch.object(report, "notify_owner", mock.AsyncMock(return_value=True)) as notify:
            self.assertFalse(await report.send_weekly_report_if_due(monday(1).replace(hour=8, minute=59).astimezone()))
        notify.assert_not_called()


class ExportTests(DBTestCase):
    async def test_full_export_contains_phones_and_dialogues(self):
        await repo.get_or_create_user("u1", "telegram")
        await repo.add_message("u1", "user", "Мой телефон +48 555 100 200")
        await repo.add_message("u1", "assistant", "Передам менеджеру")
        data = await build_export_zip()
        archive = zipfile.ZipFile(io.BytesIO(data))
        self.assertEqual(sorted(archive.namelist()), ["README.txt", "bookings.csv", "clients.csv", "messages.csv"])
        messages = archive.read("messages.csv").decode("utf-8-sig")
        self.assertIn("+48 555 100 200", messages)
        self.assertIn("Передам менеджеру", messages)
        self.assertIn("персональные данные", archive.read("README.txt").decode("utf-8"))

    async def test_empty_database_exports_headers_only(self):
        archive = zipfile.ZipFile(io.BytesIO(await build_export_zip()))
        self.assertEqual(len(archive.read("clients.csv").decode("utf-8-sig").strip().splitlines()), 1)


class EventsInPipelineTests(DBTestCase):
    async def kinds(self):
        counts = await repo.count_events_by_kind(now_utc() - timedelta(hours=1), now_utc() + timedelta(hours=1))
        return counts

    async def test_flags_are_recorded(self):
        turn = NS(blocked_leaks=["остаток"], verification_phone=None, verification_name=None,
                  response=NS(needs_human_escalation=True, is_ready_for_manager=True, internal_reasoning="r"))
        await repo.get_or_create_user("u1", "telegram")
        with mock.patch.object(pipeline, "notify_owner", mock.AsyncMock(return_value=True)):
            await pipeline._notify_turn_flags("u1", turn)
        counts = await self.kinds()
        self.assertEqual(counts.get("escalation"), 1)
        self.assertEqual(counts.get("leak_blocked"), 1)
        self.assertNotIn("hot_lead", counts)        # эскалация главнее «горячего лида»

    async def test_record_event_never_raises(self):
        with mock.patch.object(repo, "create_event", mock.AsyncMock(side_effect=RuntimeError("db"))):
            await events.record_event("bot_reply", "u1")


class AdminReportTests(DBTestCase):
    async def test_report_command_and_csv_button(self):
        message = Msg()
        await ab.cmd_report(message)
        text, kwargs = message.replies[0]
        self.assertIn("Обращений", text)
        self.assertEqual([b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row], ["rpcsv", "rpexport"])

        sent = []

        async def answer_document(document, **kwargs):
            sent.append((document.filename, kwargs.get("caption")))

        callback = FakeCallback(ADMIN, "rpcsv")
        callback.message.answer_document = answer_document
        await ab.on_callback(callback)
        self.assertTrue(sent[0][0].endswith(".csv"))

    async def test_strangers_get_nothing(self):
        sent = []
        callback = FakeCallback(999, "rpcsv")
        callback.message.answer_document = lambda *a, **k: sent.append(1)
        await ab.on_callback(callback)
        self.assertEqual(sent, [])

    async def test_export_command_sends_zip_and_refuses_oversize(self):
        sent = []
        message = Msg()

        async def answer_document(document, **kwargs):
            sent.append(document.filename)

        message.answer_document = answer_document
        await ab.cmd_export(message)
        self.assertEqual(sent, ["export.zip"])
        with mock.patch.object(ab, "MAX_EXPORT_BYTES", 10):
            message = Msg()
            message.answer_document = answer_document
            await ab.cmd_export(message)
        self.assertIn("слишком большая", message.replies[0][0])
