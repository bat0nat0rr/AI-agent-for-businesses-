from types import SimpleNamespace as NS
from unittest import mock

from pydantic import SecretStr

from app.channels.telegram import admin_bot as ab
from app.config import settings
from app.core import notifications
from app.core.timeutils import now_utc
from app.db import repository as r
from tests.support import DBTestCase


class FakeBot:
    def __init__(self):
        self.messages: list[dict] = []

    async def send_message(self, **kwargs):
        self.messages.append(kwargs)


class FakeCallback:
    def __init__(self, user_id, data, body="карточка"):
        self.from_user = NS(id=user_id)
        self.data = data
        self.answered = 0
        self.edits: list[tuple[str, object]] = []

        async def edit_text(text, reply_markup=None):
            self.edits.append((text, reply_markup))

        self.message = NS(html_text=body, text=body, edit_text=edit_text)

    async def answer(self, *args, **kwargs):
        self.answered += 1


class FakeMessage:
    def __init__(self, user_id):
        self.from_user = NS(id=user_id)
        self.replies: list[str] = []

    async def answer(self, text, **kwargs):
        self.replies.append(text)


ADMIN = 1  # ADMIN_TELEGRAM_ID в тестах (tests/__init__.py)


class KeyboardAndCardTests(DBTestCase):
    def test_admin_check(self):
        self.assertTrue(ab.is_admin(ADMIN))
        self.assertFalse(ab.is_admin(2))
        self.assertFalse(ab.is_admin(None))

    def test_callback_data_fits_telegram_limit(self):
        uid = "9" * 12
        for kind in ab.KIND_TITLES:
            keyboard = ab.build_keyboard(kind, uid, {"phone": "555100200"})
            for row in (keyboard.inline_keyboard if keyboard else []):
                for button in row:
                    self.assertLessEqual(len(button.callback_data.encode()), 64, (kind, button.callback_data))

    def test_keyboards_per_kind(self):
        def actions(kind, extra=None):
            keyboard = ab.build_keyboard(kind, "7", extra)
            return [b.callback_data.split(":")[0] for row in keyboard.inline_keyboard for b in row] if keyboard else []

        self.assertEqual(actions("escalation"), ["take", "keep"])
        self.assertEqual(actions("rate_limit"), ["bonus", "take"])
        self.assertEqual(actions("stale"), ["reply", "ign"])
        self.assertEqual(actions("verification", {"phone": "555100200"}), ["vyes", "vno"])
        self.assertEqual(actions("takeover"), ["ext", "perm", "res"])      # продлить / навсегда / вернуть боту
        self.assertEqual(actions("pause_expired"), ["ext", "perm"])
        self.assertEqual(actions("error"), [])
        self.assertIsNone(ab.build_keyboard("hot_lead", None))

    def test_card_escapes_html_and_links_to_client(self):
        user = NS(name="<b>Анна</b>", phone="+48 555 100 200")
        card = ab.format_card("hot_lead", "Бюджет <script> & визы", user, "123")
        self.assertIn("&lt;b&gt;Анна&lt;/b&gt;", card)
        self.assertIn("&lt;script&gt; &amp; визы", card)
        self.assertIn('tg://user?id=123', card)
        self.assertNotIn("<script>", card)


    def test_long_card_is_cut_before_escaping_and_fits_limit(self):
        card = ab.format_card("error", "&" * 10000, None, None)
        self.assertLessEqual(len(card), 4096)
        self.assertNotRegex(card, r"&(?!amp;)")  # ни одна сущность не разрезана посередине

    def test_admin_bot_construction_needs_a_valid_token_format(self):
        # aiogram проверяет формат токена уже при создании Bot; main.py обязан пережить это исключение
        with mock.patch.object(settings, "TELEGRAM_BOT_TOKEN", SecretStr("broken")):
            with self.assertRaises(Exception):
                ab.build_admin_bot()
        with mock.patch.object(settings, "TELEGRAM_BOT_TOKEN", SecretStr("123456789:" + "A" * 35)):
            bot, dispatcher = ab.build_admin_bot()
            self.addCleanup(notifications.set_owner_sender, None)
            self.assertIsNotNone(bot)


class ActionTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await r.get_or_create_user("a1", "telegram")
        self.kicked: list[str] = []

        async def kick(uid):
            self.kicked.append(uid)

        patcher = mock.patch.object(ab.hooks, "kick_processing", kick)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_take_then_extend_then_permanent_then_resume(self):
        status, keyboard = await ab.apply_action("take", "a1")
        self.assertIn("пауз", status)
        self.assertTrue(r.is_pause_active(await r.get_user("a1")))
        self.assertEqual(len(keyboard.inline_keyboard[0]), 2)

        first_end = (await r.get_user("a1")).pause_until
        await ab.apply_action("ext", "a1")
        self.assertGreater((await r.get_user("a1")).pause_until, first_end)

        status, keyboard = await ab.apply_action("perm", "a1")
        self.assertIsNone((await r.get_user("a1")).pause_until)
        self.assertTrue(r.is_pause_active(await r.get_user("a1")))
        self.assertEqual([b.callback_data for row in keyboard.inline_keyboard for b in row], ["res:a1"])

        status, _ = await ab.apply_action("ext", "a1")
        self.assertIn("бессрочная", status)  # бессрочную паузу продлевать нельзя

        await ab.apply_action("res", "a1")
        self.assertFalse(r.is_pause_active(await r.get_user("a1")))
        self.assertEqual(self.kicked, ["a1"])

    async def test_bonus_raises_daily_limit(self):
        await ab.apply_action("bonus", "a1")
        user = await r.get_user("a1")
        self.assertEqual(user.bonus_daily_limit, settings.BONUS_DAILY_LIMIT_STEP)

    async def test_reply_requeues_stale_text_or_explains(self):
        status, _ = await ab.apply_action("reply", "a1")
        self.assertIn("не сохранился", status)
        self.assertEqual(self.kicked, [])
        await r.add_inbox_message("a1", 1, 1, "старый вопрос", now_utc(), status="stale")
        status, _ = await ab.apply_action("reply", "a1")
        self.assertEqual(self.kicked, ["a1"])
        self.assertEqual(len(await r.get_pending_inbox("a1")), 1)

    async def test_verification_buttons(self):
        await ab.apply_action("vno", "a1")
        self.assertIsNone((await r.get_user("a1")).verified_phone)
        await ab.apply_action("vyes", "a1", "555100200")
        self.assertEqual((await r.get_user("a1")).verified_phone, "555100200")


class HandlerTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await r.get_or_create_user("h1", "telegram")

    async def test_callback_from_stranger_is_ignored(self):
        callback = FakeCallback(user_id=999, data="take:h1")
        await ab.on_callback(callback)
        self.assertFalse(r.is_pause_active(await r.get_user("h1")))
        self.assertEqual(callback.edits, [])

    async def test_callback_from_admin_applies_action_and_edits_card(self):
        callback = FakeCallback(user_id=ADMIN, data="take:h1")
        await ab.on_callback(callback)
        self.assertTrue(r.is_pause_active(await r.get_user("h1")))
        self.assertEqual(callback.answered, 1)
        self.assertIn("карточка", callback.edits[0][0])

    async def test_commands_are_admin_only(self):
        stranger, admin = FakeMessage(999), FakeMessage(ADMIN)
        await ab.cmd_status(stranger)
        await ab.cmd_paused(stranger)
        self.assertEqual(stranger.replies, [])

        await ab.cmd_status(admin)
        self.assertIn("Клиентов в базе: 1", admin.replies[0])
        await ab.cmd_paused(admin)
        self.assertIn("нет клиентов на паузе", admin.replies[1])
        await r.pause_bot("h1", None)
        await ab.cmd_paused(admin)
        self.assertIn("бессрочно", admin.replies[2])
        await ab.cmd_resume(admin, NS(args="h1"))
        self.assertFalse(r.is_pause_active(await r.get_user("h1")))
        await ab.cmd_resume(admin, NS(args=""))
        self.assertIn("Укажите ID", admin.replies[-1])


class DeliveryTests(DBTestCase):
    async def test_notify_owner_delivers_card_with_keyboard_to_admin(self):
        bot = FakeBot()

        async def send(text, kind, uid, extra):
            await ab.deliver_card(bot, text, kind, uid, extra)

        notifications.set_owner_sender(send)
        self.addCleanup(notifications.set_owner_sender, None)
        await r.get_or_create_user("d1", "telegram")
        await notifications.notify_owner("Нужен менеджер", kind="escalation", user_external_id="d1")
        message = bot.messages[0]
        self.assertEqual(message["chat_id"], ADMIN)
        self.assertIn("Нужен менеджер", message["text"])
        self.assertIsNotNone(message["reply_markup"])

    async def test_delivery_failure_never_breaks_caller(self):
        async def broken(text, kind, uid, extra):
            raise RuntimeError("telegram недоступен")

        notifications.set_owner_sender(broken)
        self.addCleanup(notifications.set_owner_sender, None)
        with self.assertLogs("owner_notifications", level="ERROR"):
            await notifications.notify_owner("x", kind="error")  # не должно бросать исключение
