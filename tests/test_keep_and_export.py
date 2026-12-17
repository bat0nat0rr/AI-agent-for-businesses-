from types import SimpleNamespace as NS

from app.channels.telegram import admin_bot as ab
from app.core import report
from app.db import repository as r
from tests.support import DBTestCase
from tests.test_admin_bot import ADMIN, FakeCallback


class KeepForBotTests(DBTestCase):
    async def test_leave_it_to_the_bot_lifts_the_pause_from_an_escalation(self):
        await r.get_or_create_user("k1", "telegram")
        await r.pause_bot("k1", 0.1)                                        # пауза, которую поставила эскалация
        kicked = []

        async def kick(uid):
            kicked.append(uid)

        old = ab.hooks.kick_processing
        ab.hooks.kick_processing = kick
        self.addCleanup(setattr, ab.hooks, "kick_processing", old)
        status, keyboard = await ab.apply_action("keep", "k1")
        self.assertIn("отвечает", status)
        self.assertIsNone(keyboard)
        self.assertFalse(r.is_pause_active(await r.get_user("k1")))         # бот снова отвечает
        self.assertEqual(kicked, ["k1"])                                    # и сразу разбирает накопленное


class ReminderCardTests(DBTestCase):
    def test_reminder_has_a_button_to_return_the_bot_right_now(self):
        keyboard = ab.build_keyboard("pause_reminder", "k1")
        self.assertIn("res:k1", [b.callback_data for row in keyboard.inline_keyboard for b in row])


class ExportButtonTests(DBTestCase):
    async def test_report_has_both_buttons_and_an_explanation_of_the_difference(self):
        data = await report.build_report()
        text = report.format_report(data)
        self.assertIn("/export", text)
        self.assertIn("/report", text)
        self.assertIn("без телефонов", text)
        self.assertIn("ВСЕМИ данными", text)

    async def test_export_button_sends_the_zip(self):
        sent = []

        async def answer_document(document, **kwargs):
            sent.append(document.filename)

        callback = FakeCallback(ADMIN, "rpexport")
        callback.message.answer_document = answer_document
        await ab.on_callback(callback)
        self.assertEqual(sent, ["export.zip"])

    async def test_strangers_cannot_press_it(self):
        sent = []
        callback = FakeCallback(999, "rpexport")
        callback.message.answer_document = lambda *a, **k: sent.append(1)
        await ab.on_callback(callback)
        self.assertEqual(sent, [])
