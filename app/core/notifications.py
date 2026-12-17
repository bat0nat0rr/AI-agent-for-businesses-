import asyncio
import logging
import re
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("owner_notifications")

# Функция, которая реально доставляет уведомление владельцу. Её регистрирует админ-бот при запуске (set_owner_sender).
# Модуль не импортирует каналы, поэтому ядро (роутер, движок) не зависит от конкретного способа доставки.
OwnerSender = Callable[[str, str, Optional[str], Optional[dict]], Awaitable[None]]
_sender: Optional[OwnerSender] = None


def set_owner_sender(sender: Optional[OwnerSender]) -> None:
    global _sender
    _sender = sender


# Убирает у владельца устаревшие карточки о паузе клиента (их регистрирует админ-бот): когда бот снова отвечает, они только путают
_retirer: Optional[Callable[[str], Awaitable[None]]] = None


def set_card_retirer(retirer: Optional[Callable[[str], Awaitable[None]]]) -> None:
    global _retirer
    _retirer = retirer


async def retire_cards(user_external_id: str) -> None:
    if _retirer is None:
        return
    try:
        await _retirer(user_external_id)
    except Exception:
        log.exception("Не удалось убрать устаревшие карточки клиента %s", user_external_id)


# Журнал переписки в теме клиента: после автоматического ответа бота владелец видит в теме, что написал клиент и что ушло.
# Функцию регистрирует админ-бот (если у владельца включена группа с темами); без неё вызов ничего не делает
TurnLogger = Callable[[str, str, str], Awaitable[None]]
_turn_logger: Optional[TurnLogger] = None


def set_turn_logger(logger: Optional[TurnLogger]) -> None:
    global _turn_logger
    _turn_logger = logger


async def log_turn(user_external_id: str, client_text: str, bot_text: str) -> None:
    if _turn_logger is None:
        return
    try:
        await asyncio.wait_for(_turn_logger(user_external_id, client_text, bot_text), timeout=20)   # запись в тему не задерживает ответы
    except Exception:
        log.exception("Не удалось записать ход диалога клиента %s в его тему", user_external_id)


# Закреплённая панель клиента в его теме: после хода диалога её текст обновляется (досье, статус, последние реплики).
# Функцию регистрирует админ-бот, если включена группа с темами; она сама откладывает и склеивает частые обновления
_panel_refresher: Optional[Callable[[str], None]] = None


def set_panel_refresher(refresher: Optional[Callable[[str], None]]) -> None:
    global _panel_refresher
    _panel_refresher = refresher


def refresh_panel(user_external_id: str) -> None:
    if _panel_refresher is None:
        return
    try:
        _panel_refresher(user_external_id)
    except Exception:
        log.exception("Не удалось запланировать обновление панели клиента %s", user_external_id)


# Единая точка уведомлений владельцу (горячий лид, эскалация, превышение лимита, старые сообщения, вложения, сбои,
# запрос подтверждения личности, пауза). Всегда пишет в лог; если админ-бот подключён, отправляет карточку с кнопками.
# Сбой доставки никогда не должен ломать ответ клиенту, поэтому исключения гасим.
_TECHNICAL = re.compile(r"needs_human_escalation|is_ready_for_manager|asks_about_own_case|unanswered_question|requested_\w+|dossier\w*|internal_reasoning|\b[a-z]+_[a-z_]+\b")
_INSTRUCTION = re.compile(r"^\s*(Установить|Установи|Установлю|Поставить|Поставь|Ставлю|Нужно поставить|Следует установить)\b", re.IGNORECASE)


def owner_reason(text: str | None) -> str:
    """Причина для карточки владельцу. Модель пишет её для себя и иногда добавляет служебную фразу («Установить needs_human_escalation=true»):
    такие предложения владельцу не нужны и сбивают с толку, поэтому вычёркиваем их."""
    sentences = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    kept = [s for s in sentences if s and not _TECHNICAL.search(s) and not _INSTRUCTION.match(s)]
    return " ".join(kept).strip() or "Вопрос клиента требует специалиста агентства."


async def notify_owner(
    text: str,
    *,
    kind: str = "info",
    user_external_id: str | None = None,
    extra: dict[str, Any] | None = None
) -> bool:
    """Возвращает True, только если карточка реально доставлена владельцу. Вызывающий код вправе помечать
    «запрос отправлен» лишь после этого, иначе потерянная карточка больше никогда не повторится."""
    # В лог попадает только тип события и клиент: тексты карточек содержат переписку, данные CRM и причины от модели,
    # а логи контейнера хранятся и копируются (персональные данные, RODO). Полный текст виден лишь при уровне DEBUG
    log.warning("[OWNER:%s] user=%s (%d симв.)", kind, user_external_id, len(text))
    log.debug("[OWNER:%s] полный текст: %s", kind, text)
    if _sender is None:
        return False
    try:
        await _sender(text, kind, user_external_id, extra)
        return True
    except Exception:
        log.exception("Не удалось доставить уведомление владельцу (kind=%s)", kind)
        return False
