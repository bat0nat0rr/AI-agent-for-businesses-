import re
from datetime import datetime

from app.core.timeutils import now_utc, to_business_tz

# Слова приветствия на ru / uk / pl / en. Окончания разрешены только там, где они реально встречаются.
_GREETING = (
    r"(?:"
    r"здравствуй(?:те)?|здрасти|приветствую|привет\w*|привіт\w*|вітаю|"
    r"добр(?:ый|ое|ого|ий|ой|ої)\s+(?:день|вечер|вечір|утро|ранок|ранку|ночи|ночі)|"
    r"доброго\s+(?:дня|ранку|вечора|времени\s+суток)|добрий\s+(?:день|вечір|ранок)|"
    r"dzień\s+dobry|dzien\s+dobry|dobry\s+(?:wieczór|wieczor|dzień|dzien)|dobrego\s+dnia|"
    r"cześć|czesc|witam\w*|hej|"
    r"hello|hi|hey|good\s+(?:morning|afternoon|evening|night|day)"
    r")"
)

# Только приветствия, привязанные к времени суток: их форму подбирает код по часам, а не модель.
# Нейтральные («Здравствуйте», «Привет», «Witam») от времени суток не зависят и остаются как есть.
_TIME_GREETING = (
    r"(?:"
    r"добр(?:ый|ое|ой)\s+(?:день|вечер|утро|ночи)|доброго\s+(?:дня|ранку|вечора)|"
    r"добрий\s+(?:день|вечір|ранок)|доброї\s+ночі|"
    r"dzień\s+dobry|dzien\s+dobry|dobry\s+(?:wieczór|wieczor)|"
    r"good\s+(?:morning|afternoon|evening|night)"
    r")"
)
_TIME_REPLY_RE = re.compile(rf"^(\s*)(?i:{_TIME_GREETING})\b")

# Приветствие клиента в начале любой строки склеенной пачки. Метка «[Голосовое сообщение]:» перед текстом допустима.
_CLIENT_GREETING_RE = re.compile(
    rf"^[\W_]{{0,3}}(?:\[[^\]\n]{{0,60}}\]:?\s*)?[\W_]{{0,3}}(?i:{_GREETING})\b",
    re.MULTILINE,
)

# Приветствие в начале ответа бота
_REPLY_GREETING_RE = re.compile(rf"^\s*(?i:{_GREETING})\b")

# Приветствие + необязательное имя (с заглавной буквы, за которым стоит знак препинания) + знаки препинания
_STRIP_RE = re.compile(
    rf"^\s*(?i:{_GREETING})\b"
    r"(?:\s*,?\s*[A-ZА-ЯІЇЄҐĄĆĘŁŃÓŚŹŻ][\w'’\-]+(?=\s*[!,.]))?"
    r"[\s!.,:;—\-]*"
)


def client_greeted(text: str) -> bool:
    return bool(_CLIENT_GREETING_RE.search(text))


def has_greeting_start(reply: str) -> bool:
    return bool(_REPLY_GREETING_RE.match(reply))


def needs_greeting(history_count: int, last_message_at: datetime | None, client_text: str,
                   now: datetime | None = None) -> bool:
    # 1. Самое первое сообщение за всю историю
    if history_count == 0 or last_message_at is None:
        return True
    # 2. Первое сообщение за сегодняшний календарный день (по времени бизнеса)
    now = now or now_utc()
    if to_business_tz(last_message_at).date() != to_business_tz(now).date():
        return True
    # 3. Клиент сам поздоровался
    return client_greeted(client_text)


# Формы по времени суток: ночь (0-5), утро (5-11), день (11-18), вечер (18-24). Время считается по часовому поясу бизнеса.
# Польский и английский «ночного» приветствия не имеют, ночью используется вечернее.
_GREETINGS = {
    "ru": ("Доброй ночи", "Доброе утро", "Добрый день", "Добрый вечер"),
    "uk": ("Доброї ночі", "Доброго ранку", "Добрий день", "Добрий вечір"),
    "pl": ("Dobry wieczór", "Dzień dobry", "Dzień dobry", "Dobry wieczór"),
    "en": ("Good evening", "Good morning", "Good afternoon", "Good evening"),
}


def greeting_for(language: str, now: datetime | None = None) -> str:
    hour = to_business_tz(now or now_utc()).hour
    part = 0 if hour < 5 else (1 if hour < 11 else (2 if hour < 18 else 3))
    return _GREETINGS.get(language, _GREETINGS["ru"])[part]


def strip_leading_greeting(reply: str) -> str:
    stripped = _STRIP_RE.sub("", reply, count=1)
    if not stripped.strip():
        return reply  # весь ответ состоял из приветствия — не оставляем клиента с пустым сообщением
    return stripped[0].upper() + stripped[1:]


# Страховка после модели: решение о приветствии принимает код, а не LLM
def apply_greeting_policy(reply: str, needs: bool, language: str, now: datetime | None = None) -> str:
    starts_with_greeting = has_greeting_start(reply)
    if needs and not starts_with_greeting:
        return f"{greeting_for(language, now)}! {reply}"
    if not needs and starts_with_greeting:
        return strip_leading_greeting(reply)
    if needs and starts_with_greeting:
        # Модель поздоровалась, но могла ошибиться со временем суток («Добрый день» в час ночи): подставляем верную форму
        return _TIME_REPLY_RE.sub(lambda m: m.group(1) + greeting_for(language, now), reply, count=1)
    return reply
