from typing import Protocol


class ChannelAdapter(Protocol):
    """Что общему ядру (app/core/pipeline.py) нужно от канала связи. Ядро не знает, Telethon это, Telegram Business,
    WhatsApp или Instagram: оно вызывает только эти действия, а разбор входящих событий делает сам канал.

    chat_ref и идентификаторы сообщений всегда строки: у Telegram они числовые, у Meta нет."""

    # Имя канала в базе (users.channel, inbox.channel) и в запросе к модели: "telegram", "whatsapp", "instagram", ...
    channel: str

    async def send_text(self, chat_ref: str, text: str) -> str | None:
        """Отправить ответ клиенту. Возвращает идентификатор отправленного сообщения, если канал его даёт."""

    async def typing(self, chat_ref: str, seconds: float) -> None:
        """Показать клиенту «печатает…» на указанное время (если канал это умеет, иначе просто подождать)."""

    async def mark_read(self, chat_ref: str) -> None:
        """Пометить сообщения клиента прочитанными (если канал это умеет, иначе ничего не делать)."""

    async def get_sender_phone(self, uid: str) -> str | None:
        """Номер телефона клиента, если канал его знает и он подтверждён самим каналом. Иначе None."""
