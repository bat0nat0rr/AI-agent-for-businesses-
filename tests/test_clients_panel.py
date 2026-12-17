from types import SimpleNamespace as NS
from unittest import mock

from aiogram.types import ReplyKeyboardMarkup

from app.channels.telegram import admin_bot as ab
from app.channels.telegram import admin_views as views
from app.config import settings
from app.core.client_profile import business_label, client_description, client_title, find_crm_row
from app.db import repository as r
from tests.support import DBTestCase
from tests.test_admin_bot import ADMIN, FakeCallback


def actions(keyboard) -> list[str]:
    return [b.callback_data.split(":")[0] for row in keyboard.inline_keyboard for b in row]


class ProfileTests(DBTestCase):
    def user(self, **kw):
        base = dict(external_id="777", name=None, phone=None, verified_phone=None, verification_requested_phone=None, dossier={})
        base.update(kw)
        return NS(**base)

    def test_business_labels(self):
        sole = find_crm_row(self.user(phone="+48557111222"))       # ЧП «Bondar Auto» в CRM
        company = find_crm_row(self.user(phone="+48558345678"))    # физлицо
        self.assertEqual(business_label(self.user(), sole), "ЧП «Bondar Auto»")
        self.assertEqual(business_label(self.user(), company), "")
        self.assertEqual(business_label(self.user(dossier={"company": "Trans Sp. z o.o."}), None), "«Trans Sp. z o.o.»")

    def test_title_does_not_reveal_crm_name_before_verification(self):
        row = find_crm_row(self.user(phone="+48557111222"))
        unverified = self.user(phone="+48557111222")
        self.assertEqual(client_title(unverified, row), "Клиент 777 · ЧП «Bondar Auto»")
        verified = self.user(phone="+48557111222", verified_phone="557111222")
        self.assertEqual(client_title(verified, row), "Дмитрий Бондарь · ЧП «Bondar Auto»")
        self.assertEqual(client_title(self.user(name="Анна"), None), "Анна")

    def test_description_combines_crm_and_dossier(self):
        user = self.user(phone="+48555100200", dossier={"city": "Познань", "important_details": "виза до мая"})
        text = client_description(user, find_crm_row(user))
        for part in ("Карта побыту по учёбе", "Этап:", "Город: Познань", "виза до мая"):
            self.assertIn(part, text)
        self.assertIn("ещё не рассказал", client_description(self.user(), None))


class ClientListTests(DBTestCase):
    async def make_clients(self, count):
        for i in range(count):
            await r.get_or_create_user(f"c{i:02d}", "telegram")

    async def test_pages_of_configured_size_with_navigation(self):
        await self.make_clients(11)
        with mock.patch.object(settings, "CLIENTS_PAGE_SIZE", 5):
            text, keyboard = await views.render_client_list(0)
            self.assertIn("всего 11", text)
            self.assertEqual(len(keyboard.inline_keyboard), 5 + 1)               # 5 клиентов + строка навигации
            self.assertEqual([b.callback_data for b in keyboard.inline_keyboard[-1]], ["noop", "list:1"])

            _, keyboard = await views.render_client_list(1)
            self.assertEqual([b.callback_data for b in keyboard.inline_keyboard[-1]], ["list:0", "noop", "list:2"])

            _, keyboard = await views.render_client_list(2)
            self.assertEqual(len(keyboard.inline_keyboard), 1 + 1)               # на последней странице один клиент
            self.assertEqual([b.callback_data for b in keyboard.inline_keyboard[-1]], ["list:1", "noop"])

            _, keyboard = await views.render_client_list(99)                       # страница вне диапазона -> последняя
            self.assertEqual(len(keyboard.inline_keyboard), 2)

    async def test_recently_active_clients_come_first(self):
        await self.make_clients(3)
        await r.commit_turn("c01", "привет", "здравствуйте", [], {})              # c01 писал последним
        ids = await r.list_client_ids()
        self.assertEqual(ids[0], "c01")

    async def test_empty_list(self):
        text, keyboard = await views.render_client_list(0)
        self.assertIn("пока нет", text)
        self.assertEqual(keyboard.inline_keyboard, [])

    async def test_button_labels_show_state_and_business(self):
        await r.get_or_create_user("t1", "telegram")
        await r.update_user_memory("t1", name="Дмитрий", phone="+48557111222")
        await r.pause_bot("t1", 24)
        _, keyboard = await views.render_client_list(0)
        label = keyboard.inline_keyboard[0][0].text
        self.assertIn("⏸", label)
        self.assertIn("Дмитрий", label)
        self.assertIn("ЧП", label)
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, "open:t1")


class ClientPanelTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await r.get_or_create_user("k1", "telegram")
        await r.update_user_memory("k1", name="Александр", phone="+48 555 100 200")

    async def test_panel_shows_description_status_and_last_five_messages_escaped(self):
        for i in range(4):
            await r.commit_turn("k1", f"вопрос {i} <b>&</b>", f"ответ {i}", [], {})
        text, keyboard = await views.render_client_panel("k1")
        self.assertIn("Александр", text)
        self.assertIn("🟢 бот отвечает", text)
        self.assertIn("не подтверждена", text)
        self.assertIn("&lt;b&gt;&amp;&lt;/b&gt;", text)                            # чужой текст экранирован
        self.assertNotIn("<b>&</b>", text)
        self.assertEqual(text.count("Клиент · ") + text.count("Бот/Вы · "), 5)       # ровно 5 последних реплик
        self.assertNotIn("вопрос 0", text)                                          # старее пятой с конца не показываем
        for row in keyboard.inline_keyboard:
            for b in row:
                self.assertLessEqual(len(b.callback_data.encode()), 64)

    async def test_buttons_follow_pause_state(self):
        _, keyboard = await views.render_client_panel("k1")
        self.assertEqual(actions(keyboard)[:3], ["ptake", "pperm", "pbonus"])

        await r.pause_bot("k1", 24)
        _, keyboard = await views.render_client_panel("k1")
        self.assertEqual(actions(keyboard)[:4], ["pres", "pext", "pperm", "pbonus"])

        await r.pause_bot("k1", None)
        text, keyboard = await views.render_client_panel("k1")
        self.assertIn("отключён до ручного включения", text)
        self.assertEqual(actions(keyboard)[:2], ["pres", "pbonus"])                 # бессрочную паузу продлевать нечего

    async def test_unknown_client(self):
        text, keyboard = await views.render_client_panel("nope")
        self.assertEqual(text, "Клиент не найден.")
        self.assertIsNone(keyboard)

    async def test_verification_decision_can_be_changed_with_buttons(self):
        callback = FakeCallback(ADMIN, "open:k1")
        await ab.on_callback(callback)
        self.assertIn("pvyes", actions(callback.edits[-1][1]))                      # номер из CRM найден, можно подтвердить

        callback = FakeCallback(ADMIN, "pvyes:k1:555100200")
        await ab.on_callback(callback)
        self.assertEqual((await r.get_user("k1")).verified_phone, "555100200")
        text, keyboard = callback.edits[-1]
        self.assertIn("✅ подтверждена", text)
        self.assertIn("pvrev", actions(keyboard))                                    # теперь предлагается снять подтверждение

        callback = FakeCallback(ADMIN, "pvrev:k1")                                   # админ передумал
        await ab.on_callback(callback)
        self.assertIsNone((await r.get_user("k1")).verified_phone)
        self.assertIn("pvyes", actions(callback.edits[-1][1]))

    async def test_panel_buttons_apply_action_and_redraw_panel(self):
        callback = FakeCallback(ADMIN, "ptake:k1")
        await ab.on_callback(callback)
        self.assertTrue(r.is_pause_active(await r.get_user("k1")))
        text, keyboard = callback.edits[-1]
        self.assertIn("⏸ бот на паузе", text)
        self.assertIn("pext", actions(keyboard))

        await ab.on_callback(FakeCallback(ADMIN, "pbonus:k1"))
        self.assertEqual((await r.get_user("k1")).bonus_daily_limit, settings.BONUS_DAILY_LIMIT_STEP)

        callback = FakeCallback(ADMIN, "pres:k1")
        await ab.on_callback(callback)
        self.assertFalse(r.is_pause_active(await r.get_user("k1")))
        self.assertIn("🟢 бот отвечает", callback.edits[-1][0])

    async def test_navigation_callbacks_and_stranger_protection(self):
        callback = FakeCallback(ADMIN, "list:0")
        await ab.on_callback(callback)
        self.assertIn("Клиенты", callback.edits[-1][0])

        callback = FakeCallback(ADMIN, "noop")
        await ab.on_callback(callback)
        self.assertEqual(callback.answered, 1)

        stranger = FakeCallback(999, "ptake:k1")
        await ab.on_callback(stranger)
        self.assertFalse(r.is_pause_active(await r.get_user("k1")))
        self.assertEqual(stranger.edits, [])

    async def test_clients_command_and_start_keyboard(self):
        replies = []

        class Msg:
            def __init__(self, user_id):
                self.from_user = NS(id=user_id)

            async def answer(self, text, **kwargs):
                replies.append((text, kwargs))

        await ab.cmd_clients(Msg(999))
        self.assertEqual(replies, [])                                                # посторонним не отвечаем
        await ab.cmd_clients(Msg(ADMIN))
        self.assertIn("Клиенты", replies[0][0])

        await ab.cmd_start(Msg(ADMIN))
        markup = replies[1][1]["reply_markup"]
        self.assertIsInstance(markup, ReplyKeyboardMarkup)
        self.assertEqual(markup.keyboard[0][0].text, views.CLIENTS_BUTTON)
