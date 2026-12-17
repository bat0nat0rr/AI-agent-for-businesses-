from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # 1. Ключи OpenAI и Админ-бота
    OPENAI_API_KEY: SecretStr
    TELEGRAM_BOT_TOKEN: SecretStr
    ADMIN_TELEGRAM_ID: int
    # Дополнительные админы (id Telegram через запятую): получают те же карточки и могут нажимать кнопки и вводить команды.
    # Каждый должен один раз нажать Start в боте, иначе Telegram не даст боту написать ему. Копия базы приходит только главному
    ADMIN_TELEGRAM_IDS: str = ""

    # 2. Ключи живого аккаунта Telegram (Telethon Userbot)
    # Нужны только в режиме userbot; в режиме business (Telegram Business) можно не задавать
    TELEGRAM_API_ID: int = 0
    TELEGRAM_API_HASH: SecretStr = SecretStr("")

    # Как ассистент представляется клиентам. В обоих режимах он НИКОГДА не называет себя человеком и на прямой вопрос
    # «вы бот?» честно отвечает, что он ИИ-ассистент агентства.
    #   assistant: в первом ответе новому клиенту коротко представляется ИИ-ассистентом агентства
    #   neutral:   сам не представляется, но на прямой вопрос отвечает честно
    AI_INTRODUCTION: str = "neutral"

    # Путь к файлу сессии Telegram БЕЗ расширения (Telethon добавит .session). В Docker лежит в томе /state, чтобы переживать пересборку
    TELEGRAM_SESSION: str = "agency_userbot"

    # Файл «пульса»: фоновая проверка обновляет его раз в 3 минуты, по нему healthcheck контейнера понимает, что бот жив
    HEARTBEAT_FILE: str = ""

    # Внешняя проверка живости: адрес пинга из Healthchecks.io (или аналога). Пустой адрес выключает отправку
    HEALTHCHECK_PING_URL: str = ""

    # 3. Базы данных
    DATABASE_URL: str = "sqlite+aiosqlite:///./agency_bot.db"

    # 4. Настройки модели ИИ и живых задержек
    OPENAI_MODEL: str = "gpt-6-luna"
    # Для рассуждающих моделей (у gpt-6-luna: none | low | medium | high | xhigh | max). На прежней gpt-5-mini low давал больше смесей алфавитов, чем medium
    OPENAI_REASONING_EFFORT: str = "medium"
    DEBOUNCE_SECONDS: float = 15.0
    # Множитель «живых» пауз, которые не вынесены в отдельные настройки: время чтения текста клиента и набор ответа («печатает…»).
    # 1.0 — как у человека; для проверок можно снизить (например, 0.2). На боевом сервере не менять.
    HUMAN_TIMING_FACTOR: float = 1.0
    ACTIVE_DIALOG_MINUTES: float = 10.0    # диалог «идёт», если последняя реплика была не раньше стольких минут назад: тогда бот читает и печатает быстрее
    HUMAN_DELAY_MIN_SEC: int = 60
    HUMAN_DELAY_MAX_SEC: int = 240

    # 5. Потолок ожидания пачки сообщений (отсчёт от первого сообщения пачки).
    # Длинный потолок: в пачке не меньше WAIT_LONG_MIN_MESSAGES сообщений и ВСЕ интервалы между соседними >= WAIT_LONG_MIN_GAP_SEC.
    WAIT_CEILING_SHORT_SEC: float = 300.0
    WAIT_CEILING_LONG_SEC: float = 600.0
    WAIT_LONG_MIN_MESSAGES: int = 4
    WAIT_LONG_MIN_GAP_SEC: float = 60.0

    # 6. Лимиты на одного клиента и устаревшие сообщения
    RATE_LIMIT_PER_HOUR: int = 25
    RATE_LIMIT_PER_DAY: int = 60
    BONUS_DAILY_LIMIT_STEP: int = 25
    STALE_MESSAGE_HOURS: int = 48

    # Защита от расходов: общий потолок ответов модели в сутки на весь бот (по Варшаве) и «шаг» ручного увеличения кнопкой владельца
    GLOBAL_DAILY_REPLY_LIMIT: int = 500
    GLOBAL_LIMIT_BONUS_STEP: int = 100

    # Голосовые длиннее этого не расшифровываются (расшифровка платная): клиента просят написать текстом
    MAX_VOICE_SECONDS: int = 120
    # Модель расшифровки голосовых. Запасная включается, если основная вернула ошибку запроса (например, не приняла подсказку терминов)
    VOICE_MODEL: str = "gpt-transcribe"
    VOICE_FALLBACK_MODEL: str = "gpt-4o-transcribe"
    # Длительность в голосовом задаёт сам отправитель (её можно подделать), поэтому проверяем ещё и размер файла:
    # две минуты голосового Telegram занимают порядка 0,3-0,5 МБ
    MAX_VOICE_BYTES: int = 1_500_000

    # 7. Часовой пояс бизнеса (приветствия, «сегодня», суточный лимит)
    BUSINESS_TIMEZONE: str = "Europe/Warsaw"

    # 8. Эскалация: ставить бота на паузу для клиента автоматически.
    # Выключено по умолчанию; включить (PAUSE_ON_ESCALATION=true) при тесте целой системы вместе с админ-панелью.
    PAUSE_ON_ESCALATION: bool = False

    # 9. Пауза бота для клиента: сколько длится по умолчанию и на сколько продлевает кнопка «Продлить»
    PAUSE_DEFAULT_HOURS: float = 24.0
    PAUSE_EXTEND_HOURS: float = 24.0

    # 9b. Вмешательство владельца: бот молчит с этим клиентом столько минут после ПОСЛЕДНЕГО сообщения, написанного человеком
    # (каждое новое сообщение владельца продлевает; пауза из админ-панели этим не сокращается)
    OWNER_TAKEOVER_SILENCE_MINUTES: float = 60.0

    # 9c. Telegram: userbot (личный аккаунт через Telethon) или business (Telegram Business: бот подключён к аккаунту владельца)
    TELEGRAM_MODE: str = "userbot"
    # Кто может подключить бота к своему аккаунту Telegram Business: id через запятую. Пусто: только ADMIN_TELEGRAM_ID и те
    # подключения, что уже работали до появления этой настройки. Бота с включённым бизнес-режимом может добавить себе любой
    # пользователь Telegram, поэтому чужие подключения не обслуживаются
    BUSINESS_OWNER_IDS: str = ""
    # Сколько дней после подтверждения личности клиент считается новым (ему уместно предложить консультацию). Клиенты с отметкой
    # old_client в таблице CRM новыми не считаются
    NEW_CLIENT_DAYS: int = 3
    # 9d. Режим ответов: auto (бот отвечает сам), draft (ответ приходит владельцу карточкой с кнопками) или semi (полуавтономный:
    # в рабочее время из BOOKING_HOURS_FILE как draft, в нерабочее время, выходные и праздники как auto). Это значение по
    # умолчанию; переключатель в админ-боте (команда /mode) сохраняется в базе и имеет приоритет
    REPLY_MODE: str = "auto"
    # 9e. Группа владельца с темами (форум-супергруппа): у каждого клиента своя тема, карточки и переписка по нему приходят туда.
    # 0: группа не используется, карточки приходят в личные чаты админов, как раньше. Бот должен быть админом с правом управлять темами
    OWNER_GROUP_ID: int = 0
    # Тема клиента без новых сообщений дольше этого срока закрывается (список остаётся читаемым) и открывается снова при новом событии
    TOPIC_ARCHIVE_DAYS: int = 30

    # 9e. Запись на встречи: none (инструменты записи модели не показываются) или google_calendar.
    # Календарь: сервисный аккаунт Google, которому владелец дал доступ «вносить изменения в мероприятия» к календарю
    BOOKING_BACKEND: str = "none"
    GOOGLE_CALENDAR_ID: str | None = None
    GOOGLE_SERVICE_ACCOUNT_FILE: str | None = None
    BOOKING_HOURS_FILE: str = "data/business_hours.json"   # рабочие часы, длительность услуг, перерывы, праздники

    # 9e2. Напоминание клиенту о встрече: за сколько часов (0 выключает). Бот пишет сам, если клиент писал в последние 24 часа,
    # иначе владельцу приходит готовый текст
    BOOKING_REMINDER_DAY_HOURS: float = 24.0
    BOOKING_REMINDER_SOON_HOURS: float = 2.0
    # Одно напоминание клиенту, который получил ответ и замолчал: в рабочее время следующего дня, один раз на клиента.
    # Значение по умолчанию; переключатель владельца (команда /nudge) хранится в базе и главнее
    LEAD_NUDGE_ENABLED: bool = True

    # 9f. Зашифрованные копии базы раз в BACKUP_EVERY_DAYS дней в админ-чат Telegram. Ключ создаёт python -m app.tools.backup_key; без него копии не отправляются
    BACKUP_ENCRYPTION_KEY: SecretStr | None = None
    BACKUP_HOUR: int = 3                                   # час по Варшаве, с которого бот отправляет копию
    BACKUP_EVERY_DAYS: int = 3                             # как часто присылать копию (вручную: /backup в любой момент)

    # 9a. Сколько клиентов показывать на одной странице списка «Клиенты» в админ-панели
    CLIENTS_PAGE_SIZE: int = 8

    # 10. Фоновая проверка: окончание пауз и повтор неудачных ответов
    MAINTENANCE_INTERVAL_SEC: float = 180.0

    # 10a. Сжатие длинной истории (шаг 8.1): реплики, вышедшие из окна, превращаются в краткую сводку
    SUMMARY_ENABLED: bool = True
    HISTORY_WINDOW: int = 16            # сколько последних реплик модель видит целиком
    HISTORY_HARD_LIMIT: int = 40        # потолок реплик в запросе, даже если сжатие давно не удавалось
    SUMMARY_BATCH_MIN: int = 8          # сжимаем, когда за окном накопилось не меньше стольких новых реплик (экономит запросы)
    SUMMARY_MAX_ROWS_PER_RUN: int = 40  # за один проход в сводку берём не больше стольких реплик
    SUMMARY_MAX_CHARS: int = 1500       # предельная длина сводки
    MAX_USER_TEXT_CHARS: int = 6000     # больше символов от клиента за один ход (письмо, склейка сообщений) в модель не уходит: защита расходов
    SUMMARY_MODEL: str | None = None    # модель для сжатия; по умолчанию та же, что для ответов

    # 11. Почта (шаг 7): Gmail по IMAP/SMTP с паролем приложения Google. Пока адрес и пароль не заданы, почтовый модуль выключен.
    GMAIL_ADDRESS: str | None = None
    GMAIL_APP_PASSWORD: SecretStr | None = None
    IMAP_HOST: str = "imap.gmail.com"
    IMAP_PORT: int = 993
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 465
    GMAIL_DRAFTS_FOLDER: str = "[Gmail]/Drafts"
    GMAIL_SPAM_FOLDER: str = "[Gmail]/Spam"   # запасное имя, если папку «Спам» не удалось найти по флагу \Junk
    # Проверять и папку «Спам»: Gmail часто отправляет туда письма новых клиентов. Защита от настоящего спама: ограничение числа
    # черновиков из спама в сутки и пометка в карточке владельцу
    EMAIL_CHECK_SPAM: bool = True
    EMAIL_MAX_SPAM_DRAFTS_PER_DAY: int = 10
    EMAIL_POLL_INTERVAL_SEC: float = 60.0
    EMAIL_MAX_BODY_CHARS: int = 6000
    EMAIL_MAX_DRAFTS_PER_SENDER_PER_DAY: int = 10

    @property
    def admin_ids(self) -> list[int]:
        """Все админы: главный (ADMIN_TELEGRAM_ID) первым, затем дополнительные без повторов."""
        ids = [self.ADMIN_TELEGRAM_ID]
        for value in self.ADMIN_TELEGRAM_IDS.replace(";", ",").split(","):
            value = value.strip()
            if value.lstrip("-").isdigit() and int(value) not in ids:
                ids.append(int(value))
        return ids

    @property
    def email_enabled(self) -> bool:
        return bool(self.GMAIL_ADDRESS and self.GMAIL_APP_PASSWORD)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()
