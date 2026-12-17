"""Замечания живого теста 10 декабря 2026 (gpt-6-luna в Telegram)."""
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest import mock

from app.core import llm_engine, pipeline, tools
from app.core.timeutils import now_utc
from app.db import repository as repo
from tests.support import DBTestCase, agent
from tests.test_engine import FakeOpenAI, message
from tests.test_feedback_1116 import BookingToolBase


class KeepTwiceTests(DBTestCase):
    """«Оставить боту» нажали второй раз (на другой карточке): клиент не должен получить тот же ответ ещё раз."""

    async def test_second_keep_does_not_requote_the_same_messages(self):
        adapter = NS(channel="telegram")
        await repo.get_or_create_user("k1", "telegram")
        await repo.add_inbox_message("k1", "chat-1", "m1", "Привет", now_utc(), status="processed")
        await repo.add_message("k1", "user", "Мне пришёл отказ, что делать?")
        await repo.add_message("k1", "assistant", "Передаю специалисту")
        with mock.patch.object(pipeline, "kick_pending", mock.AsyncMock(return_value=True)):
            self.assertTrue(await pipeline.recheck_after_keep(adapter, "k1"))
            marker = (await repo.get_pending_inbox("k1"))[0]
            await repo.mark_inbox([marker.id], "processed")
            await repo.add_message("k1", "user", marker.text)          # бот ответил на перечитывание
            await repo.add_message("k1", "assistant", "Уточню у менеджера и сообщу")
            self.assertFalse(await pipeline.recheck_after_keep(adapter, "k1"))
        self.assertEqual(await repo.get_pending_inbox("k1"), [])

    async def test_new_client_message_after_keep_is_rechecked(self):
        adapter = NS(channel="telegram")
        await repo.get_or_create_user("k2", "telegram")
        await repo.add_inbox_message("k2", "chat-2", "m1", "Привет", now_utc(), status="processed")
        await repo.add_message("k2", "user", f"{pipeline.RECHECK_PREFIX}. Клиент писал: - Отказ]")
        await repo.add_message("k2", "assistant", "Уточню у менеджера")
        await repo.add_message("k2", "user", "А сколько стоит обжалование?")
        await repo.add_message("k2", "assistant", "Передаю специалисту")
        with mock.patch.object(pipeline, "kick_pending", mock.AsyncMock(return_value=True)):
            self.assertTrue(await pipeline.recheck_after_keep(adapter, "k2"))
        text = (await repo.get_pending_inbox("k2"))[0].text
        self.assertIn("- А сколько стоит обжалование?", text)
        self.assertNotIn("Отказ", text)
        self.assertIn("needs_human_escalation не ставь", text)


class NoEscalationAfterKeepTests(DBTestCase):
    def turn(self):
        return NS(response=agent("Уточню у менеджера и сообщу.", needs_human_escalation=True), unanswered_question="Что делать?")

    def test_recheck_turn_drops_escalation_and_unanswered(self):
        turn = self.turn()
        pipeline.drop_flags_after_keep([NS(text=f"{pipeline.RECHECK_PREFIX}. Клиент писал: ...]")], turn)
        self.assertFalse(turn.response.needs_human_escalation)
        self.assertIsNone(turn.unanswered_question)

    def test_new_client_message_keeps_the_flags(self):
        turn = self.turn()
        pipeline.drop_flags_after_keep([NS(text="Позовите человека!"), NS(text=f"{pipeline.RECHECK_PREFIX}. ...]")], turn)
        self.assertTrue(turn.response.needs_human_escalation)
        self.assertEqual(turn.unanswered_question, "Что делать?")


class PastBookingTests(BookingToolBase):
    """Прошедшая запись остаётся в базе со статусом «подтверждена». Она не мешает записаться снова: раньше бот прятал запись
    и предлагал перенос, а перенос не находил будущей записи, и клиент не мог записаться вовсе."""

    async def add_past_booking(self, uid="u1"):
        await repo.get_or_create_user(uid, "telegram")
        start = now_utc() - timedelta(days=21)
        return await repo.create_booking(uid, "Глеб", "", "консультация", start, start + timedelta(hours=1), meeting_format="phone")

    async def test_past_booking_is_not_active(self):
        await self.add_past_booking()
        times, has_active = await llm_engine._active_booking_times("u1")
        self.assertEqual((times, has_active), (set(), False))

    async def test_bookings_note_does_not_report_a_past_booking(self):
        await self.add_past_booking()
        note = await llm_engine._bookings_note("u1", "Хочу записаться на консультацию")
        self.assertNotIn("ЕСТЬ действующая запись", note)
        self.assertIn("НЕТ ДЕЙСТВУЮЩИХ ЗАПИСЕЙ", note)

    async def test_engine_offers_booking_after_a_past_booking(self):
        await self.add_past_booking()
        fake = FakeOpenAI([message(parsed=agent("Во вторник после обеда свободно 14:00 и 14:30."))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            await llm_engine.generate_agent_response("u1", "telegram", "Хочу записаться на консультацию во вторник")
        offered = [tool["name"] for tool in fake.last_kwargs.get("tools", [])]
        self.assertIn("book_appointment", offered)
        self.assertFalse(tools.has_active_booking.get())

    async def test_booking_works_after_a_past_booking(self):
        await self.add_past_booking()
        result = await self.call("book_appointment", {**self.args, "meeting_format": "office"})
        self.assertTrue(result["booked"])

    async def test_own_booking_check_ignores_past_bookings(self):
        past = await self.add_past_booking()
        local = llm_engine.to_business_tz(past.start_at)
        self.assertFalse(await llm_engine._own_booking_at("u1", local.date(), f"{local:%H:%M}"))

    async def test_future_booking_is_still_active(self):
        await repo.get_or_create_user("u1", "telegram")
        await self.call("book_appointment", {**self.args, "meeting_format": "office"})
        _, has_active = await llm_engine._active_booking_times("u1")
        self.assertTrue(has_active)
        self.assertIn("ЕСТЬ действующая запись", await llm_engine._bookings_note("u1", "Когда моя запись?"))


class EscalationDigestTests(DBTestCase):
    """Одна карточка передачи менеджеру на клиента: моменты нумеруются, прежняя карточка заменяется новой."""

    async def test_moments_are_numbered_in_one_card(self):
        from app.core import escalation_digest as esc
        first = await esc.add_moment("e1", "Виза истекает 20 декабря.", "Работаю на складе, виза до 20 декабря")
        self.assertIn("1. ", first)
        self.assertNotIn("2. ", first)
        second = await esc.add_moment("e1", "Клиенту пришёл отказ.", "Мне пришёл отказ, что делать?", "Что делать после отказа?")
        self.assertIn("Моменты, где нужен менеджер: 2", second)
        self.assertLess(second.index("1. "), second.index("Виза истекает"))
        self.assertLess(second.index("2. "), second.index("пришёл отказ."))
        self.assertIn("💬 «Мне пришёл отказ, что делать?»", second)
        self.assertIn("❓ Вопрос без ответа в базе: Что делать после отказа?", second)
        self.assertTrue(second.rstrip().endswith("возьмёте диалог."))

    async def test_keep_marks_and_take_clears(self):
        from app.core import escalation_digest as esc
        await esc.add_moment("e2", "Причина один.")
        await esc.mark_kept("e2")
        card = await esc.add_moment("e2", "Причина два.")
        self.assertIn("🤖 оставлено боту", card.split("\n\n2. ")[0])
        self.assertNotIn("🤖", card.split("\n\n2. ")[1])
        await esc.clear("e2")
        fresh = await esc.add_moment("e2", "Причина три.")
        self.assertIn("Моменты, где нужен менеджер: 1", fresh)
        self.assertNotIn("Причина один", fresh)

    async def test_long_list_fits_a_telegram_card(self):
        from app.core import escalation_digest as esc
        for i in range(12):
            card = await esc.add_moment("e3", f"Причина {i}. " + "Подробно " * 60, "Слова клиента " * 20)
        self.assertLessEqual(len(card), 3300)
        self.assertIn("Причина 11", card)
        self.assertNotIn("Причина 0.", card)

    async def test_new_card_replaces_the_previous_one(self):
        from app.channels.telegram import admin_bot as ab

        class Bot:
            def __init__(self):
                self.sent, self.deleted = [], []

            async def send_message(self, **kwargs):
                self.sent.append(kwargs)
                return NS(message_id=100 + len(self.sent))

            async def delete_message(self, chat_id, message_id):
                self.deleted.append((chat_id, message_id))

        bot = Bot()
        await repo.get_or_create_user("e4", "telegram")
        await ab.deliver_card(bot, "Моменты: 1", "escalation", "e4", None)
        await ab.deliver_card(bot, "Моменты: 2", "escalation", "e4", None)
        self.assertEqual(len(bot.sent), 2)
        self.assertEqual(bot.deleted, [(1, 101)])                  # первая карточка удалена, вторая осталась
        self.assertIn("Оставить боту", str(bot.sent[1]["reply_markup"]))
        await ab.deliver_card(bot, "Другое", "unanswered", "e4", None)   # другие карточки ничего не удаляют
        self.assertEqual(bot.deleted, [(1, 101)])

    async def test_take_clears_and_keep_marks_through_buttons(self):
        from app.channels.telegram import admin_bot as ab
        from app.core import escalation_digest as esc
        await repo.get_or_create_user("e5", "telegram")
        await esc.add_moment("e5", "Причина.")
        with mock.patch.object(ab.hooks, "recheck_after_keep", None), mock.patch.object(ab.hooks, "kick_processing", None), \
                mock.patch.object(ab.hooks, "owner_acted", None):
            await ab.apply_action("keep", "e5")
            self.assertIn("🤖 оставлено боту", await esc.add_moment("e5", "Ещё причина."))
            await ab.apply_action("take", "e5")
        self.assertIn("Моменты, где нужен менеджер: 1", await esc.add_moment("e5", "Новая причина."))


class PinnedPanelRefreshTests(DBTestCase):
    """Закреплённая панель в теме клиента обновляется, а не остаётся с текстом «пока нет данных»."""

    class Bot:
        def __init__(self, edit_error=None):
            self.sent, self.edits, self.pins, self.edit_error = [], [], [], edit_error

        async def send_message(self, **kwargs):
            self.sent.append(kwargs)
            return NS(message_id=500 + len(self.sent))

        async def pin_chat_message(self, **kwargs):
            self.pins.append(kwargs)

        async def edit_message_text(self, **kwargs):
            if self.edit_error:
                raise self.edit_error
            self.edits.append(kwargs)

    async def prepare(self, uid):
        from app.channels.telegram import topics
        await repo.get_or_create_user(uid, "telegram")
        await repo.set_state(topics._k_thread(uid), "77")

    async def test_old_topic_without_known_panel_gets_a_new_pinned_one(self):
        from app.channels.telegram import admin_bot as ab
        await self.prepare("p1")
        bot = self.Bot()
        await ab.refresh_client_panel(bot, "p1")
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.sent[0]["message_thread_id"], 77)
        self.assertEqual(len(bot.pins), 1)
        self.assertEqual(await repo.get_state(ab.panel_key("p1")), "501")

    async def test_known_panel_is_edited_with_fresh_data(self):
        from app.channels.telegram import admin_bot as ab
        await self.prepare("p2")
        await repo.set_state(ab.panel_key("p2"), "42")
        bot = self.Bot()
        await ab.refresh_client_panel(bot, "p2")
        self.assertEqual(bot.sent, [])
        self.assertEqual(bot.edits[0]["message_id"], 42)

    async def test_not_modified_is_quiet_and_deleted_panel_is_replaced(self):
        from aiogram.exceptions import TelegramBadRequest
        from app.channels.telegram import admin_bot as ab
        await self.prepare("p3")
        await repo.set_state(ab.panel_key("p3"), "42")
        same = self.Bot(edit_error=TelegramBadRequest(method=mock.Mock(), message="Bad Request: message is not modified"))
        await ab.refresh_client_panel(same, "p3")
        self.assertEqual(same.sent, [])
        gone = self.Bot(edit_error=TelegramBadRequest(method=mock.Mock(), message="Bad Request: message to edit not found"))
        await ab.refresh_client_panel(gone, "p3")
        self.assertEqual(len(gone.sent), 1)

    async def test_refreshes_are_merged(self):
        from app.channels.telegram import admin_bot as ab
        calls = []

        async def fake_refresh(bot, uid):
            calls.append(uid)

        with mock.patch.object(ab, "refresh_client_panel", fake_refresh), mock.patch.object(ab, "PANEL_REFRESH_DELAY_SEC", 0.05):
            for _ in range(5):
                ab.schedule_panel_refresh(object(), "p4")
            await __import__("asyncio").sleep(0.2)
        self.assertEqual(calls, ["p4"])


class PromptCacheKeyTests(DBTestCase):
    """Ключ кэша подсказки один для всех клиентов (общее начало подсказки) и меняется вместе с инструкциями или прайсом."""

    async def ask(self, uid, text):
        fake = FakeOpenAI([message(parsed=agent("Мы работаем с 2019 года."))])
        await repo.get_or_create_user(uid, "telegram")
        with mock.patch.object(llm_engine, "openai_client", fake):
            await llm_engine.generate_agent_response(uid, "telegram", text)
        return fake.last_kwargs["prompt_cache_key"]

    async def test_same_key_for_different_clients(self):
        first = await self.ask("c1", "Сколько лет вы работаете?")
        second = await self.ask("c2", "Где вы находитесь?")
        self.assertTrue(first.startswith("agency-"))
        self.assertEqual(first, second)

    def test_key_changes_with_the_static_part(self):
        from app.core.prompts import build_system_prompt
        key = lambda services: llm_engine.prompt_cache_key([{"role": "system", "content": build_system_prompt(services, "А", None, {}, "", "сейчас")}])
        self.assertNotEqual(key("прайс 1"), key("прайс 2"))


class CacheBreakpointTests(DBTestCase):
    """Точка кэша стоит ровно в конце общей части подсказки: досье и сводка клиента идут после неё."""

    def test_system_prompt_is_split_at_the_dossier(self):
        from app.core.prompts import DOSSIER_MARKER, build_system_prompt
        system = build_system_prompt("прайс", "Анна", None, {"city": "Познань"}, "сводка", "сейчас")
        items = llm_engine._response_input([{"role": "system", "content": system}, {"role": "user", "content": "Привет"}])
        static, dynamic = items[0]["content"]
        self.assertEqual(static["prompt_cache_breakpoint"], {"mode": "explicit", "ttl": "12h"})
        self.assertNotIn("Анна", static["text"])
        self.assertTrue(dynamic["text"].startswith(DOSSIER_MARKER))
        self.assertIn("Анна", dynamic["text"])
        self.assertEqual(static["text"] + dynamic["text"], system)       # текст подсказки не изменился
        self.assertEqual(items[1], {"role": "user", "content": "Привет"})

    def test_other_system_messages_stay_plain(self):
        items = llm_engine._response_input([{"role": "system", "content": "Короткая подсказка"}])
        self.assertEqual(items[0]["content"], "Короткая подсказка")
