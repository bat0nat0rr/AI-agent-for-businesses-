"""Разовый вход в Telegram-аккаунт бота: python -m app.tools.telegram_login

Нужен один раз на новом сервере: Telegram присылает код входа (и, если включена двухэтапная защита, просит пароль),
после чего сессия сохраняется в файл и бот дальше входит сам. Сам бот при запуске без терминала ничего вводить не умеет."""
import asyncio

from telethon import TelegramClient

from app.config import settings


async def main() -> None:
    client = TelegramClient(
        session=settings.TELEGRAM_SESSION,
        api_id=settings.TELEGRAM_API_ID,
        api_hash=settings.TELEGRAM_API_HASH.get_secret_value(),
    )
    await client.start()  # спросит номер телефона, код из Telegram и (при необходимости) пароль двухэтапной защиты
    me = await client.get_me()
    print(f"Вход выполнен: {me.first_name} (id {me.id}). Сессия сохранена: {settings.TELEGRAM_SESSION}.session")
    print("Файл сессии даёт полный доступ к аккаунту: не копируйте его никому и не храните в открытом месте.")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
