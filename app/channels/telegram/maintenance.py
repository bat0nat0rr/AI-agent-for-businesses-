import asyncio
import logging
from typing import Awaitable, Callable

from app.config import settings
from app.core.heartbeat import beat, ping_external
from app.core.notifications import notify_owner, retire_cards
from app.core.pipeline import release_ready_rate_limited, retry_stalled_inbox
from app.core.report import send_weekly_report_if_due
from app.core.timeutils import to_business_tz
from app.db.repository import expire_pauses, get_due_pause_reminders, mark_pause_reminder, release_old_held

log = logging.getLogger(__name__)


async def send_pause_reminders() -> None:
    """Напоминания о конце временной паузы за 3 часа и за 1 час. Этап отмечаем только после доставки карточки."""
    for uid, hours, stage, until in await get_due_pause_reminders():
        await retire_cards(uid)      # предыдущее напоминание заменяется новым
        delivered = await notify_owner(
            f"Бот вернётся к диалогу в {to_business_tz(until):%d.%m %H:%M} (меньше чем через {hours} ч).\n\n"
            f"👉 Продлить паузу или оставить как есть?",
            kind="pause_reminder", user_external_id=uid)
        if delivered:
            await mark_pause_reminder(uid, stage)


# kick: как запустить обработку накопленных сообщений одного клиента (его даёт канал: Telethon или Telegram Business)
async def expire_due_pauses(kick: Callable[[str], Awaitable[bool]]) -> None:
    """Паузы, срок которых вышел: возвращаем клиентов боту и сообщаем владельцу (с кнопками продления)."""
    for uid in await expire_pauses():
        await retire_cards(uid)
        await notify_owner("Пауза закончилась: бот снова отвечает этому клиенту.",
                           kind="pause_expired", user_external_id=uid)
        await kick(uid)


async def _backup() -> None:
    from app.channels.telegram.admin_bot import send_backup_if_due
    await send_backup_if_due()


async def maintenance_tick(kick: Callable[[str], Awaitable[bool]]) -> list[str]:
    """Один круг фоновой проверки. Каждый шаг выполняется отдельно: сбой одного (например, Telegram не принял карточку) не отменяет
    остальные. Возвращает названия упавших шагов."""
    steps = (
        ("напоминания о конце пауз", send_pause_reminders),
        ("окончание пауз", lambda: expire_due_pauses(kick)),
        # Сообщения, оставшиеся в очереди после сбоя (до 3 попыток), повторяем без ожидания нового сообщения клиента
        ("повтор неотвеченных сообщений", lambda: retry_stalled_inbox(kick)),
        ("сообщения, ждавшие из-за лимита", lambda: release_ready_rate_limited(kick)),
        ("удержанные записи без ответа", release_old_held),
        ("копия базы", _backup),
        ("недельный отчёт", send_weekly_report_if_due),
    ) + tuple(EXTRA_STEPS)
    failed = []
    for title, step in steps:
        try:
            await step()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Сбой шага фоновой проверки: %s", title)
            failed.append(title)
    return failed


# Дополнительные шаги (напоминания о встречах и т.п.) добавляются сюда парами (название, функция без аргументов)
EXTRA_STEPS: list = []


async def maintenance_loop(kick: Callable[[str], Awaitable[bool]]) -> None:
    while True:
        try:
            await maintenance_tick(kick)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Сбой фоновой проверки")
        beat()  # «пульс» после каждого круга: если цикл завис, файл перестанет обновляться и healthcheck покажет сбой
        if settings.HEALTHCHECK_PING_URL:
            await asyncio.to_thread(ping_external)  # внешний пинг: при падении сервера он прекратится, и сервис напишет владельцу
        await asyncio.sleep(settings.MAINTENANCE_INTERVAL_SEC)
