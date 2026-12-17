"""Проверки готового ответа модели перед отправкой клиенту: смесь языков и «записал», когда запись не создавалась.
Модель иногда ошибается в этом даже при чётких правилах в промпте, поэтому последнее слово за кодом."""
import re

_WORD = re.compile(r"[A-Za-zĄąĆćĘęŁłŃńÓóŚśŹźŻżА-Яа-яЁёІіЇїЄєҐґ]+")
_CYR = re.compile(r"[А-Яа-яЁёІіЇїЄєҐґ]")
_UK_ONLY = re.compile(r"[іїєґ]")
_SENTENCES = re.compile(r"(?<=[.!?…])\s+|\n+")
_ALLOWED_LATIN = {"pln", "zus", "pesel", "nfz", "ceidg", "krs", "jdg", "rodo", "udsc", "telegram", "whatsapp", "gmail", "gov", "okay", "ok"}


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCES.split(text or "") if s.strip()]


# Польские официальные термины, адрес и названия: бот по правилам пишет их латиницей внутри русского и украинского ответа,
# поэтому «польским предложением» они не считаются.
_PL_TERMS = {
    "umowa", "umowy", "umowę", "umowie", "pracę", "pracy", "praca", "zlecenie", "zlecenia", "dzieło", "karta", "karty", "kartę", "karcie",
    "pobytu", "pobyt", "urząd", "urzędu", "urzędzie", "decyzja", "decyzji", "decyzję", "wniosek", "wniosku", "załącznik", "załącznika",
    "odciski", "odcisków", "palców", "wezwanie", "wezwania", "meldunek", "meldunku", "najmu", "najem", "okazjonalnego", "okazjonalny",
    "tłumacz", "tłumacza", "przysięgły", "przysięgłego", "kaucja", "kaucji", "kaucję", "wielkopolski", "wojewódzki", "skarbowy",
    "księga", "księgi", "wieczysta", "wieczystej", "zaświadczenie", "zaświadczenia", "google", "meet", "lokal", "plac", "stare", "miasto",
    "demo", "ulica", "poznań", "poznaniu",
}
# Признаки русского, которых в украинском нет. Сильные: служебные и частые слова бота (совпадение слова целиком),
# начала слов и буквы ы, э, ъ, ё. Слабые: сочетания «ие», «ии», «ье» и окончания; одного слабого признака мало.
_RU_WORDS = {
    "и", "из", "ли", "что", "чтобы", "как", "какой", "какая", "какое", "какие", "какого", "каком", "какую", "или", "либо", "если", "когда",
    "тогда", "потом", "еще", "есть", "нет", "нужно", "нужен", "нужна", "можно", "только", "очень", "сейчас", "сегодня", "здесь", "где", "куда",
    "кто", "вот", "его", "их", "она", "они", "меня", "после", "между", "чем", "тоже", "также", "такой", "будет", "будут", "будем", "может",
    "можем", "могу", "хотите", "был", "была", "было", "спасибо", "пожалуйста", "здравствуйте", "хорошо", "подскажите", "напишите", "пришлите",
    "время", "стоит", "цена", "запись", "дней", "год", "года", "часов", "помочь", "помощь", "поможет", "вы",
    "сколько", "почему", "зачем", "потому", "смогу", "сможем", "сможете", "укажите", "принимаем", "входит", "должен", "должна",
    "удобно", "утро", "вечер", "ночи", "мне", "себя", "нельзя", "надо", "больше", "меньше", "лучше", "даже", "ничего", "всегда", "сразу",
    "дальше", "снова", "ваши", "вашего", "вашей", "наши", "мои", "свои", "ни",
}
_RU_STEMS = ("специал", "консультаци", "получ", "расс", "работ", "ответ", "вопрос", "встреч", "подтвержд", "сообщ", "связ", "свяж", "отправ",
             "сдела", "месяц", "недел", "бесплатн", "стоимост", "жительств", "понедельник", "вторник", "пятниц", "суббот", "воскресень",
             "январ", "феврал", "апрел", "июн", "июл", "сентябр", "октябр", "ноябр", "декабр", "клиент", "звонк", "позвон", "человек")
_RU_LETTERS = re.compile(r"[ыэъё]")
_RU_WEAK = re.compile(r"ие|ии|ье|тся$|(?<=..)ое$|(?<=..)ци[яюей]$")


def _names(sentence: str, words: list[str]) -> set[str]:
    """Слова с заглавной буквы не в начале предложения и обращение перед запятой («Артём, ...»): имена, их язык не показателен."""
    names = {w for w in words[1:] if w[0].isupper()}
    if words and words[0][0].isupper() and re.match(rf"\W*{re.escape(words[0])}\s*,", sentence):
        names.add(words[0])
    return names


def _russian_score(words: list[str], names: set[str]) -> int:
    """Сколько в предложении признаков русского языка: сильный признак считается за два, слабый за один."""
    score = 0
    for word in words:
        low = word.lower()
        if low in _RU_WORDS:
            score += 2
        elif word in names:
            continue                                    # имя или фамилия клиента в русском написании (Артём, Рыбаков) не признак
        elif low.startswith(_RU_STEMS) or _RU_LETTERS.search(low):
            score += 2
        elif _RU_WEAK.search(low):
            score += 1
    return score


def language_mix(reply: str, lang: str) -> str | None:
    """Возвращает описание проблемы, если в ответе есть предложение не на языке клиента. Одиночные польские термины допустимы."""
    for sentence in _sentences(reply):
        words = _WORD.findall(sentence)
        cyr_all = [w for w in words if _CYR.search(w)]
        cyr = [w for w in cyr_all if len(w) >= 3]
        if lang in ("ru", "uk"):
            # Польское предложение: много обычных польских слов и почти нет кириллицы. Термины и названия с заглавной буквы
            # (улица, город, учреждение) не считаем, короткие кириллические слова («Ви», «за», «чи») считаем.
            lat = [w for i, w in enumerate(words)
                   if not _CYR.search(w) and len(w) >= 3 and not w.isupper() and w.lower() not in _ALLOWED_LATIN
                   and w.lower() not in _PL_TERMS and not (i > 0 and w[0].isupper())]
            if len(lat) >= 4 and len(cyr_all) <= 1:
                return f"целое предложение на латинице (польском): {sentence[:70]}"
        if lang == "ru":
            # украинские буквы в русском слове (имена с заглавной буквы не считаем)
            if any(_UK_ONLY.search(w) for w in cyr if not w[0].isupper()):
                return f"украинские слова в русском ответе: {sentence[:70]}"
        if lang == "uk":
            # Русским предложение делают его собственные признаки, а не отсутствие букв і, ї, є, ґ: без них бывают и украинские фразы.
            # Предложение с украинскими буквами (кроме имён) не трогаем: одно русское слово в нём не повод ждать новый ответ.
            names = _names(sentence, words)
            ukrainian = any(_UK_ONLY.search(w.lower()) for w in cyr_all if w not in names)
            if not ukrainian and _russian_score(cyr_all, names) >= 2:
                return f"русское предложение в украинском ответе: {sentence[:70]}"
        if lang in ("pl", "en") and (len(cyr) >= 2 or any(not w[0].isupper() for w in cyr)):
            return f"кириллица в ответе на {lang}: {sentence[:70]}"
    return None


_BOOKING_WORD = r"(?:запис\w*|консультац\w*|встреч\w*|zapis\w*|wizyt\w*|termin\w*|appointment|booking)"
_SUCCESS_WORD = (r"(?:оформлен\w*|создан\w*|створен\w*|підтверджен\w*|подтвержден\w*|подтверждён\w*|потвержд\w*|успешно|успішно|"
                 r"potwierdzon\w*|zarezerwowan\w*|umówion\w*|zapisan\w*|confirmed|booked|scheduled|"
                 r"перенес\w*|перенёс\w*|переписан\w*|перенесен\w*|перенесл\w*|przeniesion\w*|przełożon\w*|rescheduled|moved)")
_EXISTING = (r"(?:уже\s+)?есть\s+(?:у\s+Вас\s+)?(?:активн\w+\s+)?запис\w+|у\s+Вас\s+(?:уже\s+)?(?:есть\s+)?(?:активн\w+\s+)?запис\w+|"
             r"Вы\s+(?:уже\s+)?записан\w+|masz\s+(?:już\s+)?zapis\w+|ma\s+Pan\w*\s+(?:już\s+)?(?:zapis|wizyt)\w+")
_CLAIM = re.compile(rf"{_BOOKING_WORD}[^.\n]{{0,70}}{_SUCCESS_WORD}|(?:записал\w*|оформил\w*)\s+Вас|{_EXISTING}", re.IGNORECASE)
_TIME = re.compile(r"\b(\d{1,2}):(\d{2})\b")


def _times(text: str) -> set[str]:
    return {f"{int(h):02d}:{m}" for h, m in _TIME.findall(text or "")}


def unbacked_booking_claim(reply: str, booked_this_turn: bool, active_times: set[str], has_active: bool) -> bool:
    """Ответ утверждает, что запись оформлена или подтверждена, а её нет. Исключение: речь о существующей записи клиента
    (все названные в ответе времена совпадают с временем его записи)."""
    if booked_this_turn or not _CLAIM.search(reply or ""):
        return False
    times = _times(reply)
    if not has_active:
        return True
    return bool(times) and not times <= active_times


_CANCEL_CLAIM = re.compile(
    rf"{_BOOKING_WORD}[^.\n]{{0,70}}(?:отменен\w*|отменён\w*|скасован\w*|odwołan\w*|anulowan\w*|cancel+ed)|"
    r"(?:отменил\w*|скасував\w*|odwołałem|odwołałam|anulowałem|anulowałam|cancel+ed)\s+(?:Вашу\s+|Вашу\s+|Pana\s+|Pani\s+|your\s+)?(?:запис\w*|wizyt\w*|zapis\w*|appointment|booking)",
    re.IGNORECASE)
_NEGATED = re.compile(r"\bне\s+(?:была\s+|буде\s+|був\s+)?(?:отмен|скасов)|\bnie\s+(?:zosta\w+\s+)?(?:odwoł|anul)|not\s+(?:been\s+)?cancel", re.IGNORECASE)


def unbacked_cancel_claim(reply: str, cancelled_this_turn: bool, has_active: bool) -> bool:
    """Ответ утверждает, что запись отменена, а у клиента она всё ещё действует и инструмент отмены в этом ходе не вызывался."""
    if cancelled_this_turn or not has_active or not _CANCEL_CLAIM.search(reply or ""):
        return False
    return not _NEGATED.search(reply)


CANCEL_HINT = ("Запись клиента в базе всё ещё действует: отмену делает только инструмент cancel_my_appointment, а перенос только reschedule_appointment. "
               "Нельзя говорить, что запись отменена или перенесена, пока инструмент не вернул успех в этом ходе. Если клиент ясно просит отменить запись, "
               "вызови cancel_my_appointment сейчас; если просит перенести и назвал время из свободных, вызови reschedule_appointment; иначе уточни, что именно он хочет.")
CANCEL_SAFE_REPLIES = {
    "ru": "Запись пока не отменена. Подтвердите, пожалуйста, что хотите её отменить, и я сразу это сделаю.",
    "uk": "Запис поки не скасовано. Підтвердьте, будь ласка, що хочете його скасувати, і я одразу це зроблю.",
    "pl": "Wizyta nie została jeszcze odwołana. Proszę potwierdzić, że chce Pan/Pani ją odwołać, a zrobię to od razu.",
    "en": "The appointment is not cancelled yet. Please confirm that you want to cancel it and I will do it right away.",
}


SAFE_REPLIES = {
    "ru": "Запись пока не оформлена. Подскажите, пожалуйста, как к Вам обращаться, телефон, тему консультации и удобные день и время, и я проверю свободные слоты.",
    "uk": "Запис поки не оформлено. Підкажіть, будь ласка, як до Вас звертатися, телефон, тему консультації та зручні день і час, і я перевірю вільні слоти.",
    "pl": "Wizyta nie została jeszcze zarezerwowana. Proszę podać imię, numer telefonu, temat konsultacji oraz dogodny dzień i godzinę, a sprawdzę wolne terminy.",
    "en": "The appointment is not booked yet. Please tell me your name, phone number, the topic of the consultation and a convenient day and time, and I will check the free slots.",
}

MIX_HINT = ("В предыдущем варианте ответа смешаны языки. Перепиши ответ ЦЕЛИКОМ на языке клиента ({language}): каждое предложение, "
            "включая встречный вопрос, на этом языке. Польские слова допустимы только как отдельные термины внутри предложения. Названия услуг из прайса тоже переведи на язык клиента (в польском и английском ответе не должно быть кириллицы).")
CLAIM_HINT = ("Проверь блок «ЗАПИСИ ЭТОГО КЛИЕНТА»: записи, которую ты назвал (или оформил), в базе нет. Нельзя говорить, что запись есть, оформлена или "
              "подтверждена, пока book_appointment не вернул booked=true в этом ходе. Прежние реплики о записи могли устареть: владелец мог отменить её. "
              "Если у клиента есть имя, контакт, тема, день и время из свободных, вызови book_appointment сейчас (при просьбе перенести существующую запись: reschedule_appointment). Иначе спроси недостающее.")
_REFUSAL = re.compile(r"к сожалению|нет\s+свободн|свободного\s+времени\s+нет|занят|недоступн|не\s+получится|на\s+жаль|зайнят|niestety|zajęt|"
                      r"unfortunately|not\s+available|fully\s+booked", re.IGNORECASE)


# Отказ из-за выходного звучит иначе, чем «занято». Учитывается только когда запрошенный день по календарю нерабочий
_CLOSED = re.compile(r"не\s+работа|выходн|нерабоч|при[её]м[ау]?\s+(?:нет|не\s+ведётся|не\s+ведется)|нет\s+при[её]ма|не\s+принима|"
                     r"не\s+працю|вихідн|неробоч|прийому\s+(?:немає|нема)|(?:немає|нема)\s+прийому|не\s+прийма|"
                     r"nieczynn|zamknięt|nie\s+pracuj|nie\s+przyjmuj|dzień\s+wolny|wolne\s+od\s+pracy|"
                     r"\bclosed\b|day\s+off|(?:don't|do\s+not|doesn't|does\s+not)\s+work", re.IGNORECASE)


def refuses(reply: str, closed_day: bool = False) -> bool:
    """Ответ отказывает клиенту в запрошенном времени. closed_day: в этот день агентство не работает по календарю."""
    return bool(_REFUSAL.search(reply or "")) or (closed_day and bool(_CLOSED.search(reply or "")))


SLOT_BUSY_HINT = ("Календарь: {when} ЗАНЯТО или вне рабочих часов. Свободное время в этот день: {free}. Скажи клиенту, что это время недоступно, "
                  "и предложи свободное из этого списка. На это время не записывай.")
SLOT_CLOSED_HINT = ("Календарь: {when}: в этот день агентство не работает (выходной или праздник). Не говори, что время занято. Скажи, что в этот день "
                    "приёма нет, и предложи ближайший рабочий день со свободным временем из блока свободного времени. На это время не записывай.")
SLOT_FREE_HINT = ("Календарь: {when} СВОБОДНО. Не говори, что оно занято. Продолжай запись: если не хватает имени, контакта или темы, спроси недостающее (то, что уже есть в досье клиента, не спрашивай), "
                  "иначе вызови book_appointment (если у клиента уже есть запись и он просит её перенести, вызови reschedule_appointment).")
BUSY_FALLBACK = {
    "ru": "К сожалению, {when} недоступно. Свободное время в этот день: {free}. Какое время Вам подходит?",
    "uk": "На жаль, {when} недоступно. Вільний час у цей день: {free}. Який час Вам підходить?",
    "pl": "Niestety, {when} jest niedostępne. Wolne godziny tego dnia: {free}. Która godzina Panu/Pani odpowiada?",
    "en": "Unfortunately, {when} is not available. Free times that day: {free}. Which time suits you?",
}
CLOSED_FALLBACK = {
    "ru": "К сожалению, {when} недоступно: в этот день агентство не работает. Какой другой день Вам подходит?",
    "uk": "На жаль, {when} недоступно: цього дня агентство не працює. Який інший день Вам підходить?",
    "pl": "Niestety, {when} jest niedostępne: tego dnia agencja nie pracuje. Jaki inny dzień Panu/Pani odpowiada?",
    "en": "Unfortunately, {when} is not available: the agency is closed that day. Which other day suits you?",
}
NO_FREE_TEXT = {"ru": "в этот день свободного времени нет", "uk": "у цей день вільного часу немає", "pl": "brak wolnych godzin tego dnia",
                "en": "no free times that day"}
LANGUAGE_NAMES = {"ru": "русский", "uk": "украинский", "pl": "польский", "en": "английский"}
