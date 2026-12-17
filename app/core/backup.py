"""Зашифрованная копия для хранения вне сервера. Состав: база (целостный снимок SQLite) и файлы бизнеса из data/ (прайс, CRM, часы).
Секреты (.env, ключи Google, токен бота) в копию не входят: они восстанавливаются из своих источников.

Формат файла: b"ALB1" + nonce (12 байт) + AES-256-GCM(zip). Любое изменение файла или неверный ключ дают понятную ошибку."""
import base64
import io
import os
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import settings
from app.knowledge.business_data import CRM_CLIENTS_FILE, SERVICES_FILE
from app.tools.backup_db import backup_database, database_path

MAGIC = b"ALB1"
DB_NAME = "agency_bot.db"
MAX_TELEGRAM_BYTES = 49 * 1024 * 1024        # у ботов лимит отправки файла 50 МБ

README = """Копия ИИ-менеджера, создана {created}.
agency_bot.db  база: клиенты, переписка, записи
data/          прайс, таблица клиентов (CRM) и рабочие часы
Не входят: .env, ключи Google, токен бота (их берут из своих источников).
Восстановление: python -m app.tools.restore_backup <файл> <папка> (нужен ключ шифрования), см. DEPLOY.md.
"""


class BackupError(Exception):
    """Понятная причина, которую можно показать владельцу."""


def new_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


def _cipher(key: str) -> AESGCM:
    try:
        raw = base64.urlsafe_b64decode(key.strip() + "=" * (-len(key.strip()) % 4))
    except Exception as exc:
        raise BackupError("Ключ шифрования записан неверно") from exc
    if len(raw) != 32:
        raise BackupError("Ключ шифрования должен быть создан командой python -m app.tools.backup_key")
    return AESGCM(raw)


def encrypt(data: bytes, key: str) -> bytes:
    nonce = os.urandom(12)
    return MAGIC + nonce + _cipher(key).encrypt(nonce, data, MAGIC)


def decrypt(blob: bytes, key: str) -> bytes:
    if blob[:4] != MAGIC or len(blob) < 32:
        raise BackupError("Это не файл копии бота (или он повреждён)")
    try:
        return _cipher(key).decrypt(blob[4:16], blob[16:], MAGIC)
    except InvalidTag as exc:
        raise BackupError("Неверный ключ или файл повреждён: расшифровать нельзя") from exc


def _business_files() -> list[Path]:
    files = [Path(SERVICES_FILE), Path(CRM_CLIENTS_FILE), Path(settings.BOOKING_HOURS_FILE)]
    return [f for f in files if f.exists()]


def build_archive() -> bytes:
    """zip: целостная копия базы и файлы бизнеса. Синхронная функция: вызывайте в потоке (asyncio.to_thread)."""
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = backup_database(Path(tmp) / DB_NAME, database_path())
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(snapshot, DB_NAME)
            for file in _business_files():
                archive.write(file, f"data/{file.name}")
            archive.writestr("README.txt", README.format(created=f"{datetime.now():%Y-%m-%d %H:%M}"))
        return buffer.getvalue()


def make_encrypted_backup(key: str) -> tuple[bytes, str]:
    return encrypt(build_archive(), key), f"agency_bot-{datetime.now():%Y-%m-%d}.bak"


def restore(blob: bytes, key: str, out_dir: Path | str) -> list[str]:
    """Расшифровывает копию и раскладывает файлы в out_dir. Ничего не перезаписывает: существующие файлы останавливают восстановление."""
    archive = zipfile.ZipFile(io.BytesIO(decrypt(blob, key)))
    out = Path(out_dir)
    names = [n for n in archive.namelist() if n == DB_NAME or (n.startswith("data/") and "/" not in n[5:] and ".." not in n)]
    if DB_NAME not in names:
        raise BackupError("В копии нет базы данных")
    for name in names:
        if (out / name).exists():
            raise BackupError(f"Файл уже существует: {out / name}. Укажите пустую папку, чтобы ничего не затереть")
    for name in names:
        target = out / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(archive.read(name))
    with closing(sqlite3.connect(out / DB_NAME)) as db:
        if db.execute("pragma integrity_check").fetchone()[0] != "ok":
            raise BackupError("База из копии повреждена (проверка целостности не прошла)")
    return names
