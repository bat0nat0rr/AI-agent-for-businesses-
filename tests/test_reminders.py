from unittest import mock

from app.channels.telegram import admin_bot as ab
from app.channels.telegram import maintenance
from app.db import repository as r
from tests.support import DBTestCase


class PauseReminderTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await r.get_or_create_user("m1", "telegram")

    async def test_three_hour_then_one_hour_reminder_each_sent_once(self):
        await r.pause_bot("m1", 2.5)                      # до конца 2.5 часа: актуально напоминание "за 3 часа"
        self.assertEqual([(u, h, st) for u, h, st, _ in await r.get_due_pause_reminders()], [("m1", 3, 1)])
        await r.mark_pause_reminder("m1", 1)
        self.assertEqual(await r.get_due_pause_reminders(), [])

        await r.pause_bot("m1", 0.9)                      # потом "за 1 час"
        await r.mark_pause_reminder("m1", 1)              # (pause_bot сбросил этап, имитируем уже отправленное за 3 часа)
        self.assertEqual([(u, h, st) for u, h, st, _ in await r.get_due_pause_reminders()], [("m1", 1, 2)])
        await r.mark_pause_reminder("m1", 2)
        self.assertEqual(await r.get_due_pause_reminders(), [])

    async def test_short_pause_sends_only_the_actual_reminder(self):
        await r.pause_bot("m1", 0.5)                      # короткая пауза: напоминание "за 3 часа" пропускаем
        due = await r.get_due_pause_reminders()
        self.assertEqual([(h, st) for _, h, st, _ in due], [(1, 2)])

    async def test_far_pause_permanent_pause_and_expired_pause_have_no_reminders(self):
        await r.pause_bot("m1", 24)
        self.assertEqual(await r.get_due_pause_reminders(), [])
        await r.pause_bot("m1", None)
        self.assertEqual(await r.get_due_pause_reminders(), [])
        await r.pause_bot("m1", -1)
        self.assertEqual(await r.get_due_pause_reminders(), [])  # о концах паузы сообщает expire_pauses

    async def test_extending_pause_resets_reminders(self):
        await r.pause_bot("m1", 0.5)
        await r.mark_pause_reminder("m1", 2)
        self.assertEqual(await r.get_due_pause_reminders(), [])
        await r.extend_pause("m1", 2.0)                   # конец через 2.5 часа: снова актуально напоминание за 3 часа
        self.assertEqual([(h, st) for _, h, st, _ in await r.get_due_pause_reminders()], [(3, 1)])

    async def test_stage_is_marked_only_after_successful_delivery(self):
        await r.pause_bot("m1", 2.5)
        delivered = []

        async def notify(text, *, kind="info", user_external_id=None, extra=None):
            delivered.append(kind)
            return len(delivered) > 1                     # первая попытка не доставлена, вторая доставлена

        with mock.patch.object(maintenance, "notify_owner", notify):
            await maintenance.send_pause_reminders()
            self.assertEqual(len(await r.get_due_pause_reminders()), 1)  # не доставлено -> повторим на следующей проверке
            await maintenance.send_pause_reminders()
            self.assertEqual(await r.get_due_pause_reminders(), [])
            await maintenance.send_pause_reminders()
            self.assertEqual(delivered, ["pause_reminder", "pause_reminder"])  # после доставки больше не напоминаем

    def test_reminder_card_has_extend_and_leave_buttons(self):
        keyboard = ab.build_keyboard("pause_reminder", "m1")
        self.assertEqual([b.callback_data.split(":")[0] for row in keyboard.inline_keyboard for b in row], ["ext", "asis", "res"])

    async def test_leave_as_is_changes_nothing(self):
        until = await r.pause_bot("m1", 2.5)
        status, keyboard = await ab.apply_action("asis", "m1")
        self.assertIn("как есть", status)
        self.assertIsNone(keyboard)
        self.assertEqual((await r.get_user("m1")).pause_until.replace(tzinfo=None), until.replace(tzinfo=None))
