#!/bin/sh
# Сборка и запуск экземпляра на сервере. Запускается с компьютера скриптом scripts/deploy_demo.ps1 (или вручную в папке экземпляра).
# Что делает: чинит переводы строк и права, при первом запуске загружает базу из _import/agency_bot.db в том Docker,
# собирает образ, запускает, ждёт статус healthy и печатает итог.
# Базу из _import НЕ трогает, если том уже существует (чтобы повторный запуск не затёр живые данные); для замены задайте REPLACE_DB=1.
set -eu

cd "$(dirname "$0")/.."

# Файлы с Windows приходят с \r в конце строк: .env и скрипты от этого ломаются
sed -i 's/\r$//' .env scripts/*.sh 2>/dev/null || true
chmod 600 .env

# Контейнер работает под пользователем 10001: папки data/ и secrets/ принадлежат ему и закрыты для остальных пользователей сервера
# (в data/ лежит таблица клиентов, в secrets/ ключ Google). root читает их в любом случае
mkdir -p secrets
chown -R 10001 data secrets
chmod 700 data secrets
chmod 600 data/* 2>/dev/null || true
chmod 400 secrets/* 2>/dev/null || true

PROJECT="$(basename "$(pwd)")"
VOLUME="${PROJECT}_agency_state"

echo "== Сборка образа (первый раз 3-10 минут)"
docker compose build

echo "== Перенос базы"
if [ -s _import/agency_bot.db ]; then
    if docker volume inspect "$VOLUME" >/dev/null 2>&1 && [ "${REPLACE_DB:-0}" != "1" ]; then
        echo "Том $VOLUME уже есть, база не заменяется (для замены: REPLACE_DB=1)"
    else
        docker compose down >/dev/null 2>&1 || true
        docker compose run --rm --no-deps -T -v "$(pwd)/_import:/import:ro" bot sh -c 'cp /import/agency_bot.db /state/agency_bot.db && rm -f /state/agency_bot.db-wal /state/agency_bot.db-shm'
        echo "База загружена в том $VOLUME"
    fi
else
    echo "Файла _import/agency_bot.db нет: бот создаст пустую базу"
fi
rm -rf _import

echo "== Запуск"
docker compose up -d

echo "== Ожидание статуса healthy (до 4 минут)"
i=0
while [ "$i" -lt 24 ]; do
    status="$(docker inspect -f '{{.State.Health.Status}}' "$(docker compose ps -q bot)" 2>/dev/null || echo unknown)"
    echo "статус: $status"
    [ "$status" = "healthy" ] && break
    i=$((i + 1))
    sleep 10
done

echo "== Состояние"
docker compose ps
echo "== Последние строки журнала"
docker compose logs --tail=40
echo "== Память"
docker stats --no-stream

if [ "$status" = "healthy" ]; then
    echo "ГОТОВО: бот работает (healthy)"
else
    echo "ВНИМАНИЕ: статус $status. Прочитайте журнал выше: docker compose logs --tail=100"
    exit 1
fi
