"""Журнал событий для отчёта владельцу: что произошло и когда. Запись никогда не должна ломать работу бота."""
import logging

from app.db import repository as repo

log = logging.getLogger(__name__)

# kind -> как называется в отчёте
EVENT_TITLES = {
    "bot_reply": "ответов бота",
    "hot_lead": "горячих лидов передано вам",
    "escalation": "клиентов, которым нужен живой менеджер",
    "unanswered": "вопросов, на которые в данных агентства не было ответа",
    "leak_blocked": "заблокированных утечек данных",
    "injection_attempt": "попыток подменить инструкции бота (письма и сообщения, бот им не последовал)",
    "owner_message": "сообщений клиентам от вас",
    "takeover": "перехватов диалога",
    "draft_sent": "черновиков отправлено",
    "draft_edited": "черновиков изменено вами",
    "draft_manual": "ответов, которые вы дали сами",
    "booking_reminder": "напоминаний клиентам о встрече",
    "lead_nudge": "напоминаний клиентам, которые замолчали после ответа",
}


async def record_event(kind: str, user_external_id: str | None = None, **data) -> None:
    try:
        await repo.create_event(kind, user_external_id, data)
    except Exception:
        log.exception("Не удалось записать событие %s", kind)
