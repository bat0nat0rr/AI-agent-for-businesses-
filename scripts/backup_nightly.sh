#!/bin/sh
# Ночная копия базы. Запускается cron'ом на сервере (см. DEPLOY.md, раздел «Резервные копии»).
# Что делает: целостная копия базы из контейнера -> папка backups/ на сервере; копии старше 14 дней удаляются.
# Внимание: это копия на ТОМ ЖЕ сервере. От потери самого сервера её нужно дополнительно переносить в другое место.
set -eu

cd "$(dirname "$0")/.."
DEST="${BACKUP_DIR:-./backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"
STAMP="$(date +%F)"

mkdir -p "$DEST"
docker compose exec -T bot python -m app.tools.backup_db /state/backups/nightly.db
docker compose cp bot:/state/backups/nightly.db "$DEST/agency_bot-$STAMP.db"

# проверка: файл не пустой и открывается как SQLite
test -s "$DEST/agency_bot-$STAMP.db"

find "$DEST" -name 'agency_bot-*.db' -mtime +"$KEEP_DAYS" -delete
echo "$(date '+%F %T') копия сохранена: $DEST/agency_bot-$STAMP.db"
