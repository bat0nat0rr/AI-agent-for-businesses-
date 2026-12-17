import json
from contextvars import ContextVar
from datetime import date, datetime
from typing import Any, Awaitable, Callable, Dict

from app.booking.service import MEETING_FORMATS, BookingError, BookingService, format_title
from app.core.timeutils import BUSINESS_TZ, as_utc, human_date, human_when, now_utc, to_business_tz
from app.db import repository as repo


# 1. РЕАЛЬНЫЕ PYTHON-ФУНКЦИИ (То, что выполняется на твоем сервере)

async def check_available_slots(day_of_week: str) -> str:
    """Проверяет свободные часы для записи на консультацию в агентство."""
    # В реальном проекте здесь может быть запрос к Google Calendar API или базе бронирования
    schedule = {
        "понедельник": ["12:00", "15:30", "18:00"],
        "вторник": ["10:00", "14:00", "17:30"],
        "среда": ["11:00", "16:00"],
        "четверг": ["13:00", "15:00", "19:00"],
        "пятница": ["10:00", "12:30", "16:00"]
    }

    slots = schedule.get(day_of_week.strip().lower(), ["14:00", "17:00"])
    return json.dumps({
        "day": day_of_week,
        "available_slots": slots,
        "timezone": "Europe/Warsaw"
    }, ensure_ascii=False)


# 2. JSON-СХЕМЫ ИНСТРУМЕНТОВ (Паспорта функций для OpenAI)
# Для beta.chat.completions.parse инструменты обязаны быть strict: additionalProperties=False и все поля в required.
# Модели доступна только check_available_slots.

tools_schema = [
    {
        "type": "function",
        "function": {
            "name": "check_available_slots",
            "description": "Проверяет свободные часы у специалиста агентства на конкретный день недели для записи клиента.",
            "strict": True,
            "parameters": {
                "type": "object",
                "properties": {
                    "day_of_week": {
                        "type": "string",
                        "description": "День недели на русском языке (например: понедельник, вторник, среда, четверг, пятница)"
                    }
                },
                "required": ["day_of_week"],
                "additionalProperties": False
            }
        }
    }
]


# 2b. ЗАПИСЬ НА ВСТРЕЧИ. Сервис включается в main.py (BOOKING_BACKEND); пока его нет, модели доступна только заглушка выше.
_booking: BookingService | None = None
# Кто хочет знать о событиях записи (админ-бот шлёт карточки владельцу): listener(event, booking), event: booked|failed|accepted|declined
booking_listeners: list[Callable[[str, Any], Awaitable[None]]] = []


async def emit_booking_event(event: str, booking) -> None:
    await _emit(event, booking)


def set_booking_service(service: BookingService | None) -> None:
    global _booking
    _booking = service


def get_booking_service() -> BookingService | None:
    return _booking


async def _emit(event: str, booking) -> None:
    for listener in booking_listeners:
        try:
            await listener(event, booking)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Слушатель записей упал на событии %s", event)


def _strict(name: str, description: str, properties: dict) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description, "strict": True,
        "parameters": {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}}}


_FREE_SLOTS = _strict(
    "get_free_slots",
    "Свободное время для записи клиента, реальные данные календаря. Другого времени называть нельзя.",
    {"date_from": {"type": "string", "description": "Первый день поиска, формат YYYY-MM-DD (по текущей дате из системного промпта)"},
     "days": {"type": "integer", "description": "Сколько дней просмотреть, от 1 до 14"}})
_BOOK = _strict(
    "book_appointment",
    "Записать клиента на выбранное им время. Вызывай только когда клиент ясно назвал день и время из свободных и назвал имя.",
    {"client_name": {"type": "string", "description": "Имя клиента"},
     "contact": {"type": "string", "description": "Телефон клиента, если он сам его назвал или он есть в досье; иначе пустая строка (телефон не проси)"},
     "service": {"type": "string", "description": "Конкретная тема консультации, о которой клиент говорил в этом разговоре, например «замена водительских прав». Бери её из разговора, не пиши просто «консультация»; спрашивай клиента, только если темы в разговоре не было"},
     "meeting_format": {"type": "string", "enum": ["office", "online", "phone", "unknown"],
                        "description": "Формат встречи, который выбрал сам клиент: office (в офисе), online (видеосвязь), phone (по телефону). "
                                       "Если клиент формат ещё не называл, передай unknown: за клиента не выбирай"},
     "date": {"type": "string", "description": "День, YYYY-MM-DD"},
     "time": {"type": "string", "description": "Время начала, HH:MM, из списка свободных"}})
_RESCHEDULE = _strict(
    "reschedule_appointment",
    "Перенести УЖЕ СУЩЕСТВУЮЩУЮ запись клиента на другое время. Вызывай, когда клиент просит перенести или изменить запись и ясно назвал новый день и время из свободных. Имя и контакт не нужны.",
    {"date": {"type": "string", "description": "Новый день, YYYY-MM-DD"},
     "time": {"type": "string", "description": "Новое время начала, HH:MM, из списка свободных"}})
_CANCEL = _strict(
    "cancel_my_appointment",
    "Отменить запись клиента по его просьбе: запись удаляется из календаря. Вызывай, когда клиент ясно просит отменить запись. Для переноса используй reschedule_appointment.",
    {"reason": {"type": "string", "description": "Причина отмены со слов клиента, коротко; пустая строка, если он её не назвал"}})
_ANSWER = _strict(
    "answer_reschedule",
    "Клиент ответил на предложение владельца перенести запись на новое время. accepted=true — согласен, false — не устраивает.",
    {"accepted": {"type": "boolean", "description": "Согласен ли клиент на предложенное время"}})


# Канал, где ответ всегда уходит черновиком на проверку владельцу (почта): модель видит свободное время, но записывать, переносить
# и отменять не может. Иначе запись появлялась бы в календаре по письму, ответ на которое владелец ещё не отправил и может удалить.
# Значение действует в пределах одной задачи asyncio (один ход одного клиента), на параллельные ходы других клиентов не влияет
view_only: ContextVar[bool] = ContextVar("booking_tools_view_only", default=False)
_CHANGING_TOOLS = ("book_appointment", "reschedule_appointment", "cancel_my_appointment", "answer_reschedule")
# У клиента уже есть действующая запись: инструмент новой записи модели не показывается (значение на один ход, как view_only).
# На клиента одна запись; вторую модель не должна даже рассматривать, иначе просьба «запишите ещё» превращается в перенос
has_active_booking: ContextVar[bool] = ContextVar("client_has_active_booking", default=False)
SECOND_BOOKING_HINT = ("Новую запись не создавай. Скажи клиенту, что записаться на две консультации одновременно нельзя: новая запись возможна "
                       "после того, как пройдёт текущая; предложи перенести текущую, если так ему удобнее. Перенос (reschedule_appointment) "
                       "делай, только если клиент прямо просит перенести или согласился на перенос и выбрал время")
VIEW_ONLY_REFUSAL = ("В этом канале запись, перенос и отмену оформляет менеджер. Назови клиенту свободное время, попроси выбрать и напиши, "
                     "что запись оформит менеджер; не говори, что запись создана, перенесена или отменена")


def build_tools(has_awaiting_reschedule: bool = False) -> list[dict]:
    """Какие инструменты видит модель. Запись выключена — прежняя заглушка; ответ на перенос показываем только когда он ждёт ответа."""
    if _booking is None:
        return tools_schema
    if view_only.get():
        return [_FREE_SLOTS]
    booking = [] if has_active_booking.get() else [_BOOK]
    return [_FREE_SLOTS] + booking + [_RESCHEDULE, _CANCEL] + ([_ANSWER] if has_awaiting_reschedule else [])


def _ok(**data) -> str:
    return json.dumps(data, ensure_ascii=False)


async def _get_free_slots(date_from: str, days: int, uid: str | None = None) -> str:
    try:
        day = date.fromisoformat(date_from)
    except ValueError:
        return _ok(error="Неверная дата, нужен формат YYYY-MM-DD")
    today = to_business_tz(now_utc()).date()
    day = max(day, today)
    own = await _booking.movable_booking(uid) if uid is not None else None
    # ВСЕ свободные начала, не первые шесть; у клиента с записью его собственное время считается свободным (перенос на 10:30 при записи 10:00)
    slots = await _booking.free_slots(day, days=max(1, min(int(days), 14)), limit_per_day=0, for_booking=own.id if own else None)
    if not slots:
        return _ok(available={}, message="Свободного времени в этот период нет: предложи другие даты или передай менеджеру")
    labels = {d: human_date(datetime.fromisoformat(d).replace(tzinfo=BUSINESS_TZ)) for d in slots}
    return _ok(available=slots, day_names=labels, timezone=str(BUSINESS_TZ))


_NO_NAME = {"", "неизвестно", "неизвестный", "клиент", "unknown", "n/a", "-", "нет"}
_NO_TOPIC = {"", "консультация", "консультацию", "консультації", "консультація", "consultation", "konsultacja", "встреча", "запись", "зустріч",
             "wizyta", "spotkanie", "неизвестно", "не указана", "не указано"}


async def _book(uid: str, client_name: str, contact: str, service: str, date: str, time: str, hold: bool = False,
                meeting_format: str = "") -> str:
    if client_name.strip().lower() in _NO_NAME:
        return _ok(booked=False, reason="Имя клиента неизвестно", hint="Вежливо спроси, как к клиенту можно обращаться, и запиши после ответа")
    meeting_format = (meeting_format or "").strip().lower()
    if meeting_format and meeting_format not in MEETING_FORMATS:
        # Модель обязана передать формат; «unknown» значит, что клиент его не называл. Пустое значение бывает только у старых вызовов
        return _ok(booked=False, reason="Не выбран формат встречи",
                   hint="Спроси клиента, в каком формате ему удобно провести консультацию: в офисе, по видеосвязи или по телефону, "
                        "и запиши после ответа. Время за клиентом пока не закреплено")
    has_phone = len("".join(ch for ch in contact if ch.isdigit())) >= 7
    if len("".join(ch for ch in contact if ch.isdigit())) < 7 and "@" not in contact:
        # Телефон у клиента не выпрашиваем: связь с ним уже есть в том канале, где он пишет
        known = await repo.get_user(uid)
        contact = (known.phone if known and known.phone else "") or (uid if "@" in str(uid) else "Telegram (этот чат)")
    if service.strip().lower() in _NO_TOPIC:
        # Тема уже могла прозвучать: берём услугу, которую модель записала в досье по ходу разговора
        user = await repo.get_user(uid)
        topic = str(((user.dossier or {}).get("target_service") if user else "") or "").strip()
        if topic and topic.lower() not in _NO_TOPIC:
            service = topic
        else:
            return _ok(booked=False, reason="Не названа тема консультации",
                       hint="Посмотри в разговоре, о какой услуге шла речь, и запиши с этой темой; спроси клиента, только если темы в разговоре не было")
    try:
        start = datetime.fromisoformat(f"{date}T{time}").replace(tzinfo=BUSINESS_TZ)
    except ValueError:
        return _ok(error="Неверная дата или время, нужны YYYY-MM-DD и HH:MM")
    # Одна действующая запись на клиента: двойные записи путают и клиента, и владельца. Изменить запись может только менеджер
    existing = [b for b in (await repo.list_user_bookings(uid)) if b.status in ("confirmed", "awaiting", "held") and as_utc(b.start_at) >= now_utc()]
    if existing:
        return _ok(booked=False, reason=f"У клиента уже есть действующая запись: {human_when(existing[0].start_at)}",
                   hint=SECOND_BOOKING_HINT)
    try:
        booking = await _booking.book(uid, client_name, contact, service, start, hold=hold, meeting_format=meeting_format)
    except BookingError as exc:
        return _ok(booked=False, reason=str(exc), hint="Предложи другое время из get_free_slots")
    # После успешной записи бот один раз просит телефон: специалисту может понадобиться связаться с клиентом до встречи
    known = await repo.get_user(uid)
    done = "Запись создана. Назови клиенту дату без года" + (f" и формат встречи: {format_title(meeting_format)}" if format_title(meeting_format) else "")
    if not has_phone and not (known and known.phone):
        done += (". Телефона клиента нет: в этом же ответе один раз вежливо попроси номер телефона на случай, если специалисту "
                 "понадобится связаться с ним до встречи; если клиент не захочет его давать, не настаивай")
    if hold:   # время занято, а событие в календаре появится, когда ответ с записью реально уйдёт клиенту
        return _ok(booked=True, hold_id=booking.id, when=human_when(start), message=done)
    await _emit("failed" if booking.status == "failed" else "booked", booking)
    if booking.status == "failed":
        # Календарь не ответил: клиенту честно говорим, что менеджер подтвердит время сам
        return _ok(booked=False, reason="Не удалось записать автоматически, менеджер подтвердит время вручную")
    return _ok(booked=True, when=human_when(start), message=done)


async def _reschedule(uid: str, date: str, time: str, hold: bool = False) -> str:
    try:
        start = datetime.fromisoformat(f"{date}T{time}").replace(tzinfo=BUSINESS_TZ)
    except ValueError:
        return _ok(error="Неверная дата или время, нужны YYYY-MM-DD и HH:MM")
    bookings = [b for b in (await repo.list_user_bookings(uid)) if as_utc(b.start_at) >= now_utc()]
    if any(b.status == "awaiting" for b in bookings):
        return _ok(booked=False, reason="Менеджер уже предложил этому клиенту другое время и ждёт ответа",
                   hint="Спроси, согласен ли клиент на предложенное время; для ответа есть answer_reschedule")
    current = [b for b in bookings if b.status == "confirmed"]
    if not current:
        return _ok(booked=False, reason="У клиента нет подтверждённой записи для переноса",
                   hint="Если клиент хочет записаться, а не перенести, вызови book_appointment")
    old = current[0]
    if as_utc(old.start_at) == as_utc(start):
        return _ok(booked=False, reason="Запись уже стоит на это время", hint="Скажи клиенту, что запись уже на это время")
    if hold:      # режим «Черновики»: календарь меняем, когда владелец отправит ответ клиенту; время проверяем сейчас
        free = await _booking.free_slots(start.date(), days=1, limit_per_day=0, for_booking=old.id)
        if start.strftime("%H:%M") not in free.get(start.date().isoformat(), []):
            return _ok(booked=False, reason="Это время недоступно: занято или вне рабочих часов",
                       hint="Запись осталась на прежнем времени. Предложи другое время из get_free_slots")
        return _ok(booked=True, rescheduled=True, pending_move=True, move_booking_id=old.id, move_start=start.isoformat(),
                   when=human_when(start), previous=human_when(old.start_at),
                   message="Перенос оформляется вместе с отправкой этого ответа владельцем. Назови клиенту новую дату без года, "
                           "менеджера звать не нужно, needs_human_escalation не ставь")
    try:
        booking = await _booking.move(old.id, start)
    except BookingError as exc:
        return _ok(booked=False, reason=str(exc), hint="Запись осталась на прежнем времени. Предложи другое время из get_free_slots")
    await _emit("rescheduled", booking)
    return _ok(booked=True, rescheduled=True, when=human_when(start), previous=human_when(old.start_at),
               message="Запись перенесена. Назови клиенту новую дату без года")


async def _cancel_mine(uid: str, reason: str = "", hold: bool = False) -> str:
    if hold:      # режим «Черновики»: до решения владельца календарь не меняем
        return _ok(cancelled=False, reason="Отмену в этом режиме делает менеджер",
                   hint="Скажи, что просьба об отмене передана менеджеру, и поставь needs_human_escalation")
    bookings = [b for b in (await repo.list_user_bookings(uid)) if as_utc(b.start_at) >= now_utc() and b.status in ("confirmed", "awaiting")]
    if not bookings:
        return _ok(cancelled=False, reason="У клиента нет действующей записи", hint="Скажи, что действующей записи нет")
    booking = bookings[0]
    try:
        booking = await _booking.cancel(booking.id)
    except BookingError as exc:
        return _ok(cancelled=False, reason=str(exc), hint="Скажи, что запись пока не отменена и менеджер поможет; поставь needs_human_escalation")
    note = f"Отменено клиентом через бота: {reason.strip()[:200]}" if reason.strip() else "Отменено клиентом через бота"
    await repo.update_booking(booking.id, note=note)
    booking = await repo.get_booking(booking.id)
    await _emit("cancelled_by_client", booking)
    return _ok(cancelled=True, when=human_when(booking.start_at), message="Запись отменена. Сообщи об этом клиенту; при желании предложи записаться на другое время")


async def _answer(uid: str, accepted: bool) -> str:
    booking = await repo.get_awaiting_booking(uid)
    if not booking:
        return _ok(error="Нет предложенного переноса")
    try:
        if accepted:
            booking = await _booking.confirm_reschedule(booking.id)
        else:
            booking = await _booking.decline_reschedule(booking.id)
    except BookingError as exc:
        return _ok(done=False, reason=str(exc))
    await _emit("accepted" if accepted else "declined", booking)
    return _ok(done=True, accepted=accepted)


# Перенос и отмену в режиме «Черновики» делает менеджер. Старые вызовы без ключа draft считают черновиком любой ход с удержанием
def _draft(context: Dict[str, Any] | None) -> bool:
    context = context or {}
    return bool(context["draft"] if context.get("draft") is not None else context.get("hold"))


# 3. ДИСПЕТЧЕР ВЫЗОВОВ (Роутер функций)
async def execute_tool_call(tool_name: str, arguments: Dict[str, Any], context: Dict[str, Any] | None = None) -> str:
    """Диспетчер: принимает имя функции от OpenAI, запускает её на Python и возвращает результат.
    context: {"uid": id клиента}. Идентификатор клиента берётся из контекста, а не из аргументов модели."""
    uid = (context or {}).get("uid")
    try:
        if view_only.get() and tool_name in _CHANGING_TOOLS:      # модель назвала инструмент, которого в этом канале ей не показывали
            return _ok(booked=False, cancelled=False, done=False, reason=VIEW_ONLY_REFUSAL)
        if _booking is not None and uid is not None:
            if tool_name == "get_free_slots":
                return await _get_free_slots(uid=uid, **arguments)
            if tool_name == "book_appointment":
                return await _book(uid, hold=bool((context or {}).get("hold")), **arguments)
            if tool_name == "reschedule_appointment":
                return await _reschedule(uid, hold=_draft(context), **arguments)
            if tool_name == "cancel_my_appointment":
                return await _cancel_mine(uid, hold=_draft(context), **arguments)
            if tool_name == "answer_reschedule":
                return await _answer(uid, **arguments)
        if tool_name == "check_available_slots":
            return await check_available_slots(**arguments)
        return json.dumps({"error": f"Функция {tool_name} не найдена."}, ensure_ascii=False)
    except TypeError as exc:
        # Модель передала не те аргументы — возвращаем ей ошибку, а не роняем весь ответ клиенту
        return json.dumps({"error": f"Неверные аргументы: {exc}"}, ensure_ascii=False)
