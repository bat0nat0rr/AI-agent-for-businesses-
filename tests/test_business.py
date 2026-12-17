import itertools
from types import SimpleNamespace as NS
from unittest import mock

from app.channels.telegram import business
from app.config import settings
from app.core import pipeline
from app.core.timeutils import as_utc, now_utc
from app.db import repository as r
from tests.support import REAL_SLEEP
from tests.test_pipeline import PipelineTestBase

CONN = "conn-AbC123"
OWNER = 7001
_ids = itertools.count(100)


class FakeBot:
    def __init__(self):
        self.sent: list[dict] = []
        self.actions: list[dict] = []
        self.reads: list[dict] = []
        self.downloads = 0
        self.connection_lookups = 0
        self.fail_read = False

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        return NS(message_id=next(_ids))

    async def send_chat_action(self, **kwargs):
        self.actions.append(kwargs)

    async def read_business_message(self, **kwargs):
        if self.fail_read:
            raise RuntimeError("нет права")
        self.reads.append(kwargs)

    async def download(self, voice, destination):
        self.downloads += 1
        destination.write(b"audio-bytes")

    async def get_business_connection(self, business_connection_id):
        self.connection_lookups += 1
        return NS(id=business_connection_id, user=NS(id=OWNER), is_enabled=True, rights=NS(can_reply=True, can_read_messages=True))


def msg(chat_id: int, text: str | None = "привет", *, from_id: int | None = None, is_bot=False, bot_sender=None, **extra):
    fields = dict(
        business_connection_id=CONN, chat=NS(id=chat_id), from_user=NS(id=from_id if from_id is not None else chat_id, is_bot=is_bot),
        message_id=next(_ids), date=now_utc(), text=text, caption=None, voice=None, sticker=None, animation=None, photo=None,
        video=None, video_note=None, audio=None, document=None, sender_business_bot=bot_sender)
    fields.update(extra)
    return NS(**fields)


class BusinessTestBase(PipelineTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        business._owner_ids.clear()
        business._adapters.clear()
        self.bot = FakeBot()
        self.biz_notes: list[tuple[str, str]] = []

        async def notify(text, *, kind="info", user_external_id=None, extra=None):
            self.biz_notes.append((kind, text))
            return True

        patcher = mock.patch.object(business, "notify_owner", notify)
        patcher.start()
        self.addCleanup(patcher.stop)
        await r.set_state(f"biz_owner:{CONN}", str(OWNER))


class AdapterTests(BusinessTestBase):
    def test_chat_ref_round_trip(self):
        ref = business.make_chat_ref(CONN, 555)
        self.assertEqual(business.split_chat_ref(ref), (CONN, 555))

    async def test_send_text_uses_connection_and_plain_text(self):
        adapter = business.adapter_for(self.bot)
        sent_id = await adapter.send_text(business.make_chat_ref(CONN, 555), "Здравствуйте <b>")
        call = self.bot.sent[0]
        self.assertEqual((call["chat_id"], call["text"], call["business_connection_id"], call["parse_mode"]),
                         (555, "Здравствуйте <b>", CONN, None))
        self.assertTrue(sent_id.isdigit())

    async def test_typing_and_read_use_connection(self):
        adapter = business.adapter_for(self.bot)
        ref = business.make_chat_ref(CONN, 555)
        with mock.patch.object(business.asyncio, "sleep", lambda s: REAL_SLEEP(0)):
            await adapter.typing(ref, 3.0)
        self.assertEqual(self.bot.actions, [{"chat_id": 555, "action": "typing", "business_connection_id": CONN}])

        await adapter.mark_read(ref)                      # сообщений клиента ещё не было: нечего отмечать
        self.assertEqual(self.bot.reads, [])
        adapter.last_incoming[ref] = 42
        await adapter.mark_read(ref)
        self.assertEqual(self.bot.reads, [{"business_connection_id": CONN, "chat_id": 555, "message_id": 42}])

        self.bot.fail_read = True
        with self.assertLogs("app.channels.telegram.business", level="WARNING"):
            await adapter.mark_read(ref)                  # нет права читать: ответ от этого не ломается

    async def test_phone_is_never_known(self):
        self.assertIsNone(await business.adapter_for(self.bot).get_sender_phone("555"))


class MessageFlowTests(BusinessTestBase):
    async def test_client_message_is_answered_through_the_business_chat(self):
        incoming = msg(601, "Привет")
        await business.handle_message(self.bot, incoming)
        await self.settle("601")
        self.assertEqual([(c["chat_id"], c["text"], c["business_connection_id"]) for c in self.bot.sent],
                         [(601, "re:Привет", CONN)])
        self.assertEqual(self.bot.reads[0]["message_id"], incoming.message_id)   # «прочитано» ставится на сообщение клиента
        self.assertEqual(await r.get_pending_inbox("601"), [])
        self.assertEqual((await r.get_conversation_state("601"))[0], 2)
        self.assertEqual(self.generated[0][:2], ("601", "telegram"))

    async def test_owner_message_silences_bot_for_an_hour(self):
        await r.get_or_create_user("602", "telegram")
        await business.handle_message(self.bot, msg(602, "Это менеджер", from_id=OWNER))
        user = await r.get_user("602")
        self.assertTrue(r.is_pause_active(user))
        self.assertAlmostEqual((as_utc(user.pause_until) - now_utc()).total_seconds(), 3600, delta=10)
        self.assertEqual(self.bot.sent, [])

    async def test_bots_own_and_other_bots_messages_are_ignored(self):
        await r.get_or_create_user("603", "telegram")
        await business.handle_message(self.bot, msg(603, "ответ бота", from_id=OWNER, bot_sender=NS(id=1)))
        await business.handle_message(self.bot, msg(603, "реклама", is_bot=True))
        self.assertFalse(r.is_pause_active(await r.get_user("603")))
        self.assertEqual(await r.get_pending_inbox("603"), [])

    async def test_owner_is_looked_up_once_when_connection_event_was_missed(self):
        await r.set_state(f"biz_owner:{CONN}", "")
        business._owner_ids.clear()
        await r.get_or_create_user("604", "telegram")
        await business.handle_message(self.bot, msg(604, "я менеджер", from_id=OWNER))
        await business.handle_message(self.bot, msg(604, "ещё", from_id=OWNER))
        self.assertEqual(self.bot.connection_lookups, 1)
        self.assertTrue(r.is_pause_active(await r.get_user("604")))

    async def test_edit_replaces_text_of_waiting_message(self):
        original = msg(605, "было")
        await business.handle_message(self.bot, original)
        await REAL_SLEEP(0.1)
        edited = msg(605, "стало")
        edited.message_id = original.message_id
        await business.handle_edited(self.bot, edited)
        await self.settle("605")
        self.assertEqual([c["text"] for c in self.bot.sent], ["re:стало"])

    async def test_edit_by_owner_or_bot_is_ignored(self):
        await business.handle_edited(self.bot, msg(606, "правка", from_id=OWNER))
        await business.handle_edited(self.bot, msg(606, "правка", is_bot=True))
        self.assertEqual(await r.get_pending_inbox("606"), [])

    async def test_deleted_message_is_not_answered(self):
        message = msg(607, "удалю")
        await business.handle_message(self.bot, message)
        await REAL_SLEEP(0.1)
        await business.handle_deleted(self.bot, NS(message_ids=[message.message_id], chat=NS(id=607)))
        await REAL_SLEEP(0.4)
        self.assertEqual(self.bot.sent, [])
        self.assertEqual((await r.get_inbox_message("607", message.message_id)).status, "deleted")

    async def test_voice_is_transcribed_and_long_voice_is_not(self):
        async def fake_transcribe(data, language=None):
            return "голос про цену"

        with mock.patch.object(business, "transcribe_audio_bytes", fake_transcribe):
            voice = msg(608, None, voice=NS(duration=20, file_size=80_000))
            self.assertEqual(await business._extract_text(self.bot, voice, "608"), "[Голосовое сообщение]: голос про цену")
            self.assertEqual(self.bot.downloads, 1)

            too_long = msg(608, None, voice=NS(duration=settings.MAX_VOICE_SECONDS + 1, file_size=80_000))
            text = await business._extract_text(self.bot, too_long, "608")
            self.assertIn("слишком длинное", text)
            self.assertEqual(self.bot.downloads, 1)             # длинное голосовое не скачивали

    async def test_failed_transcription_is_reported_and_client_is_asked_to_write(self):
        async def broken(data, language=None):
            raise RuntimeError("whisper")

        with mock.patch.object(business, "transcribe_audio_bytes", broken), self.assertLogs("app.channels.telegram.business", level="ERROR"):
            text = await business._extract_text(self.bot, msg(609, None, voice=NS(duration=5, file_size=1000)), "609")
        self.assertIn("прослушать не удалось", text)
        self.assertIn("error", [kind for kind, _ in self.biz_notes])

    async def test_attachments_and_stickers(self):
        photo = msg(610, None, photo=[NS(file_id="x")], caption="вот документ")
        from app.core import attachments
        cards: list[str] = []

        async def fake_notify(text, *, kind="info", user_external_id=None, extra=None):
            cards.append(text)
            return True

        with mock.patch.object(attachments, "notify_owner", fake_notify):
            self.assertEqual(await business._extract_text(self.bot, photo, "610"), "[Клиент прислал фото]: вот документ")
            for _ in range(2):
                await business._extract_text(self.bot, msg(610, None, photo=[NS(file_id="y")]), "610")
            await business._extract_text(self.bot, msg(610, None, document=NS(file_id="d")), "610")
            self.assertEqual(cards, [])                 # пока клиент шлёт файлы, карточек нет
            await attachments.flush_all()
        self.assertEqual(cards, ["Клиент прислал 4 вложений: фото 3, документов 1"])     # одна карточка на всю пачку
        sticker = msg(610, None, sticker=NS(file_id="s"))
        self.assertIsNone(await business._extract_text(self.bot, sticker, "610"))
        self.assertIsNone(business._edited_text(msg(610, None, photo=[NS()])))


class ConnectionTests(BusinessTestBase):
    async def test_connection_is_remembered_and_missing_rights_are_reported(self):
        connection = NS(id="conn-new", user=NS(id=9001), is_enabled=True, rights=NS(can_reply=False, can_read_messages=True))
        patcher = mock.patch.object(settings, "BUSINESS_OWNER_IDS", "9001")      # бизнес-аккаунт агентства разрешён в .env
        patcher.start()
        self.addCleanup(patcher.stop)
        await business.handle_connection(connection)
        self.assertEqual(await r.get_state("biz_owner:conn-new"), "9001")
        kind, text = self.biz_notes[-1]
        self.assertEqual(kind, "info")
        self.assertIn("НЕТ", text)

        await business.handle_connection(NS(id="conn-new", user=NS(id=9001), is_enabled=False, rights=None))
        self.assertIn("отключён", self.biz_notes[-1][1])
