from types import SimpleNamespace as NS

from app.channels.telegram import client_router as cr
from app.core.timeutils import now_utc
from app.db import repository as r
from tests.support import REAL_SLEEP, FakeClient, make_event, wait_until
from tests.test_router import RouterTestBase


def edit_event(uid: int, message_id: int, text: str):
    message = NS(id=message_id, text=text, voice=None, media=None, sticker=None, gif=None, photo=None, video=None,
                 video_note=None, audio=None, document=None, date=now_utc())
    sender = NS(id=uid, bot=False, phone=None)

    async def get_sender():
        return sender

    return NS(message=message, get_sender=get_sender, chat_id=uid)


def delete_event(*message_ids: int):
    # В личных чатах Telegram не сообщает, из какого чата удалено сообщение: chat_id пустой
    return NS(deleted_ids=list(message_ids), chat_id=None)


class EditTests(RouterTestBase):
    async def test_edit_before_reply_replaces_text_in_the_answer(self):
        client = FakeClient()
        original = make_event(51, "привет")
        await cr._handle_event(client, original)
        await REAL_SLEEP(0.1)  # бот ещё ждёт склейку
        await cr._handle_edit(client, edit_event(51, original.message.id, "здравствуйте, вопрос по карте"))
        await self.settle(51)
        self.assertEqual(client.sent, ["re:здравствуйте, вопрос по карте"])
        history = await r.get_history_for_prompt("51")
        self.assertEqual(history[0], {"role": "user", "content": "здравствуйте, вопрос по карте"})

    async def test_edit_restarts_wait_but_is_not_counted_as_a_new_message(self):
        client = FakeClient()
        original = make_event(52, "текст")
        await cr._handle_event(client, original)
        await REAL_SLEEP(0.1)
        await cr._handle_edit(client, edit_event(52, original.message.id, "исправленный текст"))
        self.assertEqual(len(cr.states["52"].arrivals), 1)       # правка не увеличивает число сообщений пачки
        await self.settle(52)

    async def test_edit_with_identical_text_changes_nothing(self):
        client = FakeClient()
        original = make_event(53, "одинаковый")
        await cr._handle_event(client, original)
        await REAL_SLEEP(0.1)
        task = cr.states["53"].task
        await cr._handle_edit(client, edit_event(53, original.message.id, "одинаковый"))
        self.assertIs(cr.states["53"].task, task)                # цикл не перезапускался
        await self.settle(53)
        self.assertEqual(client.sent, ["re:одинаковый"])

    async def test_edit_after_reply_is_passed_as_a_correction(self):
        client = FakeClient()
        original = make_event(54, "карта на 3 года")
        await cr._handle_event(client, original)
        await self.settle(54)
        self.assertEqual(client.sent, ["re:карта на 3 года"])

        await cr._handle_edit(client, edit_event(54, original.message.id, "карта на 2 года"))
        await self.settle(54)
        self.assertEqual(len(client.sent), 2)
        self.assertEqual(self.generated[-1][1], "[Клиент исправил предыдущее сообщение: «карта на 2 года»]")

    async def test_edit_of_unknown_message_is_ignored(self):
        client = FakeClient()
        await cr._handle_edit(client, edit_event(55, 123456, "что-то"))
        await REAL_SLEEP(0.2)
        self.assertEqual(client.sent, [])
        self.assertEqual(self.generated, [])

    async def test_edit_while_reply_is_being_sent_becomes_a_correction(self):
        client = FakeClient(send_delay=0.6)
        self.gen_delay = 0.05
        original = make_event(56, "а")
        await cr._handle_event(client, original)
        await wait_until(lambda: cr.states["56"].sending)
        await cr._handle_edit(client, edit_event(56, original.message.id, "б"))
        await self.settle(56)
        self.assertEqual(client.sent, ["re:а", "re:[Клиент исправил предыдущее сообщение: «б»]"])


class DeleteTests(RouterTestBase):
    async def test_delete_before_reply_means_no_answer(self):
        client = FakeClient()
        message = make_event(61, "передумал")
        await cr._handle_event(client, message)
        await REAL_SLEEP(0.1)
        await cr._handle_deleted(client, delete_event(message.message.id))
        await REAL_SLEEP(0.8)
        await self.settle(61)
        self.assertEqual(client.sent, [])
        self.assertEqual(await r.get_pending_inbox("61"), [])
        self.assertEqual((await r.get_inbox_message("61", message.message.id)).status, "deleted")

    async def test_delete_one_of_two_answers_only_the_remaining(self):
        client = FakeClient()
        first, second = make_event(62, "первое"), make_event(62, "второе")
        await cr._handle_event(client, first)
        await cr._handle_event(client, second)
        await REAL_SLEEP(0.1)
        await cr._handle_deleted(client, delete_event(first.message.id))
        await self.settle(62)
        self.assertEqual(client.sent, ["re:второе"])

    async def test_delete_after_reply_changes_nothing(self):
        client = FakeClient()
        message = make_event(63, "вопрос")
        await cr._handle_event(client, message)
        await self.settle(63)
        await cr._handle_deleted(client, delete_event(message.message.id))
        self.assertEqual((await r.get_inbox_message("63", message.message.id)).status, "processed")
        self.assertEqual(len(client.sent), 1)

    async def test_unknown_and_empty_deletions_are_ignored(self):
        client = FakeClient()
        await cr._handle_deleted(client, delete_event(999999, -5))
        await cr._handle_deleted(client, NS(deleted_ids=None, chat_id=None))


class HotLeadGuardTests(RouterTestBase):
    async def test_aggressive_client_is_an_escalation_not_a_hot_lead(self):
        client = FakeClient()
        self.response_flags = {"is_ready_for_manager": True, "needs_human_escalation": True}
        await cr._handle_event(client, make_event(71, "ваша услуга ужасна, позовите начальника"))
        await self.settle(71)
        kinds = [kind for kind, _ in self.notes]
        self.assertIn("escalation", kinds)
        self.assertNotIn("hot_lead", kinds)

    async def test_calm_client_with_phone_is_a_hot_lead(self):
        client = FakeClient()
        self.response_flags = {"is_ready_for_manager": True}
        await cr._handle_event(client, make_event(72, "мой номер 555 100 200, жду звонка"))
        await self.settle(72)
        kinds = [kind for kind, _ in self.notes]
        self.assertIn("hot_lead", kinds)
        self.assertNotIn("escalation", kinds)
