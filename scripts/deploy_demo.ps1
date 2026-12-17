# Установка (и обновление) экземпляра бота на сервере одной командой. Запускать в PowerShell на своём компьютере.
#
#   Первый раз, до создания сервера (покажет ключ, который нужно вставить при создании сервера):
#       .\scripts\deploy_demo.ps1 -ShowKey
#   Установка / обновление:
#       .\scripts\deploy_demo.ps1 -Server 203.0.113.10
#   Принудительно заменить базу на сервере вашей локальной (затрёт данные на сервере!):
#       .\scripts\deploy_demo.ps1 -Server 203.0.113.10 -ReplaceDb
#
# Что делает: проверяет .env, делает целостную копию локальной базы, упаковывает проект (без .venv, .git, материалов продаж,
# тестов), готовит сервер (Docker, файрвол, вход только по ключу), переносит проект, .env, ключ календаря и базу,
# собирает образ и запускает бота. Повторный запуск безопасен: живая база на сервере не затирается.
param(
    [string]$Server,
    [string]$Name = "demo",
    [switch]$ShowKey,
    [switch]$ReplaceDb
)

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

$ssh = "C:\Windows\System32\OpenSSH\ssh.exe"
$scp = "C:\Windows\System32\OpenSSH\scp.exe"
$tar = "C:\Windows\System32\tar.exe"
$py = Join-Path $root ".venv\Scripts\python.exe"
$key = Join-Path $env:USERPROFILE ".ssh\id_ed25519"

function Step($text) { Write-Host ""; Write-Host "=== $text" -ForegroundColor Cyan }
function Fail($text) { Write-Host "ОШИБКА: $text" -ForegroundColor Red; exit 1 }
function Check($what) { if ($LASTEXITCODE -ne 0) { Fail "$what (код $LASTEXITCODE)" } }
function Remote($command) { & $ssh -i $key -o StrictHostKeyChecking=accept-new "root@$Server" $command; Check "команда на сервере: $command" }
function Lf($path) {
    $text = [IO.File]::ReadAllText($path) -replace "`r`n", "`n"
    [IO.File]::WriteAllText($path, $text, (New-Object Text.UTF8Encoding($false)))
}

# --- ключ SSH ---
if (-not (Test-Path $key)) {
    New-Item -ItemType Directory -Force (Split-Path $key) | Out-Null
    & ssh-keygen -t ed25519 -N '""' -f $key -q
    Check "создание ключа SSH"
}
$pub = (Get-Content "$key.pub" -Raw).Trim()

if ($ShowKey) {
    Set-Clipboard -Value $pub
    Write-Host "Ваш публичный ключ SSH (уже скопирован в буфер обмена):" -ForegroundColor Green
    Write-Host $pub
    Write-Host ""
    Write-Host "Вставьте его в поле SSH-ключа при создании сервера, затем запустите:"
    Write-Host "    .\scripts\deploy_demo.ps1 -Server IP_СЕРВЕРА"
    exit 0
}

if (-not $Server) { Fail "Укажите адрес сервера: .\scripts\deploy_demo.ps1 -Server 203.0.113.10" }
if ($Name -notmatch '^[a-z0-9][a-z0-9_-]*$') { Fail "Имя экземпляра только из строчных латинских букв, цифр, - и _" }

# --- проверка .env ---
Step "1/7 Проверка .env"
if (-not (Test-Path ".env")) { Fail "Нет файла .env в папке проекта" }
$envText = Get-Content ".env" -Raw
function EnvValue($n) {
    $m = [regex]::Match($envText, "(?m)^\s*$n\s*=\s*(.*?)\s*$")
    if ($m.Success) { return $m.Groups[1].Value } else { return "" }
}
foreach ($n in "OPENAI_API_KEY", "TELEGRAM_BOT_TOKEN", "ADMIN_TELEGRAM_ID") {
    if (-not (EnvValue $n)) { Fail "В .env не заполнено $n" }
}
if ((EnvValue "TELEGRAM_MODE") -ne "business") { Fail "В .env должно быть TELEGRAM_MODE=business" }
if ((EnvValue "BOOKING_BACKEND") -eq "google_calendar") {
    if (-not (Test-Path "secrets\calendar.json")) { Fail "BOOKING_BACKEND=google_calendar, но нет файла secrets\calendar.json" }
    if ((EnvValue "GOOGLE_SERVICE_ACCOUNT_FILE") -ne "secrets/calendar.json") { Fail "В .env должно быть GOOGLE_SERVICE_ACCOUNT_FILE=secrets/calendar.json" }
}
if (-not (EnvValue "DEBOUNCE_SECONDS")) { Write-Host "Заметка: быстрых демо-пауз в .env нет, бот будет отвечать с обычными задержками (1-4 минуты)." -ForegroundColor Yellow }

if (-not (EnvValue "BACKUP_ENCRYPTION_KEY")) {
    Write-Host "В .env нет ключа шифрования копий базы (BACKUP_ENCRYPTION_KEY). Без него бот не присылает резервные копии." -ForegroundColor Yellow
    $answer = Read-Host "Создать ключ сейчас? Он будет показан один раз, его нужно сохранить в менеджере паролей (да/нет)"
    if ($answer -match '^(да|д|y|yes)$') {
        & $py -m app.tools.backup_key --write-env
        Check "создание ключа копий"
        Read-Host "Сохранили ключ в менеджере паролей? Нажмите Enter, когда сохраните"
        $envText = Get-Content ".env" -Raw
    }
}

$answer = Read-Host "Бот на ЭТОМ компьютере остановлен? Один токен нельзя использовать в двух местах (да/нет)"
if ($answer -notmatch '^(да|д|y|yes)$') { Fail "Остановите локального бота и запустите скрипт снова" }

# --- подготовка пакета ---
Step "2/7 Копия базы и упаковка проекта"
$stage = Join-Path $env:TEMP "agency_stage"
$archive = Join-Path $env:TEMP "agency_deploy.tar.gz"
if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
if (Test-Path $archive) { Remove-Item $archive -Force }
New-Item -ItemType Directory -Force "$stage\_import", "$stage\secrets" | Out-Null

& robocopy $root $stage /E /NFL /NDL /NJH /NJS /NP `
    /XD .venv .git .idea __pycache__ backups Context sales founder tests secrets _import `
    /XF *.db *.db-wal *.db-shm *.session *.session-journal *.bak .env redteam_report.md | Out-Null
if ($LASTEXITCODE -ge 8) { Fail "robocopy не смог скопировать проект (код $LASTEXITCODE)" }
$global:LASTEXITCODE = 0

Copy-Item ".env" "$stage\.env"
if (Test-Path "secrets\calendar.json") { Copy-Item "secrets\calendar.json" "$stage\secrets\calendar.json" }
Lf "$stage\.env"
Get-ChildItem "$stage\scripts" -Filter *.sh | ForEach-Object { Lf $_.FullName }

if (Test-Path "agency_bot.db") {
    & $py -m app.tools.backup_db "$stage\_import\agency_bot.db"
    Check "копия базы"
} else {
    Write-Host "Локальной базы agency_bot.db нет, на сервере будет создана пустая." -ForegroundColor Yellow
}

& $tar -czf $archive -C $stage .
Check "упаковка архива"
Write-Host ("Архив: {0:N1} МБ" -f ((Get-Item $archive).Length / 1MB))

# --- подключение и подготовка сервера ---
Step "3/7 Доступ к серверу по ключу (при первом подключении спросит пароль root один раз)"
$ErrorActionPreference = "Continue"
& $ssh -i $key -o BatchMode=yes -o StrictHostKeyChecking=accept-new "root@$Server" "true" 2>$null
$keyWorks = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"
if (-not $keyWorks) {
    & $ssh -o StrictHostKeyChecking=accept-new "root@$Server" "mkdir -p ~/.ssh && chmod 700 ~/.ssh && echo '$pub' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
    Check "установка ключа на сервер (проверьте адрес и пароль root)"
}
Remote "echo ok"

Step "4/7 Подготовка сервера: Docker, файрвол, вход по ключу (при первом запуске 3-6 минут)"
Lf (Join-Path $root "scripts\server_bootstrap.sh")
& $scp -i $key (Join-Path $root "scripts\server_bootstrap.sh") "root@${Server}:/root/server_bootstrap.sh"
Check "передача скрипта подготовки"
Remote "sh /root/server_bootstrap.sh"

# --- перенос ---
Step "5/7 Перенос проекта на сервер"
& $scp -i $key $archive "root@${Server}:/root/agency_deploy.tar.gz"
Check "передача архива"
Remote "mkdir -p /opt/agency/$Name && tar -xzf /root/agency_deploy.tar.gz -C /opt/agency/$Name && rm /root/agency_deploy.tar.gz"
Remove-Item $archive, $stage -Recurse -Force

# --- запуск ---
Step "6/7 Сборка и запуск на сервере"
$replace = if ($ReplaceDb) { "1" } else { "0" }
Remote "cd /opt/agency/$Name && REPLACE_DB=$replace sh scripts/server_up.sh"

Step "7/7 Готово"
Write-Host "Бот запущен на сервере $Server (папка /opt/agency/$Name)." -ForegroundColor Green
Write-Host "Проверьте: в админ-бот должно прийти сообщение о запуске, затем напишите на тестовый аккаунт с другого аккаунта."
Write-Host "Журнал:      ssh -i `"$key`" root@$Server `"cd /opt/agency/$Name && docker compose logs -f`""
Write-Host "Состояние:   ssh -i `"$key`" root@$Server `"cd /opt/agency/$Name && docker compose ps`""
