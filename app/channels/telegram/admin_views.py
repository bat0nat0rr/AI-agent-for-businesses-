import html
import math
from datetime import datetime
from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import settings
from app.core.client_profile import (
    client_description, client_title, find_crm_row, is_identity_verified, number_to_verify,
)
from app.core.timeutils import as_utc, to_business_tz
from app.db.repository import (
    get_recent_messages_dated, get_user, get_users_by_ids, is_pause_active, list_client_ids, list_paused,
)

CLIENTS_BUTTON = "👥 Клиенты"
RECENT_MESSAGES = 5
MAX_REPLY_LEN = 160


# ---- ОБЩИЕ ЭЛЕМЕНТЫ ----

def button(label: str, action: str, uid: str = "", arg: str = "") -> InlineKeyboardButton:
    # callback_data = "действие:id_клиента[:аргумент]". Лимит Telegram 64 байта, поэтому только короткие коды
    data = action + (f":{uid}" if uid != "" else "") + (f":{arg}" if arg else "")
    return InlineKeyboardButton(text=label, callback_data=data)


def fmt_time(moment: Optional[datetime]) -> str:
    return to_business_tz(moment).strftime("%d.%m %H:%M") if moment else "—"


def extend_label() -> str:
    return f"⏩ Продлить на {settings.PAUSE_EXTEND_HOURS:g} ч"


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---- СПИСОК КЛИЕНТОВ ----

def _is_email(user) -> bool:
    return getattr(user, "channel", "telegram") == "email"


def _status_icon(user) -> str:
    if _is_email(user):
        return "✉️"
    if not is_pause_active(user):
        return "🟢"
    return "⛔" if user.pause_until is None else "⏸"


async def client_page_of(uid: str) -> int:
    ids = await list_client_ids()
    return ids.index(uid) // settings.CLIENTS_PAGE_SIZE if uid in ids else 0


async def render_client_list(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    ids = await list_client_ids()
    size = settings.CLIENTS_PAGE_SIZE
    pages = max(1, math.ceil(len(ids) / size))
    page = min(max(page, 0), pages - 1)

    if not ids:
        return "👥 Клиентов пока нет.", InlineKeyboardMarkup(inline_keyboard=[])

    users = await get_users_by_ids(ids[page * size:(page + 1) * size])
    rows = []
    for user in users:
        crm_row = find_crm_row(user)
        verified = "✅" if is_identity_verified(user, crm_row) else ""
        label = _short(f"{_status_icon(user)}{verified} {client_title(user, crm_row)}", 55)
        rows.append([button(label, "open", user.external_id)])

    nav = []
    if page > 0:
        nav.append(button("◀", "list", str(page - 1)))
    nav.append(button(f"{page + 1}/{pages}", "noop"))
    if page < pages - 1:
        nav.append(button("▶", "list", str(page + 1)))
    rows.append(nav)

    legend = "🟢 бот отвечает · ⏸ пауза · ⛔ отключён · ✅ личность подтверждена"
    return f"👥 <b>Клиенты</b> (всего {len(ids)})\n{legend}", InlineKeyboardMarkup(inline_keyboard=rows)


async def render_paused_list() -> tuple[str, Optional[InlineKeyboardMarkup]]:
    """Клиенты на паузе: текст с сроками и кнопки, открывающие панель клиента (вводить ID вручную не нужно)."""
    users = await list_paused()
    if not users:
        return "Сейчас нет клиентов на паузе.", None

    lines, rows = ["⏸ <b>Клиенты на паузе</b>"], []
    for user in users:
        crm_row = find_crm_row(user)
        title = client_title(user, crm_row)
        until = f"до {fmt_time(user.pause_until)}" if user.pause_until else "бессрочно"
        lines.append(f"{html.escape(title)} · {until}")
        rows.append([button(_short(f"{_status_icon(user)} {title} · {until}", 55), "open", user.external_id)])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


# ---- ПАНЕЛЬ КЛИЕНТА ----

def panel_keyboard(user, crm_row: Optional[dict], page: int) -> InlineKeyboardMarkup:
    uid = user.external_id
    paused = is_pause_active(user)
    permanent = paused and user.pause_until is None

    rows = []
    # Пауза и лимит сообщений относятся к Telegram-диалогу; письма и так уходят только после подтверждения владельцем
    if not _is_email(user):
        rows.append([button("▶️ Вернуть боту сейчас", "pres", uid)] if paused else [button("✋ Взять диалог", "ptake", uid)])
        if paused and not permanent:
            rows.append([button(extend_label(), "pext", uid), button("⛔ Отключить до ручного включения", "pperm", uid)])
        elif not paused:
            rows.append([button("⛔ Отключить до ручного включения", "pperm", uid)])
        rows.append([button(f"➕ +{settings.BONUS_DAILY_LIMIT_STEP} сообщений на сегодня", "pbonus", uid)])
        rows.append([button("📝 Записать клиента", "pbook", uid)])

    # Решение о личности можно менять в любой момент: подтвердить или снять подтверждение одной кнопкой
    if is_identity_verified(user, crm_row):
        rows.append([button("🔓 Снять подтверждение личности", "pvrev", uid)])
    else:
        phone = number_to_verify(user, crm_row)
        if phone:
            rows.append([button(f"✅ Подтвердить личность (…{phone[-3:]})", "pvyes", uid, phone)])
        if not _is_email(user):
            rows.append([button("🔐 Авторизовать клиента", "plink", uid)])

    rows.append([button("◀ К списку", "list", str(page))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def render_client_panel(uid: str, status: str = "") -> tuple[str, Optional[InlineKeyboardMarkup]]:
    user = await get_user(uid)
    if user is None:
        return "Клиент не найден.", None

    crm_row = find_crm_row(user)
    verified = is_identity_verified(user, crm_row)
    title = html.escape(client_title(user, crm_row))

    if _is_email(user):
        state = "✉️ почта: ответы уходят клиенту только после Вашего подтверждения"
    elif is_pause_active(user):
        state = "⛔ бот отключён до ручного включения" if user.pause_until is None \
            else f"⏸ бот на паузе до {fmt_time(user.pause_until)}"
    else:
        state = "🟢 бот отвечает"

    identity = "✅ подтверждена" if verified else "❔ не подтверждена"
    lines = []
    if status:
        lines.append(f"<i>{html.escape(status)}</i>\n")
    if _is_email(user):
        lines.append(f"<b>👤 {title}</b>\n{html.escape(uid)}")  # у почтового клиента нет чата Telegram, ссылки на него нет
    else:
        lines.append(f'<b>👤 <a href="tg://user?id={html.escape(uid)}">{title}</a></b>')
    if user.phone:
        lines.append(html.escape(user.phone))
    lines.append(html.escape(client_description(user, crm_row)))
    if crm_row and not verified:
        lines.append("<i>Данные дела взяты из CRM по названному номеру или адресу, личность не подтверждена.</i>")
    lines.append(f"\nСтатус: {state}\nЛичность: {identity}")

    history, _total = await get_recent_messages_dated(uid, RECENT_MESSAGES)
    if history:
        lines.append("\n<b>Последние реплики:</b>")
        for item in history:
            who = "👤 Клиент" if item["role"] == "user" else "🤖 Бот/Вы"
            when = f" · {to_business_tz(as_utc(item['created_at'])):%d.%m %H:%M}" if item.get("created_at") else ""
            # Каждая реплика отдельным блоком: кто, когда, затем текст; между репликами пустая строка
            lines.append(f"\n<b>{who}{when}</b>\n{html.escape(_short(item['content'].replace(chr(10), ' '), MAX_REPLY_LEN))}")

    page = await client_page_of(uid)
    return "\n".join(lines), panel_keyboard(user, crm_row, page)
