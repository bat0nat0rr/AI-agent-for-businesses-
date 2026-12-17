from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from app.config import settings

_IS_SQLITE = settings.DATABASE_URL.startswith("sqlite")

# 1. Создаём асинхронный движок подключения к базе данных
# Для SQLite ждём освобождения блокировки до 30 секунд, вместо мгновенной ошибки "database is locked"
engine = create_async_engine(
    url=settings.DATABASE_URL,
    echo=False,
    connect_args={"timeout": 30} if _IS_SQLITE else {}
)


# 2. SQLite: режим WAL позволяет читать базу, пока идёт запись (несколько задач бота работают параллельно)
if _IS_SQLITE:
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

# 3. Создаём фабрику сессий (генератор временных подключений для каждого запроса)
async_session = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False
)


# 4. Базовый родительский класс, от которого будут наследоваться все наши таблицы
class Base(DeclarativeBase):
    pass


# 5. Функция автоматического создания всех таблиц при запуске бота
# Внимание: create_all создаёт только отсутствующие таблицы, новые колонки в существующих НЕ добавляет.
# Когда в базе появятся настоящие клиенты, схему нужно менять через Alembic.
async def init_db() -> None:
    import app.db.models  # noqa: F401  (регистрирует все таблицы в Base.metadata, импорт внутри функции избегает циклического импорта)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(migrate_inbox_schema)
        await conn.run_sync(add_missing_columns)


# 5a. Новые необязательные колонки в существующих таблицах (create_all их не добавляет). Только добавление, данные не трогаются
_ADDED_COLUMNS = (
    ("users", "verified_at", "DATETIME"),
    ("bookings", "meeting_format", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("inbox", "media_ref", "TEXT"),
)


def add_missing_columns(sync_conn) -> None:
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    tables = set(inspector.get_table_names())
    for table, column, sql_type in _ADDED_COLUMNS:
        if table in tables and column not in {c["name"] for c in inspector.get_columns(table)}:
            sync_conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {sql_type}'))


# 6. Одноразовая миграция таблицы входящих: Telegram-схема (chat_id, telegram_message_id числами) -> общая схема каналов
# (channel, chat_ref, external_message_id строками). SQLite не умеет менять уникальный индекс и типы колонок на месте,
# поэтому таблица пересоздаётся с копированием. На уже новой схеме ничего не делает. Перед первым запуском на живой базе
# делайте резервную копию (app/tools/backup_db.py)
def migrate_inbox_schema(sync_conn) -> None:
    from sqlalchemy import inspect, text
    from app.db.models import InboxMessage

    inspector = inspect(sync_conn)
    if "inbox" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("inbox")}
    if "telegram_message_id" not in columns:
        return

    for index in inspector.get_indexes("inbox"):
        if index.get("name"):
            sync_conn.execute(text(f'DROP INDEX IF EXISTS "{index["name"]}"'))
    sync_conn.execute(text("ALTER TABLE inbox RENAME TO inbox_old"))
    InboxMessage.__table__.create(sync_conn)
    sync_conn.execute(text(
        "INSERT INTO inbox (id, user_external_id, channel, chat_ref, external_message_id, text, status, attempts, "
        "received_at, created_at) "
        "SELECT id, user_external_id, 'telegram', CAST(chat_id AS TEXT), CAST(telegram_message_id AS TEXT), text, "
        "status, attempts, received_at, created_at FROM inbox_old"))
    sync_conn.execute(text("DROP TABLE inbox_old"))
