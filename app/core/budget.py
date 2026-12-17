"""Общий суточный потолок ответов модели на весь бот: защита кошелька от толпы новых аккаунтов.

Лимиты «25 в час» и «60 в сутки» действуют на одного клиента, а бот отвечает любому, кто напишет на аккаунт: сотня новых
аккаунтов обошла бы их. Потолок считает ответы модели по всем клиентам и каналам за календарные сутки по Варшаве.
Когда он исчерпан, бот молчит (сообщения клиентов остаются в очереди), а владельцу приходит карточка с кнопкой «+N ответов»."""
from app.config import settings
from app.core.timeutils import business_today_iso
from app.db.repository import get_state, incr_state, set_state

BONUS_DAY_KEY = "global_bonus_day"
BONUS_KEY = "global_bonus"


def _used_key(day: str | None = None) -> str:
    return f"llm_replies:{day or business_today_iso()}"


def _notified_key() -> str:
    return f"global_limit_notified:{business_today_iso()}"


async def daily_limit() -> int:
    """Базовый потолок плюс разовое увеличение владельца (действует только в тот день, когда оно сделано)."""
    bonus = 0
    if await get_state(BONUS_DAY_KEY) == business_today_iso():
        bonus = int(await get_state(BONUS_KEY) or 0)
    return settings.GLOBAL_DAILY_REPLY_LIMIT + bonus


async def used_today() -> int:
    return int(await get_state(_used_key()) or 0)


async def has_budget() -> bool:
    return await used_today() < await daily_limit()


async def register_reply() -> int:
    """Учесть один ответ модели (вызывается движком при каждой генерации)."""
    return await incr_state(_used_key())


async def grant_bonus(step: int | None = None) -> int:
    """Кнопка владельца «+N ответов»: увеличивает потолок на сегодня. Возвращает новый потолок."""
    step = step or settings.GLOBAL_LIMIT_BONUS_STEP
    today = business_today_iso()
    current = int(await get_state(BONUS_KEY) or 0) if await get_state(BONUS_DAY_KEY) == today else 0
    await set_state(BONUS_DAY_KEY, today)
    await set_state(BONUS_KEY, str(current + step))
    return await daily_limit()


async def first_notification_today() -> bool:
    """True только при первом вызове за сутки: карточку «лимит исчерпан» владельцу шлём один раз, а не на каждое сообщение."""
    if await get_state(_notified_key()):
        return False
    await set_state(_notified_key(), "1")
    return True
