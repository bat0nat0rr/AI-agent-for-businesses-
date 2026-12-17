"""Язык чата: основной язык клиента, на котором бот отвечает ему по умолчанию.

Определяется по первым содержательным сообщениям клиента и хранится в досье. Одно сообщение на другом языке установку не меняет
(бот отвечает на языке этого сообщения и возвращается к языку чата); меняют её только несколько полных сообщений подряд на другом
языке. Напоминания о встрече, сообщения по инициативе бота и подсказка для расшифровки голосовых берут язык клиента из users.language:
после фиксации туда пишется язык чата, а не язык последней реплики."""
from collections import Counter
from typing import Optional

LANGUAGES = ("ru", "uk", "pl", "en")
CHAT_KEY = "chat_language"        # зафиксированный язык чата
LOG_KEY = "language_log"          # языки последних содержательных сообщений клиента (служебное, модели не показывается)
SERVICE_KEYS = (CHAT_KEY, LOG_KEY)

FIX_AFTER = 3            # по скольким первым содержательным сообщениям фиксируется язык чата
SWITCH_AFTER = 3         # сколько полных сообщений подряд на другом языке меняют установку
MIN_LETTERS = 12         # короче этого реплика языка не показывает («Ok», «Район?», время, имя)
_LOG_SIZE = 5


def chat_language(dossier: Optional[dict]) -> Optional[str]:
    value = (dossier or {}).get(CHAT_KEY)
    return value if value in LANGUAGES else None


def is_substantive(text: Optional[str]) -> bool:
    """Сообщение, по которому можно судить о языке клиента: не короткая реплика и не служебная пометка системы. Расшифровку голосового
    не считаем: модель расшифровки сама иногда меняет язык речи."""
    text = (text or "").strip()
    if not text or text.startswith("["):
        return False
    return sum(ch.isalpha() for ch in text) >= MIN_LETTERS


def next_state(dossier: Optional[dict], user_text: Optional[str], detected: Optional[str]) -> dict:
    """Что записать в досье после хода: {} (ничего не изменилось) или новые значения журнала и языка чата.
    detected: язык, на котором бот ответил на это сообщение (для полного сообщения это язык самого сообщения)."""
    if detected not in LANGUAGES or not is_substantive(user_text):
        return {}
    current = chat_language(dossier)
    log = [item for item in (dossier or {}).get(LOG_KEY, []) if item in LANGUAGES]
    log = (log + [detected])[-_LOG_SIZE:]
    update: dict = {LOG_KEY: log}
    if current is None:
        if len(log) >= FIX_AFTER:
            counts = Counter(log[:FIX_AFTER]).most_common()
            # большинство из первых сообщений; при равенстве берём язык более позднего из них
            best = counts[0][1]
            leaders = {lang for lang, count in counts if count == best}
            update[CHAT_KEY] = next(lang for lang in reversed(log[:FIX_AFTER]) if lang in leaders)
    elif len(log) >= SWITCH_AFTER and len(set(log[-SWITCH_AFTER:])) == 1 and log[-1] != current:
        update[CHAT_KEY] = log[-1]
    return update
