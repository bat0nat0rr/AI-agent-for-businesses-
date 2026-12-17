"""Создаёт ключ шифрования копий: python -m app.tools.backup_key [--write-env]
Ключ показывается один раз. Сохраните его в менеджере паролей: без него копию не открыть, а если сервер потерян вместе с .env,
копия в Telegram тоже будет бесполезна. С --write-env строка BACKUP_ENCRYPTION_KEY добавляется в .env (если её там ещё нет)."""
import sys
from pathlib import Path

from app.core.backup import new_key


def main(write_env: bool, env_path: Path = Path(".env")) -> str:
    if write_env and env_path.exists() and "BACKUP_ENCRYPTION_KEY=" in env_path.read_text(encoding="utf-8"):
        raise SystemExit("В .env уже есть BACKUP_ENCRYPTION_KEY: новый ключ не создаю, иначе старые копии не откроются.")
    key = new_key()
    if write_env:
        with env_path.open("a", encoding="utf-8", newline="") as file:
            file.write(f"\nBACKUP_ENCRYPTION_KEY={key}\n")
    return key


if __name__ == "__main__":
    created = main("--write-env" in sys.argv)
    print(f"Ключ шифрования копий:\n\n{created}\n\nСохраните его в менеджере паролей СЕЙЧАС: больше он не показывается.")
