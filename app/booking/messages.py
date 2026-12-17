"""Тексты клиенту об отмене и переносе записи по инициативе владельца: модель упаковывает выбранную причину в вежливое
сообщение на языке клиента. Если модель недоступна или исказила время, уходит шаблон."""
import logging
import re
from datetime import timedelta

from app.config import settings
from app.core.timeutils import as_utc, now_utc
from app.db import repository as repo

log = logging.getLogger(__name__)

# код кнопки -> (подпись на кнопке, причина для сообщения и для записи; пустая строка = причину не называем)
REASONS = {
    "fm": ("Форс-мажор", "форс-мажорные обстоятельства"),
    "na": ("Специалист недоступен", "специалист недоступен в это время"),
    "pl": ("Изменились планы агентства", "изменились планы агентства"),
    "no": ("Без причины", ""),
}

TEMPLATES = {
    "cancel": {
        "ru": "Здравствуйте! К сожалению, Ваша запись на {old} отменена. Если хотите выбрать другое время, напишите нам.",
        "uk": "Вітаю! На жаль, Ваш запис на {old} скасовано. Якщо хочете обрати інший час, напишіть нам.",
        "pl": "Dzień dobry! Niestety Pana/Pani wizyta {old} została odwołana. Jeśli chce Pan/Pani wybrać inny termin, proszę napisać.",
        "en": "Hello! Unfortunately your appointment on {old} has been cancelled. If you'd like to pick another time, just write to us.",
    },
    "move": {
        "ru": "Здравствуйте! Предлагаем перенести Вашу запись с {old} на {new}. Подойдёт ли Вам это время?",
        "uk": "Вітаю! Пропонуємо перенести Ваш запис з {old} на {new}. Чи підійде Вам цей час?",
        "pl": "Dzień dobry! Proponujemy przenieść wizytę z {old} na {new}. Czy ten termin Panu/Pani odpowiada?",
        "en": "Hello! We'd like to move your appointment from {old} to {new}. Does that time work for you?",
    },
}

_LANG_NAMES = {"ru": "русский (на «Вы»)", "uk": "украинский (на «Ви»)", "pl": "польский (форма Pan/Pani)", "en": "английский"}

_SYSTEM = (
    "Ты пишешь клиенту короткое сообщение от имени агентства. 2-3 предложения, вежливо и по-человечески, без Markdown и списков. "
    "Используй ТОЛЬКО переданные факты. Не придумывай подробности, причины, сроки, компенсации и обещания. Если причина не указана, "
    "причину не называй. Время назови в точности так, как оно передано. Для отмены предложи выбрать другое время, написав нам. "
    "Для переноса назови старое и новое время и спроси, подходит ли новое. Верни только текст сообщения."
)


GREETING_GAP = timedelta(hours=2)    # если последнее сообщение в диалоге было раньше, чем два часа назад, здороваемся снова
_GREETING = re.compile(r"^\s*(?:Здравствуйте|Добрый\s+(?:день|вечер)|Доброго\s+дня|Добрий\s+день|Вітаю|Dzień\s+dobry|Dobry\s+wieczór|Hello|Hi)\W*", re.IGNORECASE)


def strip_greeting(text: str) -> str:
    """Убирает приветствие в начале: в живом диалоге второе «Здравствуйте» через пару минут выглядит неестественно."""
    cut = _GREETING.sub("", text, count=1).lstrip()
    return cut[:1].upper() + cut[1:] if cut else text


async def greeting_needed(uid: str) -> bool:
    _, last = await repo.get_conversation_state(uid)
    return last is None or now_utc() - as_utc(last) >= GREETING_GAP


def template(kind: str, language: str | None, greet: bool = True, **fmt) -> str:
    table = TEMPLATES[kind]
    text = table.get(language or "ru", table["ru"]).format(**fmt)
    return text if greet else strip_greeting(text)


async def compose_client_message(kind: str, *, language: str | None, old: str, new: str | None = None, reason: str = "",
                                 greet: bool = True) -> str:
    """kind: cancel | move. old/new: время в виде «ДД.ММ ЧЧ:ММ»."""
    fallback = template(kind, language, greet=greet, old=old, new=new or "")
    try:
        from app.core import llm_engine
        facts = {"тип": "отмена записи" if kind == "cancel" else "перенос записи", "язык ответа": _LANG_NAMES.get(language or "ru", "русский"),
                 "время записи": old, "причина": reason or "не указана"}
        if new:
            facts["новое время"] = new
        if not greet:
            facts["приветствие"] = "не здоровайся: диалог уже идёт, начни сразу с сути"
        response = await llm_engine.openai_client.chat.completions.create(
            model=settings.OPENAI_MODEL, **llm_engine.model_params(settings.OPENAI_MODEL, 0.3),
            messages=[{"role": "system", "content": _SYSTEM}, {"role": "user", "content": "\n".join(f"{k}: {v}" for k, v in facts.items())}])
        text = (response.choices[0].message.content or "").replace("**", "").strip()
        if not greet:
            text = strip_greeting(text)
    except Exception:
        log.exception("Не удалось составить сообщение клиенту моделью, используем шаблон")
        return fallback
    # Время обязано совпасть буквально: иначе клиенту уйдёт неверная дата
    if not text or len(text) > 700 or old not in text or (new and new not in text):
        return fallback
    return text
