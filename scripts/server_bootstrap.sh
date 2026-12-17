#!/bin/sh
# Первичная подготовка нового сервера (Ubuntu/Debian). Запускается с компьютера скриптом scripts/deploy_demo.ps1
# через SSH под root. Можно запускать повторно: уже сделанное пропускается.
# Что делает: обновляет систему, ставит Docker, включает файрвол (открыт только SSH), отключает вход по паролю
# (только если в authorized_keys уже есть ключ, иначе вы потеряли бы доступ), создаёт /opt/agency.
set -eu

export DEBIAN_FRONTEND=noninteractive

echo "== Обновление системы"
apt-get update -y
apt-get upgrade -y
apt-get install -y curl ca-certificates ufw unattended-upgrades

echo "== Автоматические обновления безопасности"
dpkg-reconfigure -f noninteractive unattended-upgrades || true

echo "== Docker"
if ! command -v docker >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sh
fi
docker --version
docker compose version

echo "== Файрвол (открыт только SSH)"
ufw allow OpenSSH
ufw --force enable

echo "== Вход только по SSH-ключу"
if [ -s /root/.ssh/authorized_keys ]; then
    mkdir -p /etc/ssh/sshd_config.d
    printf 'PasswordAuthentication no\nPermitRootLogin prohibit-password\n' > /etc/ssh/sshd_config.d/00-hardening.conf
    systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
else
    echo "ВНИМАНИЕ: ключа в /root/.ssh/authorized_keys нет, вход по паролю оставлен включённым"
fi

echo "== Папка для экземпляров"
mkdir -p /opt/agency

echo "== Сервер готов"
