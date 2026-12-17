"""Автотесты. Запуск из корня проекта: python -m unittest discover -s tests -t . -v

Тесты работают полностью офлайн: временная БД SQLite, подставные ключи (реальный .env не используется),
подставные клиенты Telegram и OpenAI. Реальным клиентам ничего не отправляется, деньги не тратятся.
Переменные окружения выставляются ДО импорта app.*, поэтому этот файл должен остаться первым, что грузится.
"""
import os
import tempfile

_DB_FILE = os.path.join(tempfile.mkdtemp(prefix="agency_tests_"), "test.db")

os.environ.update({
    "DATABASE_URL": f"sqlite+aiosqlite:///{_DB_FILE}",
    "OPENAI_API_KEY": "test-key",
    "TELEGRAM_BOT_TOKEN": "test-token",
    "ADMIN_TELEGRAM_ID": "1",
    "TELEGRAM_API_ID": "1",
    "TELEGRAM_API_HASH": "test-hash",
    # Значения настроек, от которых зависят тесты, заданы явно: реальный .env (например, временные настройки живого теста)
    # не должен влиять на результат
    "PAUSE_ON_ESCALATION": "false",
    "PAUSE_DEFAULT_HOURS": "24",
    "PAUSE_EXTEND_HOURS": "24",
    "DEBOUNCE_SECONDS": "15",
    "HUMAN_DELAY_MIN_SEC": "60",
    "HUMAN_DELAY_MAX_SEC": "240",
    "WAIT_CEILING_SHORT_SEC": "300",
    "WAIT_CEILING_LONG_SEC": "600",
    "RATE_LIMIT_PER_HOUR": "25",
    "RATE_LIMIT_PER_DAY": "60",
    "STALE_MESSAGE_HOURS": "48",
    "CLIENTS_PAGE_SIZE": "8",
    "OPENAI_MODEL": "gpt-4o-mini",
    # Сжатие истории по умолчанию выключено: тесты роутера и почты не должны запускать фоновые запросы.
    # Тесты сжатия включают его сами
    "SUMMARY_ENABLED": "false",
    "GLOBAL_DAILY_REPLY_LIMIT": "500",
    "GLOBAL_LIMIT_BONUS_STEP": "100",
    "MAX_VOICE_SECONDS": "120",
    "MAX_VOICE_BYTES": "1500000",
    # Реальные календарь и ключ копий из рабочего .env тестам не нужны
    "BOOKING_BACKEND": "none",
    "GOOGLE_CALENDAR_ID": "",
    "BACKUP_ENCRYPTION_KEY": "",
})
