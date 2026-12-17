import re
from types import SimpleNamespace as NS

from aiogram.types import ReplyKeyboardMarkup

from app.channels.telegram import admin_bot as ab
from app.channels.telegram import admin_views as views
from app.core.client_profile import format_facts
from app.db import repository as r
from tests.support import DBTestCase
from tests.test_admin_bot import ADMIN


class Msg:
    def __init__(self, user_id=ADMIN):
        self.from_user = NS(id=user_id)
        self.replies: list[tuple[str, dict]] = []

    async def answer(self, text, **kwargs):
        self.replies.append((text, kwargs))


class CardTextTests(DBTestCase):
    def test_client_line_is_not_duplicated_and_has_id(self):
        card = ab.format_card("error", "Причина", NS(name=None, phone=None), "418340695")
        self.assertEqual(card.lower().count("клиент"), card.lower().count("клиент:"))  # слово «клиент» только в метке строки
        self.assertIn("Клиент: <a", card)
        self.assertIn("без имени</a> · id 418340695", card)

        named = ab.format_card("hot_lead", "x", NS(name="Анна", phone="+48 555 100 200"), "5")
        self.assertIn(">Анна</a> · id 5 · +48 555 100 200", named)

    def test_facts_are_a_readable_list_not_a_python_dict(self):
        text = format_facts({"target_service": "Карта побыту по бизнесу", "city": "Познань", "previous_phones": ["1"]})
        self.assertEqual(text, "• Услуга: Карта побыту по бизнесу\n• Город: Познань")
        for symbol in ("{", "}", "'"):
            self.assertNotIn(symbol, text)
        self.assertIn("пока нет", format_facts({}))


class MenuTests(DBTestCase):
    def test_help_lists_every_command_with_description(self):
        text = ab.help_text()
        for command, description in ab.BOT_COMMANDS:
            self.assertIn(f"/{command} — ", text)
        self.assertIn("/help", text)

    def test_commands_are_valid_for_telegram_menu(self):
        for command, description in ab.BOT_COMMANDS:
            self.assertRegex(command, r"^[a-z0-9_]{1,32}$")
            self.assertTrue(1 <= len(description) <= 256)

    def test_keyboard_has_a_button_for_every_view(self):
        labels = [b.text for row in ab.main_keyboard().keyboard for b in row]
        self.assertEqual(labels, [views.CLIENTS_BUTTON, ab.BUTTON_PAUSED, ab.BUTTON_STATUS, ab.BUTTON_HELP, ab.BUTTON_MODE, ab.BUTTON_BOOKINGS, ab.BUTTON_REPORT])

    async def test_start_and_help_show_commands_and_keyboard(self):
        for handler in (ab.cmd_start, ab.cmd_help):
            message = Msg()
            await handler(message)
            text, kwargs = message.replies[0]
            self.assertIn("/clients", text)
            self.assertIsInstance(kwargs["reply_markup"], ReplyKeyboardMarkup)
        stranger = Msg(999)
        await ab.cmd_help(stranger)
        self.assertEqual(stranger.replies, [])

    async def test_setup_menu_registers_commands_for_admin_chat_only(self):
        calls = {}

        class Bot:
            async def set_my_commands(self, commands, scope=None):
                calls["commands"], calls["scope"] = commands, scope

            async def set_chat_menu_button(self, chat_id, menu_button):
                calls["menu"] = (chat_id, menu_button)

        await ab.setup_menu(Bot())
        self.assertEqual([c.command for c in calls["commands"]], [c for c, _ in ab.BOT_COMMANDS])
        self.assertEqual(calls["scope"].chat_id, ADMIN)           # меню видно только владельцу
        self.assertEqual(calls["menu"][0], ADMIN)

    async def test_setup_menu_failure_does_not_stop_the_bot(self):
        class Broken:
            async def set_my_commands(self, *a, **k):
                raise RuntimeError("нет сети")

        await ab.setup_menu(Broken())  # исключение не пробрасывается

    async def test_paused_list_has_buttons_to_open_each_client(self):
        await r.get_or_create_user("z1", "telegram")
        await r.get_or_create_user("z2", "telegram")
        await r.pause_bot("z1", 24)
        await r.pause_bot("z2", None)
        message = Msg()
        await ab.cmd_paused(message)
        text, kwargs = message.replies[0]
        self.assertIn("бессрочно", text)
        buttons = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(buttons, ["open:z1", "open:z2"])

    async def test_status_button_works_like_command(self):
        message = Msg()
        await ab.cmd_status(message)
        self.assertIn("Клиентов в базе", message.replies[0][0])
