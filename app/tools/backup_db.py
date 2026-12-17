"""Копия базы SQLite: python -m app.tools.backup_db [куда сохранить]

Использует встроенный механизм резервного копирования SQLite: копия получается целостной, даже пока бот работает и пишет
в базу (простое копирование файла .db в таком режиме может дать «битую» копию, потому что часть данных лежит в файле -wal)."""
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

from app.config import settings

SQLITE_PREFIX = "sqlite+aiosqlite:///"


def database_path(url: str | None = None) -> Path:
    url = url or settings.DATABASE_URL
    if not url.startswith(SQLITE_PREFIX):
        raise ValueError("Копия поддерживается только для SQLite. Для PostgreSQL используйте pg_dump")
    return Path(url[len(SQLITE_PREFIX):])


def backup_database(destination: Path | str | None = None, source: Path | str | None = None) -> Path:
    source = Path(source) if source else database_path()
    if not source.exists():
        raise FileNotFoundError(f"База не найдена: {source}")
    destination = Path(destination) if destination else Path("backups") / f"agency_bot-{datetime.now():%Y%m%d-%H%M%S}.db"
    destination.parent.mkdir(parents=True, exist_ok=True)

    # closing: соединения sqlite3 сами не закрываются при выходе из with (он лишь завершает транзакцию), а на Windows
    # незакрытый файл потом нельзя удалить или переименовать
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)
    return destination


if __name__ == "__main__":
    target = backup_database(sys.argv[1] if len(sys.argv) > 1 else None)
    print(f"Копия базы сохранена: {target}")
