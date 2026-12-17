from types import SimpleNamespace as NS
from unittest import mock

from app.channels.telegram import admin_bot as ab
from app.core import reply_mode
from app.db import repository as r
from tests.support import DBTestCase
from tests.test_admin_bot import ADMIN, FakeCallback


class ChatDraftAdminTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.old_hooks = (ab.hooks.send_chat_draft, ab.hooks.close_chat_draft)
        self.sent: list[int] = []
        self.closed: list[int] = []

        async def send(draft_id):
            self.sent.append(draft_id)
            return "🚀 Ответ отправлен клиенту."

        async def close(draft_id):
            self.closed.append(draft_id)
            return "✍️ Ответьте клиенту сами."

        ab.hooks.send_chat_draft, ab.hooks.close_chat_draft = send, close
        self.addCleanup(lambda: setattr(ab.hooks, "send_chat_draft", self.old_hooks[0]))
        self.addCleanup(lambda: setattr(ab.hooks, "close_chat_draft", self.old_hooks[1]))
        await r.get_or_create_user("501", "telegram")
        self.draft = await r.create_chat_draft("501", "telegram", "c|501", "Сколько стоит?", "От 1200 PLN.", [1], {})

    def test_card_has_three_buttons_with_draft_id(self):
        keyboard = ab.build_keyboard("chat_draft", "501", {"draft_id": 5})
        data = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertEqual(data, ["csend:5", "cedit:5", "cman:5"])
        self.assertIsNone(ab.build_keyboard("chat_draft", "501", {}))

    async def test_send_button_calls_hook_and_removes_buttons(self):
        callback = FakeCallback(ADMIN, f"csend:{self.draft.id}")
        await ab.on_callback(callback)
        self.assertEqual(self.sent, [self.draft.id])
        self.assertIn("отправлен", callback.edits[-1][0])
        self.assertIsNone(callback.edits[-1][1])

    async def test_failed_send_keeps_buttons(self):
        async def fail(draft_id):
            return "❌ Не удалось отправить ответ. Черновик сохранён, попробуйте ещё раз."

        ab.hooks.send_chat_draft = fail
        callback = FakeCallback(ADMIN, f"csend:{self.draft.id}")
        await ab.on_callback(callback)
        self.assertIsNotNone(callback.edits[-1][1])

    async def test_manual_button_closes_draft(self):
        callback = FakeCallback(ADMIN, f"cman:{self.draft.id}")
        await ab.on_callback(callback)
        self.assertEqual(self.closed, [self.draft.id])
        self.assertIn("сами", callback.edits[-1][0])

    async def test_strangers_cannot_press_buttons(self):
        callback = FakeCallback(999, f"csend:{self.draft.id}")
        await ab.on_callback(callback)
        self.assertEqual(self.sent, [])

    async def test_edit_shows_current_text_and_reply_replaces_it(self):
        callback = FakeCallback(ADMIN, f"cedit:{self.draft.id}")
        prompts = []

        async def answer(text, **kwargs):
            prompts.append(text)
            return NS(message_id=888)

        callback.message.answer = answer
        await ab.on_callback(callback)
        self.assertIn("ОТВЕТОМ", prompts[0])
        self.assertIn("От 1200 PLN.", prompts[0])               # текущий текст приходит владельцу, писать заново не нужно
        self.assertEqual((await r.get_chat_draft(self.draft.id)).edit_prompt_message_id, 888)

        cards = []

        class Bot:
            async def send_message(self, **kwargs):
                cards.append(kwargs)

        class Reply:
            from_user = NS(id=ADMIN)
            text = "  От 1200 PLN, рассрочка есть.  "
            reply_to_message = NS(message_id=888)
            bot = Bot()

            def __init__(self):
                self.answers = []

            async def answer(self, text, **kwargs):
                self.answers.append(text)

        reply = Reply()
        await ab.on_edit_reply(reply)
        self.assertEqual((await r.get_chat_draft(self.draft.id)).draft_text, "От 1200 PLN, рассрочка есть.")
        self.assertIn("обновлён", reply.answers[0])
        self.assertIn("рассрочка есть", cards[0]["text"])      # обновлённая карточка с кнопками
        self.assertIsNotNone(cards[0]["reply_markup"])

    async def test_edit_of_already_handled_draft_is_refused(self):
        await r.update_chat_draft(self.draft.id, status="sent")
        callback = FakeCallback(ADMIN, f"cedit:{self.draft.id}")
        prompts = []

        async def answer(text, **kwargs):
            prompts.append(text)

        callback.message.answer = answer
        await ab.on_callback(callback)
        self.assertIn("уже обработан", prompts[0])


class ModeSwitchTests(DBTestCase):
    async def test_mode_command_shows_current_and_buttons(self):
        message = NS(from_user=NS(id=ADMIN), replies=[])

        async def answer(text, **kwargs):
            message.replies.append((text, kwargs))

        message.answer = answer
        await ab.cmd_mode(message)
        text, kwargs = message.replies[0]
        self.assertIn("Автономный", text)
        labels = [button.text for row in kwargs["reply_markup"].inline_keyboard for button in row]
        self.assertEqual(labels, ["✅ Автономный", "Полуавтономный", "Черновики"])
        self.assertIn("пн–пт 09:00–17:00", text)

    async def test_button_switches_mode_and_remembers_it(self):
        callback = FakeCallback(ADMIN, "mode:draft")
        await ab.on_callback(callback)
        self.assertEqual(await reply_mode.get_reply_mode(), "draft")
        labels = [button.text for row in callback.edits[-1][1].inline_keyboard for button in row]
        self.assertEqual(labels, ["Автономный", "Полуавтономный", "✅ Черновики"])

        await ab.on_callback(FakeCallback(ADMIN, "mode:auto"))
        self.assertEqual(await reply_mode.get_reply_mode(), "auto")

    async def test_semi_button_switches_and_tells_what_happens_now(self):
        for working, phrase in ((True, "рабочее время: ответы приходят"), (False, "нерабочее время: бот отвечает сам")):
            with mock.patch.object(ab, "is_working_time", lambda: working):
                callback = FakeCallback(ADMIN, "mode:semi")
                await ab.on_callback(callback)
                self.assertEqual(await reply_mode.get_reply_mode(), "semi")
                text, keyboard = callback.edits[-1]
                self.assertIn(phrase, text)
                labels = [button.text for row in keyboard.inline_keyboard for button in row]
                self.assertEqual(labels, ["Автономный", "✅ Полуавтономный", "Черновики"])
                self.assertIn(phrase, ab.mode_text("semi"))

    async def test_unknown_mode_is_ignored_and_strangers_cannot_switch(self):
        await ab.on_callback(FakeCallback(ADMIN, "mode:что-то"))
        await ab.on_callback(FakeCallback(999, "mode:draft"))
        self.assertEqual(await reply_mode.get_reply_mode(), "auto")
