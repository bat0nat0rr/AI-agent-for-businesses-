import asyncio
import logging
import signal
import sys

from app.config import settings
from app.booking.factory import build_booking_service
from app.core import followups, pipeline, tools
from app.db.base import init_db
from app.channels.email.backend import ImapSmtpBackend
from app.channels.email.service import email_loop
from app.channels.telegram import admin_bookings, admin_bot
from app.db import repository as repo
from app.channels.telegram.maintenance import maintenance_loop

log = logging.getLogger(__name__)


async def _connect_userbot():
    """Режим TELEGRAM_MODE=userbot: личный аккаунт через Telethon (импорт здесь: в режиме business Telethon не нужен)."""
    from telethon import TelegramClient
    from app.channels.telegram.client_router import TelethonAdapter, register_userbot_handlers

    if not settings.TELEGRAM_API_ID or not settings.TELEGRAM_API_HASH.get_secret_value():
        raise SystemExit("Режим userbot требует TELEGRAM_API_ID и TELEGRAM_API_HASH в .env (в режиме business они не нужны)")

    # catch_up=True: после простоя Telegram досылает сообщения, пришедшие, пока бот был выключен
    client = TelegramClient(
        session=settings.TELEGRAM_SESSION,
        api_id=settings.TELEGRAM_API_ID,
        api_hash=settings.TELEGRAM_API_HASH.get_secret_value(),
        catch_up=True
    )
    register_userbot_handlers(client)

    # При самом первом запуске клиент попросит номер телефона и код из Telegram в терминале.
    # Без терминала (контейнер, служба) вводить код некому: тогда останавливаемся с понятным сообщением, а не зависаем
    await client.connect()
    if not await client.is_user_authorized():
        if not sys.stdin.isatty():
            log.error(
                "Сессия Telegram не найдена или недействительна (%s.session). Выполните вход один раз: см. DEPLOY.md "
                "(команда python -m app.tools.telegram_login)", settings.TELEGRAM_SESSION)
            raise SystemExit(2)
        await client.start()
    return client, TelethonAdapter(client)


async def main():
    logging.basicConfig(level=logging.INFO)
    business_mode = settings.TELEGRAM_MODE == "business"
    if settings.TELEGRAM_MODE not in ("userbot", "business"):
        raise SystemExit(f"TELEGRAM_MODE должен быть userbot или business, сейчас: {settings.TELEGRAM_MODE!r}")

    # 1. Инициализируем базу данных и запись на встречи (BOOKING_BACKEND; none — модель записывать не умеет)
    await init_db()
    tools.set_booking_service(build_booking_service())

    # 2. Канал Telegram. userbot: личный аккаунт через Telethon. business: бот подключён к аккаунту владельца
    # в настройках Telegram Business, Telethon не запускается
    client = None
    adapter = None
    if not business_mode:
        client, adapter = await _connect_userbot()

    # Остановка по сигналу (docker stop, systemd): отключаемся штатно, чтобы сессия и фоновые задачи закрылись аккуратно.
    # На Windows add_signal_handler не поддерживается: там остановка обычным Ctrl+C
    stop = asyncio.Event()

    def request_stop():
        stop.set()
        if client is not None:
            asyncio.ensure_future(client.disconnect())

    loop = asyncio.get_running_loop()
    for stop_signal in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(stop_signal, request_stop)
        except (NotImplementedError, RuntimeError):
            pass

    # 3. Админ-панель владельца (бот на aiogram) живёт в том же event loop. Её кнопки запускают обработку накопленных сообщений
    # и отправку черновиков через выбранный канал. Неверный формат токена бросает исключение уже при создании бота:
    # в режиме userbot бот при этом продолжает работу, в режиме business без бота работать нечем
    bot = dispatcher = None
    extra_routers = ()
    if business_mode:
        from app.channels.telegram import business
        extra_routers = (business.router,)
    try:
        bot, dispatcher = admin_bot.build_admin_bot(extra_routers)
    except Exception:
        log.exception("Админ-панель не запущена (проверьте TELEGRAM_BOT_TOKEN)")
        if business_mode:
            raise SystemExit("В режиме business бот обязателен: проверьте TELEGRAM_BOT_TOKEN")

    if business_mode:
        adapter = business.adapter_for(bot)

    async def kick(uid: str) -> bool:
        return await pipeline.kick_pending(adapter, uid)

    admin_bot.hooks.kick_processing = kick
    admin_bot.hooks.send_chat_draft = lambda draft_id: pipeline.send_chat_draft(adapter, draft_id)
    admin_bot.hooks.close_chat_draft = pipeline.close_chat_draft_manual
    admin_bot.hooks.owner_acted = lambda uid: pipeline.mark_read_after_owner_action(adapter, uid)
    admin_bot.hooks.followup_after_link = lambda uid: pipeline.followup_after_link(adapter, uid)
    admin_bot.hooks.recheck_after_keep = lambda uid: pipeline.recheck_after_keep(adapter, uid)
    admin_bot.hooks.release_held = pipeline.release_held
    if business_mode:      # голосовые, ждавшие из-за лимита, расшифровываются по сохранённой ссылке на файл
        pipeline.media_extractor = lambda uid, media_ref: business.extract_media(bot, uid, media_ref)
    async def send_to_client(uid: str, text: str) -> bool:
        """Написать клиенту от имени бота по инициативе владельца (отмена и перенос записи). False — не вышло, владелец напишет сам."""
        return adapter is not None and await pipeline.send_owner_initiated(adapter, uid, text)

    admin_bookings.hooks.send_to_client = send_to_client
    admin_bookings.register_listener()
    if adapter is not None:
        followups.install(adapter)      # напоминания о встречах и замолчавшим клиентам идут из фоновой проверки
    background = [asyncio.create_task(maintenance_loop(kick))]

    # 3a. Почта (шаг 7): включается, только если в .env заданы GMAIL_ADDRESS и GMAIL_APP_PASSWORD
    if settings.email_enabled:
        mail_backend = ImapSmtpBackend()
        admin_bot.hooks.mail_backend = mail_backend
        background.append(asyncio.create_task(email_loop(mail_backend)))
    else:
        log.info("Почта выключена: GMAIL_ADDRESS / GMAIL_APP_PASSWORD не заданы")
    admin_task = None
    if bot is not None:
        admin_task = asyncio.create_task(admin_bot.run_admin_bot(bot, dispatcher))
        background.append(admin_task)

    # 4. Дорабатываем сохранённые, но не обработанные входящие; дубли от catch_up отсекаются по id сообщения
    await pipeline.recover_pending_inbox(adapter)

    print("✅ База данных подключена.")
    if business_mode:
        print("🏢 Режим Telegram Business: бот отвечает от имени подключённого бизнес-аккаунта.")
    else:
        print("🕵️‍♂️ Живой ИИ-аккаунт (Userbot) запущен! Контроль галочек прочтения активен.")
    print("🛠 Админ-панель и фоновая проверка запущены.")

    # Держим соединение открытым 24/7
    try:
        if client is not None:
            await client.run_until_disconnected()
        else:
            await asyncio.wait({asyncio.create_task(stop.wait()), admin_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        if bot is not None:
            await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
