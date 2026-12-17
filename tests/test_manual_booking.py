"""Ручная запись менеджером: пошаговый диалог в админ-боте (имя, телефон, тема, дата, время)."""
from datetime import date, time
from types import SimpleNamespace as NS

from app.booking.hours import BusinessHours
from app.booking.service import BookingService
from app.channels.telegram import admin_bookings as bk
from app.core import tools
from app.core.timeutils import as_utc
from app.db import repository as repo
from tests.support import DBTestCase
from tests.test_booking import FakeCalendar, at, next_weekday

CHAT, THREAD = -100500, 7


class Target:
    """Куда бот отвечает: запоминает тексты и клавиатуры."""

    def __init__(self):
        self.sent: list[tuple[str, object]] = []

    async def answer(self, text, reply_markup=None, **kwargs):
        self.sent.append((text, reply_markup))

    @property
    def last(self) -> str:
        return self.sent[-1][0]

    def buttons(self) -> list[str]:
        markup = self.sent[-1][1]
        return [b.text for row in markup.inline_keyboard for b in row] if markup else []


class ParserTests(DBTestCase):
    def test_dates(self):
        today = date(2026, 11, 14)
        self.assertEqual(bk.parse_date_text("16.11", today), date(2026, 11, 16))
        self.assertEqual(bk.parse_date_text("2026-11-16", today), date(2026, 11, 16))
        self.assertEqual(bk.parse_date_text("16.11.26", today), date(2026, 11, 16))
        self.assertEqual(bk.parse_date_text("02.01", today), date(2027, 1, 2))      # прошедшая дата без года уходит на следующий год
        self.assertIsNone(bk.parse_date_text("послезавтра", today))

    def test_times(self):
        self.assertEqual(bk.parse_time_text("11:00"), "11:00")
        self.assertEqual(bk.parse_time_text("9.30"), "09:30")
        self.assertEqual(bk.parse_time_text("14"), "14:00")
        self.assertIsNone(bk.parse_time_text("вечером"))
        self.assertIsNone(bk.parse_time_text("25:00"))


class FlowTests(DBTestCase):
    def setUp(self):
        super().setUp()
        self.cal = FakeCalendar()
        self.svc = BookingService(self.cal, BusinessHours(breaks=[(time(13), time(14))]))
        tools.set_booking_service(self.svc)
        self.addCleanup(tools.set_booking_service, None)
        self.events: list[str] = []

        async def listener(event, booking):
            self.events.append(event)

        tools.booking_listeners.append(listener)
        self.addCleanup(tools.booking_listeners.remove, listener)
        self.day = next_weekday(1)
        self.day_text = self.day.date().strftime("%d.%m.%Y")

    async def reply(self, target, text):
        flow = await bk._flow_load(CHAT, THREAD)
        await bk.advance(target, CHAT, THREAD, flow, text)

    async def test_full_flow_creates_booking_and_sends_event(self):
        await repo.get_or_create_user("m1", "telegram")
        target = Target()
        await bk.start_flow(target, CHAT, THREAD, "m1")
        self.assertIn("зовут", target.last)
        await self.reply(target, "Анна")
        self.assertIn("Телефон", target.last)
        await self.reply(target, "+48 555 111 222")
        self.assertIn("Тема", target.last)
        await self.reply(target, "карта побыту")
        self.assertIn("Формат", target.last)
        self.assertIn("Онлайн (видеосвязь)", target.buttons())
        await self.reply(target, "что-то другое")                # не формат: вопрос остаётся
        self.assertEqual((await bk._flow_load(CHAT, THREAD))["step"], "format")
        await self.reply(target, "online")                       # нажатие кнопки передаёт код формата
        self.assertIn("день", target.last)
        await self.reply(target, self.day_text)
        self.assertIn("время", target.last)
        self.assertIn("10:00", target.buttons())
        await self.reply(target, "10:00")
        self.assertIn("Запись создана", target.last)
        booking = (await repo.list_user_bookings("m1"))[0]
        self.assertEqual(as_utc(booking.start_at), as_utc(at(self.day, 10)))
        self.assertEqual(booking.client_name, "Анна")
        self.assertEqual(booking.meeting_format, "online")
        self.assertEqual(self.events, ["booked"])
        self.assertIsNone(await bk._flow_load(CHAT, THREAD))

    async def test_date_is_chosen_by_month_and_day_buttons(self):
        await repo.get_or_create_user("m9", "telegram")
        target = Target()
        await bk.start_flow(target, CHAT, THREAD, "m9")
        for value in ("Анна", "-", "тема", "office"):
            await self.reply(target, value)
        month_buttons = target.buttons()
        self.assertTrue(any(str(self.day.year) in b for b in month_buttons))      # на шаге даты показаны кнопки месяцев
        rows, any_free = await bk._day_rows(self.day.year, self.day.month)
        callbacks = [b.callback_data for row in rows for b in row]
        self.assertTrue(any_free)
        self.assertIn(f"mbf:d:{self.day.date().isoformat()}", callbacks)           # день со свободным временем есть среди кнопок
        self.assertIn("mbf:back", callbacks)
        flow = await bk._flow_load(CHAT, THREAD)
        await bk.advance(target, CHAT, THREAD, flow, self.day.date().isoformat())  # нажатие кнопки дня передаёт дату в формате ISO
        self.assertIn("время", target.last)
        self.assertIn("10:00", target.buttons())

    async def test_busy_time_is_refused_and_free_times_are_offered(self):
        await self.svc.book("other", "Олег", "", "x", at(self.day, 10))
        await repo.get_or_create_user("m2", "telegram")
        target = Target()
        await bk.start_flow(target, CHAT, THREAD, "m2")
        for value in ("Анна", "-", "тема", "в офисе", self.day_text):
            await self.reply(target, value)
        self.assertNotIn("10:00", target.buttons())          # занятое время среди свободных не показываем
        await self.reply(target, "10:00")
        self.assertIn("занято", target.last)
        self.assertIn("11:00", target.buttons())
        self.assertEqual(await repo.list_user_bookings("m2"), [])
        await self.reply(target, "11:00")                    # менеджер выбирает другое время: запись создаётся
        self.assertIn("Запись создана", target.last)

    async def test_bad_phone_date_and_time_keep_the_same_question(self):
        await repo.get_or_create_user("m3", "telegram")
        target = Target()
        await bk.start_flow(target, CHAT, THREAD, "m3")
        await self.reply(target, "Анна")
        await self.reply(target, "12")
        self.assertIn("телефон", target.last.lower())
        self.assertEqual((await bk._flow_load(CHAT, THREAD))["step"], "phone")
        await self.reply(target, "-")
        await self.reply(target, "тема")
        await self.reply(target, "phone")
        await self.reply(target, "вчера")
        self.assertEqual((await bk._flow_load(CHAT, THREAD))["step"], "date")
        await self.reply(target, self.day_text)
        await self.reply(target, "вечером")
        self.assertEqual((await bk._flow_load(CHAT, THREAD))["step"], "time")

    async def test_existing_booking_blocks_the_flow(self):
        await repo.get_or_create_user("m4", "telegram")
        await self.svc.book("m4", "Анна", "", "x", at(self.day, 10))
        target = Target()
        await bk.start_flow(target, CHAT, THREAD, "m4")
        self.assertIn("уже есть запись", target.last)
        self.assertIsNone(await bk._flow_load(CHAT, THREAD))

    async def test_flows_in_different_topics_do_not_mix(self):
        await repo.get_or_create_user("m5", "telegram")
        target = Target()
        await bk.start_flow(target, CHAT, THREAD, "m5")
        self.assertIsNone(await bk._flow_load(CHAT, THREAD + 1))
        self.assertIsNone(await bk._flow_load(CHAT, None))

    async def test_stale_flow_expires(self):
        await repo.get_or_create_user("m7", "telegram")
        await bk.start_flow(Target(), CHAT, THREAD, "m7")
        flow = await bk._flow_load(CHAT, THREAD)
        flow["started"] = "2020-01-01T00:00:00+00:00"
        await bk._flow_save(CHAT, THREAD, flow)
        self.assertIsNone(await bk._flow_load(CHAT, THREAD))

    async def test_text_filter_ignores_menu_buttons_commands_and_strangers(self):
        await repo.get_or_create_user("m8", "telegram")
        await bk.start_flow(Target(), CHAT, THREAD, "m8")
        from app.channels.telegram.admins import admin_ids
        admin = admin_ids()[0]
        def msg(text, user=admin):
            return NS(from_user=NS(id=user), text=text, chat=NS(id=CHAT), message_thread_id=THREAD, is_topic_message=True)
        self.assertTrue(await bk._flow_active(msg("Анна")))
        self.assertFalse(await bk._flow_active(msg("/clients")))
        self.assertFalse(await bk._flow_active(msg("Анна", user=999999)))
        bk.RESERVED_TEXTS.add("📊 Статус")
        self.addCleanup(bk.RESERVED_TEXTS.discard, "📊 Статус")
        self.assertFalse(await bk._flow_active(msg("📊 Статус")))
