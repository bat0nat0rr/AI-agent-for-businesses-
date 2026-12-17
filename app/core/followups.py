"""Сообщения клиенту по инициативе бота: напоминание о встрече и одно напоминание клиенту, который замолчал после ответа.

Бот в Telegram Business может писать клиенту только 24 часа после его последнего сообщения. Если отправка не удалась,
владелец получает готовый текст и отправляет его сам (app/core/manual_send.py). Оба шага запускает фоновая проверка."""
import logging
from datetime import datetime, timedelta

from app.booking.hours import BusinessHours, load_hours
from app.channels.base import ChannelAdapter
from app.config import settings
from app.core import pipeline, tools
from app.core.events import record_event
from app.core.manual_send import offer_manual_send
from app.core.notifications import notify_owner
from app.core.reply_mode import get_effective_mode
from app.core.timeutils import as_utc, now_utc, to_business_tz
from app.db import repository as repo

log = logging.getLogger(__name__)

# ---- НАПОМИНАНИЕ О ВСТРЕЧЕ ----

REMINDER_TEXTS = {
    "day": {
        "ru": "Здравствуйте! Напоминаем о консультации: {date}, в {time}. Если планы изменились, напишите, и мы перенесём встречу.",
        "uk": "Добрий день! Нагадуємо про консультацію: {date}, о {time}. Якщо плани змінилися, напишіть, і ми перенесемо зустріч.",
        "pl": "Dzień dobry! Przypominamy o konsultacji: {date}, o godz. {time}. Jeśli plany się zmieniły, proszę napisać, przełożymy spotkanie.",
        "en": "Hello! A reminder about your consultation: {date} at {time}. If your plans have changed, write to us and we will reschedule.",
    },
    "soon": {
        "ru": "Напоминаем: сегодня в {time} у Вас консультация. Ждём Вас.",
        "uk": "Нагадуємо: сьогодні о {time} у Вас консультація. Чекаємо на Вас.",
        "pl": "Przypominamy: dziś o godz. {time} ma Pan/Pani konsultację. Czekamy.",
        "en": "A reminder: your consultation is today at {time}. We look forward to seeing you.",
    },
}


def _lang(user) -> str:
    return user.language if user is not None and user.language in ("ru", "uk", "pl", "en") else "ru"


def reminder_stage(booking, now: datetime) -> str | None:
    """Какое напоминание пора отправить: «day» (за сутки), «soon» (за пару часов) или None.
    Запись, созданную позже порога, этим порогом не напоминаем: клиент только что сам выбрал это время."""
    start, created = as_utc(booking.start_at), as_utc(booking.created_at)
    left = start - now
    if left <= timedelta(0):
        return None
    soon, day = settings.BOOKING_REMINDER_SOON_HOURS, settings.BOOKING_REMINDER_DAY_HOURS
    if soon and left <= timedelta(hours=soon):
        return "soon" if created <= start - timedelta(hours=soon * 2) else None
    if day and left <= timedelta(hours=day):
        return "day" if created <= start - timedelta(hours=day + 6) else None
    return None


def _reminder_key(booking, stage: str) -> str:
    # В ключе время начала: после переноса записи напоминания о новом времени отправляются заново
    return f"bkrem:{booking.id}:{as_utc(booking.start_at):%Y%m%d%H%M}:{stage}"


async def send_booking_reminders(adapter: ChannelAdapter, now: datetime | None = None) -> int:
    """Напоминания о подтверждённых встречах. Возвращает число отправленных (ботом или карточкой владельцу)."""
    if not (settings.BOOKING_REMINDER_DAY_HOURS or settings.BOOKING_REMINDER_SOON_HOURS):
        return 0
    now = now or now_utc()
    bookings, _ = await repo.list_bookings(("confirmed",), upcoming=True, limit=200)
    done = 0
    for booking in bookings:
        stage = reminder_stage(booking, now)
        uid = booking.user_external_id
        if stage is None or "@" in uid or await repo.get_state(_reminder_key(booking, stage)):
            continue
        local = to_business_tz(booking.start_at)
        text = REMINDER_TEXTS[stage][_lang(await repo.get_user(uid))].format(date=f"{local:%d.%m}", time=f"{local:%H:%M}")
        outcome = await pipeline.send_proactive(adapter, uid, text)
        if outcome == "busy":
            continue        # клиент прямо сейчас переписывается с ботом: напомним на следующем круге
        if outcome != "sent":
            # Окно 24 часа закрыто или диалог ведёт владелец: готовый текст уходит владельцу
            if not await offer_manual_send(uid, text, purpose=f"напоминание о встрече {local:%d.%m} в {local:%H:%M}", booking_id=booking.id):
                continue
        await repo.set_state(_reminder_key(booking, stage), "1")
        await record_event("booking_reminder", uid, stage=stage, by="bot" if outcome == "sent" else "owner")
        done += 1
    return done


# ---- НАПОМИНАНИЕ ЗАМОЛЧАВШЕМУ КЛИЕНТУ ----

NUDGE_TEXTS = {
    "ru": "Здравствуйте! Вы недавно интересовались нашими услугами. Остались ли у Вас вопросы? Подскажу по документам, срокам и стоимости{book}.",
    "uk": "Добрий день! Ви нещодавно цікавилися нашими послугами. Чи залишилися у Вас запитання? Підкажу щодо документів, термінів і вартості{book}.",
    "pl": "Dzień dobry! Niedawno pytał(a) Pan/Pani o nasze usługi. Czy zostały jakieś pytania? Chętnie pomogę w sprawie dokumentów, terminów i kosztów{book}.",
    "en": "Hello! You recently asked about our services. Do you have any questions left? I can help with documents, timing and prices{book}.",
}
_BOOK_TAIL = {"ru": " или запишу на консультацию", "uk": " або запишу на консультацію", "pl": " albo umówię konsultację", "en": " or book a consultation"}

NUDGE_KEY = "lead_nudge"                # переключатель владельца: "on" / "off"
NUDGE_MIN_GAP_HOURS = 4.0               # в тот же день напоминаем не раньше чем через столько часов после сообщения клиента
_WINDOW_MARGIN = timedelta(minutes=15)  # запас до закрытия окна 24 часа


async def nudge_enabled() -> bool:
    stored = await repo.get_state(NUDGE_KEY)
    return stored == "on" if stored in ("on", "off") else settings.LEAD_NUDGE_ENABLED


async def set_nudge_enabled(enabled: bool) -> None:
    await repo.set_state(NUDGE_KEY, "on" if enabled else "off")


def nudge_window(last_client_at: datetime, hours: BusinessHours) -> tuple[datetime, datetime] | None:
    """Когда можно напомнить о себе: только в рабочее время и только пока бот ещё может писать (24 часа после сообщения клиента).
    Основной вариант: следующий день, от открытия до того часа, в который клиент писал накануне (написал в 15:00, напоминание
    на следующий день с открытия до 15:00). Если так не выходит (клиент писал ночью или рано утром), то в тот же день, в рабочее
    время и не раньше чем через NUDGE_MIN_GAP_HOURS. Если и так не выходит (следующий день выходной), напоминания нет."""
    last = as_utc(last_client_at)
    deadline = last + timedelta(hours=24) - _WINDOW_MARGIN
    local_day = to_business_tz(last).date()

    next_window = hours.window(local_day + timedelta(days=1))
    if next_window:
        start, end = as_utc(next_window[0]), min(as_utc(next_window[1]), deadline)
        if start < end:
            return start, end

    same_window = hours.window(local_day)
    if same_window:
        start = max(as_utc(same_window[0]), last + timedelta(hours=NUDGE_MIN_GAP_HOURS))
        end = min(as_utc(same_window[1]), deadline)
        if start < end:
            return start, end
    return None


def _hours() -> BusinessHours | None:
    try:
        return load_hours(settings.BOOKING_HOURS_FILE)
    except Exception:
        log.exception("Не удалось прочитать рабочие часы: напоминания замолчавшим клиентам не отправляются")
        return None


async def _is_silent_lead(uid: str, last_client_at: datetime) -> bool:
    user = await repo.get_user(uid)
    if user is None or user.verified_phone or repo.is_pause_active(user) or await repo.get_state(f"nudged:{uid}"):
        return False                 # действующий клиент, диалог ведёт владелец или уже напоминали
    if await repo.get_last_message_role(uid) != "assistant":
        return False                 # последнее слово не за ботом
    if await repo.get_pending_inbox(uid) or await repo.get_pending_chat_drafts(uid):
        return False                 # на сообщение клиента ещё готовится ответ
    if any(b.status in ("confirmed", "awaiting", "held") and as_utc(b.start_at) >= now_utc() for b in await repo.list_user_bookings(uid)):
        return False                 # клиент уже записан
    # Клиента передали владельцу или владелец писал ему сам: напоминание бота тут лишнее
    return not await repo.has_events_since(uid, ("hot_lead", "escalation", "unanswered", "takeover", "owner_message", "draft_manual"), last_client_at)


async def send_lead_nudges(adapter: ChannelAdapter, now: datetime | None = None) -> int:
    """Одно напоминание клиенту, который получил ответ и замолчал. Не больше одного раза на клиента."""
    if not await nudge_enabled():
        return 0
    hours = _hours()
    if hours is None:
        return 0
    now = now or now_utc()
    done = 0
    for uid, last_client_at in await repo.list_last_client_messages(now - timedelta(hours=24)):
        if "@" in uid:
            continue
        window = nudge_window(last_client_at, hours)
        if window is None or not (window[0] <= now < window[1]) or not await _is_silent_lead(uid, last_client_at):
            continue
        user = await repo.get_user(uid)
        lang = _lang(user)
        text = NUDGE_TEXTS[lang].format(book=_BOOK_TAIL[lang] if tools.get_booking_service() is not None else "")
        if await get_effective_mode(now) == "draft":
            # Режим «Черновики» (в полуавтономном режиме это всё рабочее время): напоминание уходит только с кнопки владельца
            chat_ref = await repo.get_last_chat_ref(uid)
            if not chat_ref:
                continue
            draft = await repo.create_chat_draft(uid, adapter.channel, chat_ref, "", text, [], {})
            delivered = await notify_owner(
                "Клиент получил ответ и больше не писал. Бот предлагает один раз напомнить о себе:\n\n"
                f"{text}\n\n👉 Отправьте как есть, исправьте текст или ответьте сами. Если не нажимать, клиенту ничего не уйдёт.",
                kind="chat_draft", user_external_id=uid, extra={"draft_id": draft.id})
            if not delivered:
                await repo.update_chat_draft(draft.id, status="closed")
                continue
            await repo.update_chat_draft(draft.id, preview_sent=True)
            outcome = "draft"
        else:
            outcome = await pipeline.send_proactive(adapter, uid, text)
            if outcome != "sent":
                continue             # занят, пауза или не удалось: попробуем на следующем круге, пока окно открыто
        await repo.set_state(f"nudged:{uid}", to_business_tz(now).date().isoformat())
        await record_event("lead_nudge", uid, by="bot" if outcome == "sent" else "draft")
        done += 1
    return done


def install(adapter: ChannelAdapter) -> None:
    """Подключить оба шага к фоновой проверке (вызывается из main.py, когда канал уже готов)."""
    from app.channels.telegram import maintenance
    maintenance.EXTRA_STEPS[:] = [step for step in maintenance.EXTRA_STEPS if step[0] not in ("напоминания о встречах", "напоминания замолчавшим клиентам")]
    maintenance.EXTRA_STEPS.append(("напоминания о встречах", lambda: send_booking_reminders(adapter)))
    maintenance.EXTRA_STEPS.append(("напоминания замолчавшим клиентам", lambda: send_lead_nudges(adapter)))
