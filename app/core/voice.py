import asyncio
import io
import logging

from openai import AsyncOpenAI, BadRequestError
from app.config import settings
from app.db import repository as repo

log = logging.getLogger(__name__)

# Отдельный клиент для расшифровки голосовых
# Таймаут: без него расшифровка может висеть до 10 минут (значение библиотеки по умолчанию), а клиент всё это время ждёт
openai_client = AsyncOpenAI(
    api_key=settings.OPENAI_API_KEY.get_secret_value(),
    timeout=60.0,
    max_retries=1
)


WHISPER_LANGUAGES = {"ru", "uk", "pl", "en"}


async def fetch_with_retries(fetch, attempts: int = 3, per_try_sec: float = 30.0):
    """Скачивание голосового у Telegram иногда обрывается (у самого Telegram бывают сбои). Три попытки с паузой вместо одного обрыва."""
    for number in range(1, attempts + 1):
        try:
            return await asyncio.wait_for(fetch(), per_try_sec)
        except Exception:
            if number == attempts:
                raise
            log.warning("Не удалось получить голосовое (попытка %d из %d), повторяю", number, attempts)
            await asyncio.sleep(2 * number)


async def dialogue_language(uid: str) -> str | None:
    """Язык, на котором клиент уже общался с ботом. Без подсказки Whisper принимает русскую речь с польскими словами за польский и
    выдаёт польский текст. У нового клиента язык ещё не известен (в базе стоит значение по умолчанию), поэтому подсказки нет."""
    count, _ = await repo.get_conversation_state(uid)
    user = await repo.get_user(uid)
    return user.language if count and user and user.language in WHISPER_LANGUAGES else None


async def transcribe_audio_bytes(audio_bytes: bytes, language: str | None = None) -> str:
    """
    Принимает аудиофайл в виде байтов (из Telegram/Instagram),
    создает файл в оперативной памяти (без мусора на диске)
    и расшифровывает его в текст через Whisper API.
    """
    # 1. Создаем виртуальный файл в оперативной памяти (RAM) через io.BytesIO
    audio_file = io.BytesIO(audio_bytes)

    # OpenAI требует, чтобы у файла было имя с расширением (например, .ogg для Telegram)
    audio_file.name = "voice_message.ogg"

    # 2. Передаем аудио в модель расшифровки с подсказкой специфических терминов ниши
    # language передаём только когда язык диалога уже известен: принудительный "ru" для всех портит польскую и украинскую речь
    options = {**({"language": language} if language in WHISPER_LANGUAGES else {}),
               "prompt": "Карта побыту, ужонд, децизия, PESEL, Познань, кауция, воевода, легализация, umowa o pracę, ZUS."}
    try:
        transcript = await openai_client.audio.transcriptions.create(model=settings.VOICE_MODEL, file=audio_file, **options)
    except BadRequestError:
        # Основная модель не приняла запрос (например, параметр подсказки): повторяем на запасной, файл читаем с начала
        if not settings.VOICE_FALLBACK_MODEL or settings.VOICE_FALLBACK_MODEL == settings.VOICE_MODEL:
            raise
        log.warning("Модель %s отклонила запрос, расшифровываю моделью %s", settings.VOICE_MODEL, settings.VOICE_FALLBACK_MODEL)
        audio_file.seek(0)
        transcript = await openai_client.audio.transcriptions.create(model=settings.VOICE_FALLBACK_MODEL, file=audio_file, **options)

    return transcript.text