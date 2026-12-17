"""Канал Telegram через Telethon (личный аккаунт, userbot): разбор событий Telethon и адаптер для общего ядра.
Вся общая логика (склейка сообщений, лимиты, ответ, пауза) живёт в app/core/pipeline.py и не знает про Telethon."""
import asyncio
import logging

from telethon import TelegramClient, events
from telethon.tl import types

from app.config import settings
from app.core import pipeline
from app.core.attachments import VOICE_FAILED_OWNER_CARD, VOICE_FAILED_TEXT, note_attachment
from app.core.notifications import notify_owner
from app.core.pipeline import bot_sent_ids, states, wait_ceiling_sec  # noqa: F401  (имена остаются доступными отсюда)
from app.core.voice import dialogue_language, fetch_with_retries, transcribe_audio_bytes

log = logging.getLogger(__name__)


class TelethonAdapter:
    """Четыре действия общего ядра поверх клиента Telethon (chat_ref и id хранятся строками, Telethon нужны числа)."""
    channel = "telegram"

    def __init__(self, client: TelegramClient):
        self.client = client

    async def send_text(self, chat_ref: str, text: str) -> str | None:
        sent = await self.client.send_message(entity=int(chat_ref), message=text)
        sent_id = getattr(sent, "id", None)
        return str(sent_id) if sent_id else None

    async def typing(self, chat_ref: str, seconds: float) -> None:
        # Контекстный менеджер client.action включает статус "печатает..."
        async with self.client.action(int(chat_ref), "typing"):
            await asyncio.sleep(seconds)

    async def mark_read(self, chat_ref: str) -> None:
        await self.client.send_read_acknowledge(int(chat_ref))

    async def get_sender_phone(self, uid: str) -> str | None:
        return getattr(await self.client.get_entity(int(uid)), "phone", None)


# 5. Что именно прислал клиент: текст, голосовое или вложение. None -> игнорируем (стикеры, гифки)
def _attachment_kind(message) -> str | None:
    # Ссылка с превью — это обычный текст: message.photo / message.document у Telethon подставляют картинку превью,
    # поэтому без этой проверки любая ссылка считалась бы присланным файлом
    if message.media is None or isinstance(message.media, types.MessageMediaWebPage):
        return None
    if message.sticker or message.gif:
        return None
    if message.photo:
        return "фото"
    if message.video or message.video_note:
        return "видео"
    if message.audio:
        return "аудиофайл"
    if message.document:
        return "документ"
    return "вложение" if message.media else None


async def _extract_text(event, uid: str) -> str | None:
    message = event.message

    # Сценарий А: голосовое сообщение (скачиваем в оперативную память, на диск не сохраняем)
    if message.voice:
        # Расшифровка платная: длинные голосовые не скачиваем и не отправляем в Whisper, клиента просим написать текстом
        voice_file = getattr(message, "file", None)
        duration = getattr(voice_file, "duration", None) or 0
        size = getattr(voice_file, "size", None) or 0
        if duration > settings.MAX_VOICE_SECONDS or size > settings.MAX_VOICE_BYTES:
            return ("[Голосовое сообщение слишком длинное (лимит расшифровки "
                    f"{settings.MAX_VOICE_SECONDS // 60} мин): оно не расшифровано. Вежливо попроси клиента кратко написать вопрос текстом]")
        try:
            audio_bytes = await fetch_with_retries(lambda: message.download_media(file=bytes))
            transcribed = await transcribe_audio_bytes(audio_bytes, language=await dialogue_language(uid))
            return f"[Голосовое сообщение]: {transcribed}"
        except Exception:
            log.exception("Не удалось расшифровать голосовое клиента %s", uid)
            await notify_owner(VOICE_FAILED_OWNER_CARD, kind="error", user_external_id=uid)
            return VOICE_FAILED_TEXT

    # Сценарий Б: вложение (фото, документ, видео): бот его не видит, но клиент не должен остаться без реакции
    kind = _attachment_kind(message)
    if kind:
        note_attachment(uid, kind)      # одна карточка владельцу на всю пачку вложений
        caption = f": {message.text}" if message.text else ""
        return f"[Клиент прислал {kind}]{caption}"

    # Сценарий В: обычный текст
    if message.text:
        return message.text
    return None


# 6. Обработка одного входящего сообщения (разбор события Telethon, дальше общее ядро)
async def _handle_event(client: TelegramClient, event: events.NewMessage.Event) -> None:
    sender = await event.get_sender()

    # ЗАЩИТА: Игнорируем сообщения от других ботов и системные уведомления Telegram (код 777000)
    if not sender or getattr(sender, "bot", False) or sender.id == 777000:
        return

    uid = str(sender.id)
    await pipeline.accept_incoming(
        TelethonAdapter(client),
        uid=uid,
        chat_ref=str(event.chat_id),
        message_id=event.message.id,
        received_at=event.message.date,
        extract_text=lambda: _extract_text(event, uid),
        preview=event.message.text or "",  # для карточки о старом сообщении сохраняем только обычный текст
        sender_phone=getattr(sender, "phone", None),
    )


# 6c. Клиент изменил сообщение
def _edited_text(message) -> str | None:
    kind = _attachment_kind(message)
    if kind:
        return f"[Клиент прислал {kind}]: {message.text}" if message.text else None
    return message.text or None


async def _handle_edit(client: TelegramClient, event: events.MessageEdited.Event) -> None:
    sender = await event.get_sender()
    if not sender or getattr(sender, "bot", False) or sender.id == 777000 or event.message.voice:
        return
    await pipeline.handle_edit(
        TelethonAdapter(client), str(sender.id), str(event.chat_id), event.message.id,
        _edited_text(event.message), getattr(sender, "phone", None))


# 6d. Клиент удалил сообщение
async def _handle_deleted(client: TelegramClient, event: events.MessageDeleted.Event) -> None:
    await pipeline.handle_deleted(TelethonAdapter(client), [i for i in (event.deleted_ids or []) if i > 0])


# 6a. Владелец сам написал клиенту с аккаунта бота -> перехват диалога
async def _handle_outgoing(client: TelegramClient, event: events.NewMessage.Event) -> None:
    chat_id = event.chat_id
    if chat_id is None:
        return
    # В личном чате Telegram id клиента совпадает с id чата
    await pipeline.handle_owner_message(str(chat_id), str(chat_id), event.message.id, event.message.text, event.message.date)


# 6b. Запустить обработку накопленных сообщений клиента (кнопки «Вернуть боту», «Ответить сейчас» и фоновый повтор)
async def kick_pending(client: TelegramClient, uid: str) -> bool:
    return await pipeline.kick_pending(TelethonAdapter(client), uid)


# Фоновый повтор: сообщения, оставшиеся в очереди после сбоя
async def retry_stalled_inbox(client: TelegramClient) -> int:
    return await pipeline.retry_stalled_inbox(lambda uid: kick_pending(client, uid))


# 7. После запуска: доработать то, что не успели обработать до остановки бота
async def recover_pending_inbox(client: TelegramClient) -> None:
    await pipeline.recover_pending_inbox(TelethonAdapter(client))


# 8. Функция регистрации обработчиков на клиент Telethon
def register_userbot_handlers(client: TelegramClient) -> None:
    @client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
    async def handle_private_message(event: events.NewMessage.Event):
        try:
            await _handle_event(client, event)
        except Exception:
            # Ни одно исключение в обработчике не должно пропасть молча
            log.exception("Сбой обработчика входящих сообщений")

    @client.on(events.MessageEdited(incoming=True, func=lambda e: e.is_private))
    async def handle_edited_message(event: events.MessageEdited.Event):
        try:
            await _handle_edit(client, event)
        except Exception:
            log.exception("Сбой обработчика изменённых сообщений")

    @client.on(events.MessageDeleted())
    async def handle_deleted_messages(event: events.MessageDeleted.Event):
        try:
            await _handle_deleted(client, event)
        except Exception:
            log.exception("Сбой обработчика удалённых сообщений")

    @client.on(events.NewMessage(outgoing=True, func=lambda e: e.is_private))
    async def handle_owner_message(event: events.NewMessage.Event):
        try:
            await _handle_outgoing(client, event)
        except Exception:
            log.exception("Сбой обработчика исходящих сообщений")
