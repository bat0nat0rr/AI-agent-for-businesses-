"""Темы клиентов и перенос истории. Запускать на сервере, где лежит рабочая база:
  docker compose exec -T bot python -m app.tools.topics_tool sync --all          создать темы всем клиентам с перепиской
  docker compose exec -T bot python -m app.tools.topics_tool sync --uid 123      тема одного клиента
  docker compose exec -T bot python -m app.tools.topics_tool panel --uid 123         закреплённая панель клиента в уже созданной теме
  docker compose exec -T bot python -m app.tools.topics_tool import --export result.json --uid 123 --name "Имя" --phone +48...
  docker compose exec -T bot python -m app.tools.topics_tool authorize --uid 123 --phone +48555000100 --name "Имя"
  docker compose exec -T bot python -m app.tools.topics_tool seed-demo [--topics]   выдуманные клиенты с перепиской
  docker compose exec -T bot python -m app.tools.topics_tool seed-demo --remove     убрать выдуманных клиентов, их темы и строки CRM
Перед рабочими правками базы сделайте её копию (python -m app.tools.backup_db)."""
import argparse
import asyncio
import json
import sys
from pathlib import Path

from aiogram import Bot
from sqlalchemy import select

from app.channels.telegram import admin_bot, topics
from app.config import settings
from app.core import history_import as hi
from app.db.base import async_session, init_db
from app.db.models import User
from app.db.repository import get_user, set_state, set_verified_phone
from app.tools.demo_history import DEMO_CLIENTS, demo_crm_rows, demo_rows


def _bot() -> Bot:
    if not settings.OWNER_GROUP_ID:
        raise SystemExit("OWNER_GROUP_ID не задан в .env: группа с темами не настроена")
    topics.set_panel_poster(admin_bot.post_client_panel)     # новые темы получают закреплённую панель клиента, как у работающего бота
    return Bot(token=settings.TELEGRAM_BOT_TOKEN.get_secret_value())


async def cmd_sync(args) -> None:
    bot = _bot()
    try:
        if args.all:
            async with async_session() as session:
                uids = list((await session.execute(select(User.external_id).order_by(User.id))).scalars())
        else:
            uids = args.uid
        done = 0
        for uid in uids:
            if await topics.get_thread(uid) is not None:
                print(f"{uid}: тема уже есть")
                continue
            if await hi.count_messages(uid) == 0 and args.all:
                continue            # клиент без переписки (например, служебный): тему не создаём
            thread = await topics.ensure_topic(bot, uid, with_digest=not args.no_digest)
            print(f"{uid}: тема {thread}")
            done += 1
            await asyncio.sleep(1.5)        # Telegram ограничивает частоту создания тем и сообщений в группе
        print(f"Создано тем: {done}")
    finally:
        await bot.session.close()


async def cmd_panel(args) -> None:
    """Кладёт закреплённую панель клиента в уже существующие темы (темы, созданные до появления панели)."""
    bot = _bot()
    try:
        for uid in args.uid:
            thread = await topics.get_thread(uid)
            if thread is None:
                print(f"{uid}: темы нет, сначала sync")
                continue
            await admin_bot.post_client_panel(bot, uid, thread)
            print(f"{uid}: панель в теме {thread}")
            await asyncio.sleep(1.5)
    finally:
        await bot.session.close()


async def cmd_import(args) -> None:
    data = json.loads(Path(args.export).read_text(encoding="utf-8"))
    rows = hi.parse_telegram_export(data, args.uid)
    result = await hi.import_client(args.uid, rows, name=args.name, language=args.lang, phone=args.phone, append=args.append)
    print(f"Загружено реплик: {result['messages']}, личность подтверждена: {'да' if result['verified'] else 'нет'}")
    try:
        from app.core.summarizer import summarize_user
        await summarize_user(args.uid)
    except Exception as exc:
        print(f"Сводку построить не удалось ({exc}): она появится после следующих ответов")
    if settings.OWNER_GROUP_ID and not args.no_topic:
        await cmd_sync(argparse.Namespace(all=False, uid=[args.uid], no_digest=False))


async def cmd_authorize(args) -> None:
    """Подтверждает личность клиента: строка в таблице CRM (с меткой, чтобы её можно было убрать) и подтверждённый номер."""
    user = await get_user(args.uid)
    if user is None:
        raise SystemExit(f"Клиента {args.uid} нет в базе")
    hi.upsert_crm_rows([{
        "phone": args.phone, "client_name": args.name or user.name or "", "service_name": args.service, "case_number": "—",
        "current_stage": "Тестовый клиент", "next_action_date": "", "unpaid_balance_pln": "0 PLN", "client_type": "физлицо",
        "manager_notes": hi.TEST_TAG, "old_client": "да", "telegram_id": args.uid}])
    await set_verified_phone(args.uid, hi.normalize_phone(args.phone))
    print(f"Клиент {args.uid} подтверждён по номеру {args.phone}")


async def cmd_seed(args) -> None:
    if args.remove:
        bot = _bot() if settings.OWNER_GROUP_ID else None
        for client in DEMO_CLIENTS:
            uid = client["uid"]
            thread = await topics.get_thread(uid)
            if thread is not None and bot is not None:
                try:
                    await bot.delete_forum_topic(chat_id=settings.OWNER_GROUP_ID, message_thread_id=thread)
                except Exception as exc:
                    print(f"{uid}: тему удалить не удалось ({exc}), удалите её в группе вручную")
            await topics.forget_thread(uid)
            await set_state(f"topiclast:{uid}", "")
            await hi.delete_client(uid)
        print(f"Строк CRM удалено: {hi.remove_tagged_crm_rows()}; демо-клиентов удалено: {len(DEMO_CLIENTS)}")
        if bot is not None:
            await bot.session.close()
        return
    hi.upsert_crm_rows(demo_crm_rows())          # сначала таблица: подтвердить личность можно, только если номер в ней есть
    for client in DEMO_CLIENTS:
        result = await hi.import_client(client["uid"], demo_rows(client), name=client["name"], language=client["language"],
                                        phone=client["phone"])
        print(f"{client['uid']} {client['name']}: реплик {result['messages']}, подтверждён: {'да' if result['verified'] else 'нет'}")
    if args.topics:
        await cmd_sync(argparse.Namespace(all=False, uid=[c["uid"] for c in DEMO_CLIENTS], no_digest=False))


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("sync")
    p.add_argument("--uid", action="append", default=[])
    p.add_argument("--all", action="store_true")
    p.add_argument("--no-digest", action="store_true")
    p = sub.add_parser("panel")
    p.add_argument("--uid", action="append", required=True)
    p = sub.add_parser("import")
    p.add_argument("--export", required=True)
    p.add_argument("--uid", required=True)
    p.add_argument("--name")
    p.add_argument("--phone")
    p.add_argument("--lang", default="ru")
    p.add_argument("--append", action="store_true")
    p.add_argument("--no-topic", action="store_true")
    p = sub.add_parser("authorize")
    p.add_argument("--uid", required=True)
    p.add_argument("--phone", required=True)
    p.add_argument("--name")
    p.add_argument("--service", default="Консультация (тестовый клиент)")
    p = sub.add_parser("seed-demo")
    p.add_argument("--remove", action="store_true")
    p.add_argument("--topics", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "sync" and not args.all and not args.uid:
        parser.error("укажите --uid или --all")

    async def run() -> None:
        await init_db()
        await {"sync": cmd_sync, "panel": cmd_panel, "import": cmd_import, "authorize": cmd_authorize, "seed-demo": cmd_seed}[args.command](args)

    asyncio.run(run())


if __name__ == "__main__":
    main(sys.argv[1:])
