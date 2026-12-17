import html
import json
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Awaitable, Callable, Optional

from aiogram import Router
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from app.booking import messages
from app.booking.service import MEETING_FORMATS, BookingError, format_title
from app.core.manual_send import offer_manual_send
from app.channels.telegram.admin_views import button
from app.config import settings
from app.channels.telegram.admins import is_admin_id, msg_ref
from app.core import tools
from app.core.notifications import notify_owner
from app.core.timeutils import BUSINESS_TZ, as_utc, now_utc, to_business_tz
from app.db import repository as repo

log = logging.getLogger(__name__)
router = Router()

BOOKINGS_BUTTON = "📅 Записи"
REASONS = messages.REASONS
PAGE_SIZE = 8
MAX_DAYS_SHOWN = 8

# вкладка -> (название, статусы, upcoming)
TABS = {
    "up": ("📅 Предстоящие", ("confirmed",), True),
    "un": ("⏳ Не подтверждены", ("awaiting", "failed"), None),
    "past": ("✅ Прошедшие", ("confirmed",), False),
}
STATUS_TITLES = {"confirmed": "подтверждена", "awaiting": "ждём ответа клиента на перенос", "failed": "не записана в календарь",
                 "cancelled": "отменена"}


@dataclass
class BookingAdminHooks:
    # Написать клиенту от имени бота: (id клиента, текст) -> удалось ли отправить. Заполняется в main.py
    send_to_client: Optional[Callable[[str, str], Awaitable[bool]]] = None


hooks = BookingAdminHooks()

def _fmt(moment: datetime) -> str:
    return to_business_tz(moment).strftime("%d.%m %H:%M")


async def _language(uid: str) -> str | None:
    user = await repo.get_user(uid)
    return getattr(user, "language", None) if user else None


# Черновик сообщения клиенту (отмена или перенос) живёт в базе, пока владелец выбирает причину и проверяет текст
def _draft_key(booking_id: int) -> str:
    return f"bkdraft:{booking_id}"


async def _draft_get(booking_id: int) -> dict | None:
    raw = await repo.get_state(_draft_key(booking_id))
    return json.loads(raw) if raw else None


async def _draft_set(booking_id: int, draft: dict | None) -> None:
    await repo.set_state(_draft_key(booking_id), json.dumps(draft, ensure_ascii=False) if draft else "")


def _is_admin(callback: CallbackQuery) -> bool:
    user_id = callback.from_user.id if callback.from_user else None
    return is_admin_id(user_id)


def _service():
    return tools.get_booking_service()


# ---- ЭКРАНЫ ----

async def render_list(tab: str = "up", page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    tab = tab if tab in TABS else "up"
    title, statuses, upcoming = TABS[tab]
    first, total = await repo.list_bookings(statuses, upcoming=upcoming, limit=PAGE_SIZE, offset=0)
    pages = max(1, math.ceil(total / PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    rows_data, _ = await repo.list_bookings(statuses, upcoming=upcoming, limit=PAGE_SIZE, offset=page * PAGE_SIZE) \
        if page else (first, total)

    keyboard = [[button(("• " if key == tab else "") + name, "bkl", key, "0") for key, (name, _, _) in TABS.items()]]
    for booking in rows_data:
        icon = {"confirmed": "🟢", "awaiting": "⏳", "failed": "⚠️"}.get(booking.status, "•")
        keyboard.append([button(f"{icon} {_fmt(booking.start_at)} · {booking.client_name or 'клиент'}", "bko", str(booking.id))])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(button("◀️", "bkl", tab, str(page - 1)))
        nav.append(button(f"{page + 1}/{pages}", "noop"))
        if page < pages - 1:
            nav.append(button("▶️", "bkl", tab, str(page + 1)))
        keyboard.append(nav)

    head = f"<b>Записи: {title}</b>"
    if not rows_data:
        head += "\n\nПока пусто."
    elif tab == "un":
        head += "\n\n⏳ ждём ответа клиента на перенос, ⚠️ не удалось записать в календарь: нужно решение владельца."
    return head, InlineKeyboardMarkup(inline_keyboard=keyboard)


async def render_panel(booking_id: int, status: str = "") -> tuple[str, InlineKeyboardMarkup]:
    booking = await repo.get_booking(booking_id)
    if booking is None:
        return "Запись не найдена.", InlineKeyboardMarkup(inline_keyboard=[[button("◀️ К списку", "bkl", "up", "0")]])
    lines = [
        f"<b>Запись №{booking.id}</b>: {html.escape(STATUS_TITLES.get(booking.status, booking.status))}",
        f"🕒 {_fmt(booking.start_at)}–{to_business_tz(booking.end_at):%H:%M}",
        f"👤 {html.escape(booking.client_name or '—')}",
        f"📞 {html.escape(booking.contact or '—')}",
        f"🧾 {html.escape(booking.service or '—')}",
        f"📍 Формат: {format_title(booking.meeting_format) or 'не указан'}",
    ]
    if booking.status == "awaiting" and booking.proposed_start:
        lines.append(f"➡️ Предложено клиенту: {_fmt(booking.proposed_start)}")
    if booking.note:
        lines.append(f"📝 {html.escape(booking.note)}")
    if status:
        lines.append("\n" + html.escape(status))
    rows = []
    if booking.status in ("confirmed", "awaiting"):
        rows.append([button("🔁 Изменить время", "bkm", str(booking.id)), button("❌ Отменить запись", "bkc", str(booking.id))])
    if booking.status == "awaiting":
        rows.append([button("↩️ Снять бронь нового времени", "bkv", str(booking.id))])
    elif booking.status == "failed":
        rows.append([button("🔁 Предложить время клиенту", "bkm", str(booking.id)), button("🗑 Убрать", "bkcy", str(booking.id), "0")])
    rows.append([button("◀️ К списку", "bkl", "un" if booking.status in ("awaiting", "failed") else "up", "0")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def _edit(callback: CallbackQuery, text: str, keyboard: Optional[InlineKeyboardMarkup]) -> None:
    if callback.message is None:
        return
    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except Exception:
        log.info("Не удалось обновить экран записей (возможно, текст не изменился)")


# ---- ДЕЙСТВИЯ ----

async def cancel_booking(booking_id: int, notify_client: bool, text: str | None = None, note: str = "") -> str:
    service = _service()
    if service is None:
        return "⚠️ Запись выключена (BOOKING_BACKEND)."
    booking = await repo.get_booking(booking_id)
    if booking is None:
        return "Запись не найдена."
    try:
        await service.cancel(booking_id)
    except BookingError as exc:
        return f"❌ {exc}"
    if note:
        await repo.update_booking(booking_id, note=note)      # потом клиент спросит «почему?»: бот ответит по этой записи, а не выдумает
    if not notify_client:
        return "✅ Запись отменена."
    if hooks.send_to_client is None:
        return "✅ Запись отменена. ⚠️ Канал связи не подключён: клиенту напишите сами."
    text = text or messages.template("cancel", await _language(booking.user_external_id), greet=await messages.greeting_needed(booking.user_external_id),
                                     old=_fmt(booking.start_at))
    sent = await hooks.send_to_client(booking.user_external_id, text)
    if sent:
        return "✅ Запись отменена, клиенту написали."
    await offer_manual_send(booking.user_external_id, text, purpose=f"сообщить клиенту, что запись на {_fmt(booking.start_at)} отменена",
                            booking_id=booking_id)
    return ("✅ Запись отменена. ⚠️ Бот не смог написать клиенту (возможно, прошло более 24 часов): готовый текст пришёл отдельным "
            "сообщением, отправьте его сами.")


async def propose_move(booking_id: int, new_start: datetime, text: str | None = None) -> str:
    service = _service()
    if service is None:
        return "⚠️ Запись выключена (BOOKING_BACKEND)."
    booking = await repo.get_booking(booking_id)
    if booking is None:
        return "Запись не найдена."
    try:
        await service.propose_reschedule(booking_id, new_start)
    except BookingError as exc:
        return f"❌ {exc}"
    text = text or messages.template("move", await _language(booking.user_external_id), greet=await messages.greeting_needed(booking.user_external_id),
                                    old=_fmt(booking.start_at), new=_fmt(new_start))
    if hooks.send_to_client is None:
        await repo.update_booking(booking_id, status="confirmed", proposed_start=None)    # канала нет: время не держим
        return "⚠️ Канал связи не подключён: напишите клиенту сами."
    sent = await hooks.send_to_client(booking.user_external_id, text)
    if not sent:
        # Бот написать не смог, но владелец может со своего аккаунта: время остаётся придержанным, клиент ответит боту как обычно
        await offer_manual_send(
            booking.user_external_id, text, booking_id=booking_id,
            purpose=f"предложить клиенту перенести запись с {_fmt(booking.start_at)} на {_fmt(new_start)}. Новое время придержано; "
                    f"когда клиент ответит, бот это поймёт сам. Если не будете писать, снимите бронь кнопкой в записи")
        return ("⚠️ Бот не смог написать клиенту (возможно, прошло более 24 часов). Новое время придержано, готовый текст пришёл отдельным "
                "сообщением: отправьте его сами.")
    return f"📨 Клиенту предложено {_fmt(new_start)}. Ждём ответа: сообщим, когда он ответит."


# ---- ПРИЧИНА И ТЕКСТ СООБЩЕНИЯ КЛИЕНТУ ----

async def render_reasons(booking_id: int) -> tuple[str, InlineKeyboardMarkup]:
    draft = await _draft_get(booking_id)
    kind = (draft or {}).get("kind", "cancel")
    rows = [[button(label, "bkr", str(booking_id), code)] for code, (label, _) in REASONS.items()]
    rows = [rows[i][0:1] + (rows[i + 1][0:1] if i + 1 < len(rows) else []) for i in range(0, len(rows), 2)]
    rows.append([button("✍️ Свой текст", "bkr", str(booking_id), "own")])
    if kind == "cancel":
        rows.append([button("Отменить без сообщения клиенту", "bkcy", str(booking_id), "0")])
    rows.append([button("◀️ Назад", "bko", str(booking_id))])
    head = "Отмена записи. Что написать клиенту?" if kind == "cancel" else "Перенос записи. Что написать клиенту?"
    return head + "\nВыберите причину, текст составит бот, Вы проверите его перед отправкой.", InlineKeyboardMarkup(inline_keyboard=rows)


async def choose_reason(booking_id: int, code: str) -> tuple[str, InlineKeyboardMarkup]:
    draft = await _draft_get(booking_id)
    booking = await repo.get_booking(booking_id)
    if draft is None or booking is None or code not in REASONS:
        return await render_panel(booking_id, "Начните заново: выберите действие.")
    reason = REASONS[code][1]
    new_start = datetime.fromisoformat(draft["new_start"]) if draft.get("new_start") else None
    draft["reason"] = reason
    draft["text"] = await messages.compose_client_message(
        draft["kind"], language=await _language(booking.user_external_id), old=_fmt(booking.start_at),
        new=_fmt(new_start) if new_start else None, reason=reason, greet=await messages.greeting_needed(booking.user_external_id))
    await _draft_set(booking_id, draft)
    return await render_preview(booking_id)


async def render_preview(booking_id: int) -> tuple[str, InlineKeyboardMarkup]:
    draft = await _draft_get(booking_id)
    if not draft or not draft.get("text"):
        return await render_panel(booking_id, "Черновика нет: начните заново.")
    title = "отмена записи" if draft["kind"] == "cancel" else "перенос записи"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [button("🚀 Отправить", "bks", str(booking_id)), button("✏️ Редактировать", "bke", str(booking_id))],
        [button("◀️ Назад", "bko", str(booking_id))],
    ])
    return f"<b>Сообщение клиенту ({title})</b>\n\n{html.escape(draft['text'])}", keyboard


async def send_draft(booking_id: int) -> tuple[str, InlineKeyboardMarkup]:
    draft = await _draft_get(booking_id)
    if not draft or not draft.get("text"):
        return await render_panel(booking_id, "Черновика нет: начните заново.")
    if draft["kind"] == "cancel":
        status = await cancel_booking(booking_id, notify_client=True, text=draft["text"], note=draft.get("reason", ""))
    else:
        status = await propose_move(booking_id, datetime.fromisoformat(draft["new_start"]), text=draft["text"])
    await _draft_set(booking_id, None)
    return await render_panel(booking_id, status)


async def ask_for_text(callback: CallbackQuery, booking_id: int) -> None:
    """«Свой текст» и «Редактировать»: владелец отвечает (reply) на это сообщение, его текст уходит клиенту как есть после проверки."""
    if callback.message is None:
        return
    draft = await _draft_get(booking_id)
    if draft is None:
        await callback.message.answer("Начните заново: выберите действие в записи.")
        return
    current = f"\n\n<code>{html.escape(draft['text'])}</code>" if draft.get("text") else ""
    prompt = await callback.message.answer("✏️ Пришлите текст сообщения клиенту ОТВЕТОМ (reply) на это сообщение." + current)
    await repo.set_state(f"bkprompt:{msg_ref(prompt)}", str(booking_id))


async def _is_text_reply(message) -> bool:
    if not message.reply_to_message or not message.from_user or not is_admin_id(message.from_user.id):
        return False
    return bool(await repo.get_state(f"bkprompt:{msg_ref(message.reply_to_message)}"))


@router.message(_is_text_reply)
async def on_text_reply(message) -> None:
    booking_id = int(await repo.get_state(f"bkprompt:{msg_ref(message.reply_to_message)}"))
    draft = await _draft_get(booking_id)
    if draft is None:
        await message.answer("Черновик уже закрыт: начните заново.")
        return
    draft["text"] = (message.text or "").strip()
    draft["reason"] = draft.get("reason") or f"сообщение менеджера: {draft['text'][:200]}"
    await _draft_set(booking_id, draft)
    await repo.set_state(f"bkprompt:{msg_ref(message.reply_to_message)}", "")
    text, keyboard = await render_preview(booking_id)
    await message.answer(text, reply_markup=keyboard)


# ---- КНОПКИ ----

@router.callback_query(lambda c: (c.data or "").split(":", 1)[0] in {"bkl", "bko", "bkc", "bkcy", "bkm", "bkd", "bkt", "bkr", "bks", "bke", "bkv"})
async def on_booking_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback):
        await callback.answer()
        return
    parts_head = (callback.data or "").split(":")
    if parts_head[0] == "bke" or (parts_head[0] == "bkr" and parts_head[-1] == "own"):
        await callback.answer()
        await ask_for_text(callback, int(parts_head[1]))
        return
    await callback.answer()      # сразу: действие может идти до 25 секунд (бот «печатает» клиенту), Telegram такой ответ уже не примет
    parts = (callback.data or "").split(":")
    action = parts[0]
    try:
        text, keyboard = await _dispatch(action, parts[1:])
    except Exception:
        log.exception("Сбой действия записей %s", callback.data)
        if callback.message is not None:
            await callback.message.answer("⚠️ Не получилось, подробности в логе.")
        return
    await _edit(callback, text, keyboard)


async def _dispatch(action: str, args: list[str]) -> tuple[str, InlineKeyboardMarkup]:
    if action == "bkl":
        return await render_list(args[0], int(args[1]) if len(args) > 1 else 0)
    booking_id = int(args[0])
    if action == "bko":
        return await render_panel(booking_id)
    if action == "bkc":
        await _draft_set(booking_id, {"kind": "cancel", "new_start": None, "reason": "", "text": ""})
        return await render_reasons(booking_id)
    if action == "bkv":
        try:
            await _service().decline_reschedule(booking_id, note="перенос не отправлен клиенту")
            status = "↩️ Бронь нового времени снята, запись осталась прежней."
        except (BookingError, AttributeError) as exc:
            status = f"❌ {exc}"
        return await render_panel(booking_id, status)
    if action == "bkr":
        return await choose_reason(booking_id, args[1])
    if action == "bks":
        return await send_draft(booking_id)
    if action == "bkcy":
        status = await cancel_booking(booking_id, notify_client=args[1] == "1" if len(args) > 1 else False)
        return await render_panel(booking_id, status)
    service = _service()
    booking = await repo.get_booking(booking_id)
    if service is None or booking is None:
        return "Запись выключена или не найдена.", InlineKeyboardMarkup(inline_keyboard=[])
    minutes = int((as_utc(booking.end_at) - as_utc(booking.start_at)).total_seconds() // 60)
    if action == "bkm":
        today = to_business_tz(now_utc()).date()
        free = await service.free_slots(today, days=14, duration=minutes, limit_per_day=0, for_booking=booking_id)
        rows = [[button(datetime.fromisoformat(day).strftime("%a %d.%m"), "bkd", str(booking_id), day.replace("-", ""))]
                for day in list(free)[:MAX_DAYS_SHOWN]]
        rows.append([button("◀️ Назад", "bko", str(booking_id))])
        head = "Выберите день для переноса:" if free else "В ближайшие 2 недели свободного времени нет."
        return head, InlineKeyboardMarkup(inline_keyboard=rows)
    day = datetime.strptime(args[1], "%Y%m%d").date()
    if action == "bkd":
        free = await service.free_slots(day, days=1, duration=minutes, limit_per_day=0, for_booking=booking_id)
        times = free.get(day.isoformat(), [])
        rows = [[button(t, "bkt", str(booking_id), f"{args[1]}:{t.replace(':', '')}") for t in times[i:i + 4]]
                for i in range(0, len(times), 4)]
        rows.append([button("◀️ Другой день", "bkm", str(booking_id))])
        return f"Свободное время {day:%d.%m}:" if times else "На этот день времени не осталось.", InlineKeyboardMarkup(inline_keyboard=rows)
    if action == "bkt":
        new_start = datetime.combine(day, datetime.strptime(args[2], "%H%M").time(), tzinfo=BUSINESS_TZ)
        await _draft_set(booking_id, {"kind": "move", "new_start": as_utc(new_start).isoformat(), "reason": "", "text": ""})
        return await render_reasons(booking_id)
    return "Неизвестное действие.", InlineKeyboardMarkup(inline_keyboard=[])


# ---- УВЕДОМЛЕНИЯ ВЛАДЕЛЬЦУ О СОБЫТИЯХ ЗАПИСИ ----

_EVENT_TEXTS = {
    "booked": "Новая запись",
    "rescheduled": "Клиент перенёс запись (новое время ниже)",
    "cancelled_by_client": "Клиент сам отменил запись (из календаря удалена)",
    "failed": "Запись не попала в календарь, нужно вмешательство",
    "accepted": "Клиент согласился на перенос",
    "declined": "Клиента не устроило новое время, запись осталась прежней",
}


async def on_booking_event(event: str, booking) -> None:
    text = (f"{_EVENT_TEXTS.get(event, event)}\n\n🕒 {_fmt(booking.start_at)}\n👤 {html.escape(booking.client_name or '—')}\n"
            f"📞 {html.escape(booking.contact or '—')}\n🧾 {html.escape(booking.service or '—')}\n"
            f"📍 Формат: {format_title(getattr(booking, 'meeting_format', '')) or 'не указан'}")
    await notify_owner(text, kind="booking", user_external_id=booking.user_external_id, extra={"booking_id": booking.id})


def register_listener() -> None:
    if on_booking_event not in tools.booking_listeners:
        tools.booking_listeners.append(on_booking_event)


__all__ = ["router", "hooks", "render_list", "render_panel", "BOOKINGS_BUTTON", "register_listener", "timedelta"]


# ---- РУЧНАЯ ЗАПИСЬ: ПОШАГОВЫЙ ДИАЛОГ ----
# Менеджер договорился с клиентом сам: нажимает «Записать клиента» в панели, бот по очереди спрашивает имя, телефон, тему, дату и
# время; на каждый вопрос менеджер присылает одно сообщение (или жмёт кнопку). Занятое время бот не принимает и показывает свободное.
# Состояние диалога хранится на пару «чат + тема», ответы в других темах ему не мешают.

STEPS = ("name", "phone", "topic", "format", "date", "time")
QUESTIONS = {
    "name": "👤 Как зовут клиента?",
    "phone": "📞 Телефон клиента? (Если телефона нет, пришлите «-»: запись пойдёт с пометкой «Telegram»)",
    "topic": "📌 Тема консультации?",
    "format": "📍 Формат встречи? Выберите кнопкой",
    "date": "📅 На какой день? Выберите месяц кнопкой, а затем день (или пришлите дату: 16.11)",
    "time": "🕐 На какое время? Пришлите время (например 11:00) или выберите свободное",
}
FLOW_TTL_MINUTES = 30
RESERVED_TEXTS: set[str] = set()       # тексты кнопок меню: их нажатие не считается ответом на вопрос (заполняет admin_bot)
NO_PHONE = "Telegram (этот чат)"


def flow_key(chat_id: int, thread_id: Optional[int]) -> str:
    return f"bookflow:{chat_id}:{thread_id or 0}"


def _thread(message) -> Optional[int]:
    return message.message_thread_id if getattr(message, "is_topic_message", False) else None


async def _flow_load(chat_id: int, thread_id: Optional[int]) -> Optional[dict]:
    raw = await repo.get_state(flow_key(chat_id, thread_id))
    if not raw:
        return None
    flow = json.loads(raw)
    if now_utc() - datetime.fromisoformat(flow["started"]) > timedelta(minutes=FLOW_TTL_MINUTES):
        await _flow_clear(chat_id, thread_id)
        return None
    return flow


async def _flow_save(chat_id: int, thread_id: Optional[int], flow: dict) -> None:
    await repo.set_state(flow_key(chat_id, thread_id), json.dumps(flow, ensure_ascii=False))


async def _flow_clear(chat_id: int, thread_id: Optional[int]) -> None:
    await repo.set_state(flow_key(chat_id, thread_id), "")


def parse_date_text(text: str, today=None):
    """16.11, 16.11.2026, 2026-11-16 -> date; дата без года берётся ближайшая будущая. Не разобрали: None."""
    today = today or to_business_tz(now_utc()).date()
    raw = (text or "").strip().replace("/", ".").replace(" ", "")
    try:
        if "-" in raw:
            return datetime.strptime(raw, "%Y-%m-%d").date()
        parts = raw.split(".")
        if len(parts) == 2:
            day = datetime(today.year, int(parts[1]), int(parts[0])).date()
            return day if day >= today else day.replace(year=today.year + 1)
        year = int(parts[2]) + (2000 if int(parts[2]) < 100 else 0)
        return datetime(year, int(parts[1]), int(parts[0])).date()
    except (ValueError, IndexError):
        return None


def parse_time_text(text: str) -> Optional[str]:
    """11:00, 11.00, 11 -> '11:00'. Не разобрали: None."""
    raw = (text or "").strip().replace(".", ":").replace(" ", "")
    try:
        hour, _, minute = raw.partition(":")
        value = datetime(2000, 1, 1, int(hour), int(minute or 0))
    except ValueError:
        return None
    return value.strftime("%H:%M")


MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]
MONTHS_OF = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
MONTH_BUTTONS = 3                      # сколько месяцев вперёд показываем кнопками


def _month_rows(today) -> list[list]:
    """Кнопки месяцев: текущий и два следующих."""
    buttons = []
    year, month = today.year, today.month
    for _ in range(MONTH_BUTTONS):
        buttons.append(button(f"{MONTHS[month - 1].capitalize()} {year}", "mbf", "m", f"{year}-{month:02d}"))
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return [buttons]


async def _day_rows(year: int, month: int) -> list[list]:
    """Кнопки дней месяца, в которые есть свободное время (по 5 в ряд), и возврат к выбору месяца."""
    today = to_business_tz(now_utc()).date()
    first = max(date(year, month, 1), today)
    last = (date(year + (month == 12), month % 12 + 1, 1)) - timedelta(days=1)
    free = await tools.get_booking_service().free_slots(first, days=(last - first).days + 1, limit_per_day=0)
    buttons = [button(f"{datetime.fromisoformat(d).day} {WEEKDAYS[datetime.fromisoformat(d).weekday()]}", "mbf", "d", d)
               for d in sorted(free)]
    rows = [buttons[i:i + 5] for i in range(0, len(buttons), 5)]
    rows.append([button("◀ Другой месяц", "mbf", "back")])
    return rows, bool(buttons)


def _keyboard(flow: dict, slots: Optional[list[str]] = None, extra: Optional[list[list]] = None) -> InlineKeyboardMarkup:
    rows = list(extra or [])
    step = flow["step"]
    if step == "date" and not rows:
        rows = _month_rows(to_business_tz(now_utc()).date())
    default = flow.get("defaults", {}).get(step)
    if default and step in ("name", "phone", "topic"):
        rows.append([button(f"✅ {default[:40]}", "mbf", "keep")])
    if step == "format":
        rows.append([button(title.capitalize(), "mbf", "f", code) for code, title in MEETING_FORMATS.items()])
    for start in range(0, len(slots or []), 4):
        rows.append([button(slot, "mbf", "t", slot) for slot in slots[start:start + 4]])
    rows.append([button("❌ Отмена", "mbf", "cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _slots_for(day) -> list[str]:
    service = tools.get_booking_service()
    free = await service.free_slots(day, days=1, limit_per_day=0)
    return free.get(day.isoformat(), [])


async def _ask(target, flow: dict, prefix: str = "", slots: Optional[list[str]] = None) -> None:
    await target.answer(prefix + QUESTIONS[flow["step"]], reply_markup=_keyboard(flow, slots))


async def start_flow(target, chat_id: int, thread_id: Optional[int], uid: str) -> None:
    """Кнопка «Записать клиента»: проверяем, что записи ещё нет, и задаём первый вопрос."""
    if tools.get_booking_service() is None:
        await target.answer("⚠️ Календарь не подключён: запись создать нельзя.")
        return
    active = [b for b in await repo.list_user_bookings(uid)
              if b.status in ("confirmed", "awaiting", "held") and as_utc(b.start_at) >= now_utc()]
    if active:
        await target.answer(f"⚠️ У клиента уже есть запись на {_fmt(active[0].start_at)}. Перенесите или отмените её на экране "
                            f"«Записи», потом создайте новую.")
        return
    user = await repo.get_user(uid)
    topic = str(((user.dossier or {}).get("target_service") if user else "") or "")
    defaults = {"name": (user.name if user and user.name else ""), "phone": (user.phone if user and user.phone else ""), "topic": topic}
    flow = {"uid": uid, "step": "name", "data": {}, "defaults": {k: v for k, v in defaults.items() if v},
            "started": now_utc().isoformat()}
    await _flow_save(chat_id, thread_id, flow)
    await _ask(target, flow, "📝 Записываю клиента вручную. Отвечайте по одному значению на сообщение.\n\n")


async def _finish(target, chat_id: int, thread_id: Optional[int], flow: dict, start: datetime) -> None:
    data = flow["data"]
    service = tools.get_booking_service()
    try:
        booking = await service.book(flow["uid"], data["name"], data["phone"], data["topic"], start,
                                     meeting_format=data.get("format", ""))
    except BookingError as exc:
        slots = await _slots_for(start.date())
        flow["step"] = "time"
        await _flow_save(chat_id, thread_id, flow)
        await target.answer(f"⚠️ {exc}. " + ("Свободно в этот день: " + ", ".join(slots) if slots else "В этот день свободного времени нет."),
                            reply_markup=_keyboard(flow, slots))
        return
    await _flow_clear(chat_id, thread_id)
    await tools.emit_booking_event("failed" if booking.status == "failed" else "booked", booking)
    if booking.status == "failed":
        await target.answer("⚠️ Календарь не ответил: запись сохранена как незаписанная (экран «Записи», вкладка «Не подтверждены»).")
    else:
        await target.answer(f"✅ Запись создана: {_fmt(booking.start_at)}.")


async def advance(target, chat_id: int, thread_id: Optional[int], flow: dict, value: str) -> None:
    """Принимает ответ на текущий вопрос, проверяет его и задаёт следующий."""
    value = (value or "").strip()
    step = flow["step"]
    data = flow["data"]
    if step == "name":
        if not value:
            await _ask(target, flow)
            return
        data["name"] = value
    elif step == "phone":
        digits = sum(ch.isdigit() for ch in value)
        if value in ("-", "—", ""):
            data["phone"] = NO_PHONE
        elif digits < 7 and "@" not in value:
            await target.answer("Не похоже на телефон. Пришлите номер ещё раз или «-», если номера нет.", reply_markup=_keyboard(flow))
            return
        else:
            data["phone"] = value
    elif step == "topic":
        if not value:
            await _ask(target, flow)
            return
        data["topic"] = value
    elif step == "format":
        code = value.lower()
        code = code if code in MEETING_FORMATS else next((c for c, title in MEETING_FORMATS.items() if code and code in title), "")
        if not code:
            await target.answer("Выберите формат кнопкой: в офисе, онлайн или по телефону.", reply_markup=_keyboard(flow))
            return
        data["format"] = code
    elif step == "date":
        day = parse_date_text(value)
        today = to_business_tz(now_utc()).date()
        if day is None or day < today:
            await target.answer("Не получилось разобрать дату или она в прошлом. Пример: 16.11 или 2026-11-16.", reply_markup=_keyboard(flow))
            return
        slots = await _slots_for(day)
        if not slots:
            service = tools.get_booking_service()
            nearby = await service.free_slots(day, days=7, limit_per_day=0)
            hint = ("Ближайшие дни со свободным временем: " + ", ".join(
                datetime.fromisoformat(d).strftime("%d.%m") for d in list(nearby)[:5]) + ". ") if nearby else ""
            await target.answer(f"На {day:%d.%m} свободного времени нет. {hint}Пришлите другую дату.", reply_markup=_keyboard(flow))
            return
        data["date"] = day.isoformat()
        flow["step"] = "time"
        await _flow_save(chat_id, thread_id, flow)
        await _ask(target, flow, f"Свободно на {day:%d.%m}.\n", slots)
        return
    elif step == "time":
        clock = parse_time_text(value)
        day = datetime.fromisoformat(data["date"]).date()
        slots = await _slots_for(day)
        if clock is None:
            await target.answer("Не получилось разобрать время. Пример: 11:00. Свободное время: " + ", ".join(slots),
                                reply_markup=_keyboard(flow, slots))
            return
        if clock not in slots:
            await target.answer(f"⚠️ На {clock} занято или вне рабочих часов. " +
                                ("Свободно: " + ", ".join(slots) + ". Выберите другое время." if slots else
                                 "В этот день свободного времени больше нет: нажмите «Отмена» и начните с другой даты."),
                                reply_markup=_keyboard(flow, slots))
            return
        hour, minute = clock.split(":")
        await _finish(target, chat_id, thread_id, flow, datetime(day.year, day.month, day.day, int(hour), int(minute), tzinfo=BUSINESS_TZ))
        return
    flow["step"] = STEPS[STEPS.index(step) + 1]
    await _flow_save(chat_id, thread_id, flow)
    await _ask(target, flow)


async def _flow_active(message) -> bool:
    if not message.from_user or not is_admin_id(message.from_user.id) or not message.text or message.text.startswith("/"):
        return False
    if message.text in RESERVED_TEXTS:
        return False
    return await _flow_load(message.chat.id, _thread(message)) is not None


@router.message(_flow_active)
async def on_flow_text(message) -> None:
    thread = _thread(message)
    flow = await _flow_load(message.chat.id, thread)
    if flow is None:
        return
    if message.text.strip().lower() in ("отмена", "cancel"):
        await _flow_clear(message.chat.id, thread)
        await message.answer("Запись отменена, ничего не создано.")
        return
    await advance(message, message.chat.id, thread, flow, message.text)


@router.callback_query(lambda c: (c.data or "").split(":", 1)[0] == "mbf")
async def on_flow_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback) or callback.message is None:
        await callback.answer()
        return
    message = callback.message
    thread = _thread(message)
    parts = (callback.data or "").split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    flow = await _flow_load(message.chat.id, thread)
    await callback.answer()
    if flow is None:
        await message.answer("Эта запись уже закрыта или устарела. Нажмите «Записать клиента» ещё раз.")
        return
    if action == "cancel":
        await _flow_clear(message.chat.id, thread)
        await message.answer("Запись отменена, ничего не создано.")
        return
    if action == "keep":
        await advance(message, message.chat.id, thread, flow, flow.get("defaults", {}).get(flow["step"], ""))
    elif action == "f" and flow["step"] == "format":
        await advance(message, message.chat.id, thread, flow, arg)
    elif action == "t" and flow["step"] == "time":
        await advance(message, message.chat.id, thread, flow, arg)
    elif action == "m" and flow["step"] == "date":
        try:
            year, month = (int(x) for x in arg.split("-"))
            rows, any_free = await _day_rows(year, month)
        except ValueError:
            return
        title = f"{MONTHS[month - 1].capitalize()} {year}"
        text = (f"📅 {title}: выберите день." if any_free else f"📅 {title}: свободных дней нет. Выберите другой месяц.")
        await message.answer(text, reply_markup=_keyboard(flow, extra=rows))
    elif action == "back" and flow["step"] == "date":
        await _ask(message, flow)
    elif action == "d" and flow["step"] == "date":
        await advance(message, message.chat.id, thread, flow, arg)
