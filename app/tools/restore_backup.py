"""Восстановление из копии: python -m app.tools.restore_backup <файл.bak> <пустая папка> [ключ]
Ключ берётся из BACKUP_ENCRYPTION_KEY в .env или третьим параметром. Файлы раскладываются в папку, ничего не перезаписывается.
Дальше: остановить бота, положить agency_bot.db на место базы (в Docker том /state), data/ в папку data, запустить бота."""
import sys
from pathlib import Path

from app.config import settings
from app.core.backup import BackupError, restore

if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    key = sys.argv[3] if len(sys.argv) > 3 else (settings.BACKUP_ENCRYPTION_KEY.get_secret_value() if settings.BACKUP_ENCRYPTION_KEY else "")
    if not key:
        raise SystemExit("Нужен ключ шифрования: в .env (BACKUP_ENCRYPTION_KEY) или третьим параметром.")
    try:
        names = restore(Path(sys.argv[1]).read_bytes(), key, sys.argv[2])
    except BackupError as exc:
        raise SystemExit(f"Ошибка: {exc}")
    print("Восстановлено:", ", ".join(names), f"-> {sys.argv[2]}")
