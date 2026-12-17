from typing import Optional

from datetime import datetime, timedelta

from app.config import settings
from app.core.timeutils import as_utc
from app.knowledge.business_data import (
    find_client_by_email, find_client_by_telegram_id, find_client_in_business_crm, is_old_client, normalize_phone,
)

# Заголовок и описание клиента для админ-панели. Собираются кодом из досье и CRM, без вызова модели.
# Все бизнес-специфичные поля (фирма, ЧП, услуга) подставляются только здесь: для бота под другой бизнес
# достаточно заменить эти две функции.


FACT_LABELS = {
    "target_service": "Услуга",
    "status_in_poland": "Статус в Польше",
    "city": "Город",
    "company": "Фирма / ЧП",
    "important_details": "Детали",
}


LANGUAGE_LABELS = {"ru": "русский", "uk": "украинский", "pl": "польский", "en": "английский"}


def format_facts(facts: dict) -> str:
    """Факты из досье читаемым списком для карточки владельцу (вместо сырого вывода словаря Python)."""
    lines = [f"• {label}: {facts[key]}" for key, label in FACT_LABELS.items() if facts.get(key)]
    if facts.get("chat_language") in LANGUAGE_LABELS:
        lines.append(f"• Язык общения: {LANGUAGE_LABELS[facts['chat_language']]}")
    return "\n".join(lines) or "• Фактов о клиенте пока нет"


def find_crm_row(user) -> Optional[dict]:
    """Строка CRM, соответствующая клиенту: ищем по подтверждённому номеру, номеру из БД, названному номеру и старым номерам."""
    if getattr(user, "channel", "telegram") == "email":
        by_email = find_client_by_email(user.external_id)
        if by_email:
            return by_email
    by_telegram = find_client_by_telegram_id(user.external_id)
    if by_telegram:
        return by_telegram
    candidates = [user.verified_phone, user.phone, user.verification_requested_phone,
                  *(user.dossier or {}).get("previous_phones", [])]
    for phone in candidates:
        row = find_client_in_business_crm(phone)
        if row:
            return row
    return None


def is_identity_verified(user, crm_row: Optional[dict]) -> bool:
    return bool(crm_row and user.verified_phone and normalize_phone(crm_row.get("phone")) == user.verified_phone)


def client_stage(user, crm_row: Optional[dict], verified: bool, now: datetime, just_verified: bool = False) -> str:
    """Кто пишет: lead (не привязан к базе), new_client (личность подтверждена не более NEW_CLIENT_DAYS дней назад)
    или existing (действующий клиент). Новому уместно предложить консультацию, действующему нужен только ответ на вопрос."""
    if not crm_row or not verified:
        return "lead"
    if is_old_client(crm_row):
        return "existing"
    if just_verified:
        return "new_client"
    verified_at = getattr(user, "verified_at", None)
    if verified_at is None:      # подтверждён до появления этой отметки: давний клиент
        return "existing"
    return "new_client" if as_utc(now) - as_utc(verified_at) <= timedelta(days=settings.NEW_CLIENT_DAYS) else "existing"


def number_to_verify(user, crm_row: Optional[dict]) -> Optional[str]:
    """Номер, который можно подтвердить кнопкой: тот, что клиент назвал и который нашёлся в CRM."""
    if crm_row and not is_identity_verified(user, crm_row):
        return normalize_phone(crm_row.get("phone")) or None
    return None


def business_label(user, crm_row: Optional[dict]) -> str:
    """«ЧП «Название»», «Название» (компания) или пусто для частного лица."""
    dossier = user.dossier or {}
    client_type = (crm_row or {}).get("client_type", "").strip()
    company = (crm_row or {}).get("company_name", "").strip() or (dossier.get("company") or "").strip()
    if client_type.lower() in ("физлицо", "физическое лицо", ""):
        client_type = ""
    prefix = "ЧП" if client_type.upper() == "ЧП" else ""
    if prefix and company:
        return f"{prefix} «{company}»"
    return prefix or (f"«{company}»" if company else "")


def client_title(user, crm_row: Optional[dict]) -> str:
    verified = is_identity_verified(user, crm_row)
    name = user.name or (crm_row.get("client_name") if crm_row and verified else None) or f"Клиент {user.external_id}"
    business = business_label(user, crm_row)
    return f"{name} · {business}" if business else name


def client_description(user, crm_row: Optional[dict]) -> str:
    """Короткое описание в одну-две строки, чтобы сразу понять, о ком речь."""
    dossier = user.dossier or {}
    parts = []

    service = dossier.get("target_service") or (crm_row or {}).get("service_name")
    if service:
        parts.append(f"Услуга: {service}")
    if crm_row and crm_row.get("current_stage"):
        parts.append(f"Этап: {crm_row['current_stage']}")
    for label, key in (("Город", "city"), ("Статус в Польше", "status_in_poland"), ("Детали", "important_details")):
        if dossier.get(key):
            parts.append(f"{label}: {dossier[key]}")

    text = " · ".join(parts) or "Пока нет данных: клиент ещё не рассказал о себе."
    return text if len(text) <= 400 else text[:397] + "..."
