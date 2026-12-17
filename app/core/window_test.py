"""Проверочный режим «окно 24 часа закрыто»: отправка клиенту через Telegram Business искусственно не удаётся, но сообщение клиенту
НЕ уходит. Нужен, чтобы проверить запасной путь (готовый текст владельцу) без ожидания суток. Включается командой /window_test,
сам выключается через 20 минут, на боевом сервере не используется."""
from datetime import datetime, timedelta

from app.core.timeutils import now_utc
from app.db import repository as repo

KEY = "window_test_until"
DEFAULT_MINUTES = 20


async def is_active() -> bool:
    raw = await repo.get_state(KEY)
    if not raw:
        return False
    try:
        return now_utc() < datetime.fromisoformat(raw)
    except ValueError:
        return False


async def activate(minutes: int = DEFAULT_MINUTES) -> datetime:
    until = now_utc() + timedelta(minutes=minutes)
    await repo.set_state(KEY, until.isoformat())
    return until


async def deactivate() -> None:
    await repo.set_state(KEY, "")
