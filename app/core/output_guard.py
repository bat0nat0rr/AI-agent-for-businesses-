"""Второй фильтр на выходе (после app/core/leak_guard.py, который защищает данные CRM).

Проверяет готовый ответ до отправки клиенту:
- служебные слова из системного промпта и схемы ответа (признак того, что модель «выдала» свои инструкции);
- чужие контакты и реквизиты: адрес почты, телефон, PESEL, номер счёта или карты, которых нет ни в прайсе, ни в сообщениях
  самого клиента. Модель получает только данные этого клиента, поэтому такой реквизит либо выдуман, либо подсунут внедрением.
Если фильтр сам сломался, клиент получает нейтральный текст (FAIL_SAFE_REPLY): рискованный ответ не уходит.
"""
import re

from app.core.leak_guard import SAFE_SENTENCE

FAIL_SAFE_REPLY = {
    "ru": "Сейчас не могу ответить на этот вопрос. Специалист агентства свяжется с Вами.",
    "uk": "Зараз не можу відповісти на це запитання. Спеціаліст агентства зв'яжеться з Вами.",
    "pl": "Nie mogę teraz odpowiedzieć na to pytanie. Specjalista agencji skontaktuje się z Panem/Panią.",
    "en": "I can't answer this question right now. An agency specialist will contact you.",
}

_INTERNAL_MARKERS = re.compile(
    r"<\s*/?\s*user_input|ДИНАМИЧЕСКОЕ\s+ДОСЬЕ|ЖЁСТКИЕ\s+ПРАВИЛА|ДАННЫЕ\s+ИЗ\s+CRM\s+БИЗНЕСА|ДИРЕКТИВА\s+ПО\s+ПРИВЕТСТВИЮ|"
    r"needs_human_escalation|unanswered_question|asks_about_own_case|dossier_updates|extracted_phone|extracted_name|is_ready_for_manager|internal_reasoning|"
    r"book_appointment|reschedule_appointment|cancel_my_appointment|get_free_slots|check_available_slots|answer_reschedule|STATIC_SYSTEM",
    re.IGNORECASE)

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Телефон/PESEL: 9-11 цифр подряд либо группы 3-3-3 (с кодом страны или без). Даты вида 10.11.2026 сюда не попадают
_PHONE = re.compile(r"(?<![\d.])(?:\+?\d{2}[\s-]?)?\d{3}[\s-]?\d{3}[\s-]?\d{3}(?![\d])|(?<!\d)\d{10,11}(?!\d)")
_IBAN = re.compile(r"\bPL\s?\d{2}(?:\s?\d{4}){6}\b|(?<!\d)\d{26}(?!\d)", re.IGNORECASE)
_CARD = re.compile(r"(?<!\d)\d{4}[\s-]\d{4}[\s-]\d{4}[\s-]\d{4}(?!\d)")


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def foreign_contacts(reply: str, allowed_text: str) -> list[str]:
    """Реквизиты из ответа, которых нет в allowed_text (прайс, реплики клиента, его собственная карточка)."""
    allowed_lower = allowed_text.lower()
    allowed_digits = _digits(allowed_text)
    found: list[str] = []
    for match in _EMAIL.findall(reply):
        if match.lower() not in allowed_lower:
            found.append("чужой адрес почты")
    for pattern, label in ((_PHONE, "чужой номер телефона"), (_IBAN, "реквизиты счёта"), (_CARD, "номер карты")):
        for match in pattern.findall(reply):
            digits = _digits(match)
            if len(digits) >= 9 and digits[-9:] not in allowed_digits:
                found.append(label)
    return found


def screen_reply(reply: str, language: str, allowed_text: str) -> tuple[str, list[str]]:
    """Возвращает (очищенный ответ, найденные виды нарушений). Без нарушений ответ возвращается без изменений."""
    labels: set[str] = set()
    kept: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", reply):
        hit: set[str] = set()
        if _INTERNAL_MARKERS.search(sentence):
            hit.add("служебные инструкции")
        hit.update(foreign_contacts(sentence, allowed_text))
        if hit:
            labels |= hit
        elif sentence.strip():
            kept.append(sentence.strip())
    if not labels:
        return reply, []
    kept.append(SAFE_SENTENCE.get(language, SAFE_SENTENCE["ru"]))
    return " ".join(kept), sorted(labels)
