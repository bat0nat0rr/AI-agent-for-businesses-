import asyncio
import html
import json
import logging
from collections import defaultdict
from datetime import date
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand, BufferedInputFile, BotCommandScopeChat, CallbackQuery, InlineKeyboardMarkup, KeyboardButton, MenuButtonCommands,
    Message, ReplyKeyboardMarkup,
)

from app.channels.telegram import admin_bookings, general_cleanup, topics
from app.channels.telegram.admin_views import (
    CLIENTS_BUTTON,
    button as _button,
    extend_label as _extend_label,
    fmt_time as _fmt_time,
    render_client_list,
    render_client_panel,
    render_paused_list,
)
from app.channels.email.backend import MailBackend
from app.channels.email.service import delete_draft, edit_draft, preview_text, send_draft
from app.config import settings
from app.channels.telegram.admins import admin_ids, is_admin_id, make_ref, msg_ref, split_ref
from app.core import escalation_digest, window_test
from app.core.budget import daily_limit, grant_bonus, used_today
from app.core import backup as backup_core
from app.core.export import build_export_zip
from app.core.notifications import notify_owner, refresh_panel
from app.core.timeutils import now_utc, to_business_tz
from app.core.report import build_csv, build_report, csv_filename, format_report
from app.core.notifications import set_card_retirer, set_owner_sender, set_panel_refresher, set_turn_logger
from app.core.pipeline import draft_card_text, edit_chat_draft, finish_manual_send
from app.core.reply_mode import MODE_TITLES, MODES, get_reply_mode, is_working_time, schedule_text, set_reply_mode
from app.knowledge.business_data import find_client_in_business_crm, normalize_phone
from app.db.repository import (
    extend_pause,
    get_chat_draft,
    get_chat_draft_by_prompt,
    get_state,
    get_states_with_prefix,
    set_state,
    get_email_draft,
    get_email_draft_by_prompt,
    update_chat_draft,
    update_email_draft,
    get_status_counts,
    get_user,
    grant_bonus_daily_limit,
    pause_bot,
    release_rate_limited,
    requeue_stale,
    resume_bot,
    set_verified_phone,
)

log = logging.getLogger(__name__)
router = Router()

MAX_CARD_LEN = 3500  # лимит Telegram на сообщение 4096 символов, оставляем запас на заголовок и статус


@dataclass
class AdminHooks:
    """Связь админ-панели с userbot (заполняется в main.py). Админ-панель не импортирует роутер клиентов напрямую."""
    kick_processing: Optional[Callable[[str], Awaitable[None]]] = None  # запустить обработку накопленных сообщений клиента
    mail_backend: Optional[MailBackend] = None                          # доступ к почте для кнопок «Отправить / Изменить / Удалить»
    send_chat_draft: Optional[Callable[[int], Awaitable[str]]] = None   # отправить клиенту ответ из черновика (кнопка «Отправить»)
    close_chat_draft: Optional[Callable[[int], Awaitable[str]]] = None  # закрыть черновик: владелец отвечает сам («Ответить вручную»)
    owner_acted: Optional[Callable[[str], Awaitable[None]]] = None      # менеджер взялся за клиента: пометить его сообщения прочитанными
    recheck_after_keep: Optional[Callable[[str], Awaitable[bool]]] = None   # «Оставить боту»: ответить на неотвеченное за последние минуты
    release_held: Optional[Callable[[str], Awaitable[list]]] = None         # вернуть в очередь сообщения, ждавшие из-за лимита (с голосовыми)
    followup_after_link: Optional[Callable[[str], Awaitable[bool]]] = None  # личность подтверждена: вернуться к вопросу клиента о деле


hooks = AdminHooks()

KIND_TITLES = {
    "hot_lead": "🔥 Горячий лид",
    "escalation": "🚨 Клиенту нужен живой менеджер",
    "rate_limit": "⏱ Превышен лимит сообщений",
    "rate_limit_reached": "⏱ Лимит сообщений исчерпан",
    "stale": "🕰 Старое сообщение без автоответа",
    "attachment": "📎 Клиент прислал вложение",
    "error": "⚠️ Сбой",
    "verification": "🔐 Подтвердите личность клиента",
    "link": "🔗 Клиент спрашивает о своём деле",
    "unanswered": "❓ Бот не знал ответа",
    "takeover": "✋ Диалог перехвачен",
    "pause_expired": "▶️ Пауза закончилась",
    "pause_reminder": "⏰ Скоро бот вернётся к диалогу",
    "email_draft": "✉️ Черновик ответа на письмо",
    "chat_draft": "💬 Ответ клиенту готов, ждёт Вашего решения",
    "booking": "📅 Запись",
    "report": "📈 Отчёт",
    "manual_info": "✍️ Отправьте клиенту сами",
    "leak_blocked": "🛡 Заблокирована утечка данных",
    "injection": "🛡 Попытка подменить инструкции бота",
    "budget": "💸 Исчерпан суточный потолок ответов",
    "info": "ℹ️ Уведомление",
}


def is_admin(user_id: Optional[int]) -> bool:
    return is_admin_id(user_id)


# ---- КЛАВИАТУРЫ ----
# callback_data = "действие:id_клиента[:аргумент]". Лимит Telegram 64 байта, поэтому только короткие коды.

def pause_keyboard(uid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_button(_extend_label(), "ext", uid), _button("⛔ Отключить до ручного включения", "perm", uid)],
        [_button("▶️ Вернуть боту сейчас", "res", uid)],
    ])


def report_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[_button("📎 CSV обращений", "rpcsv")], [_button("📤 Полная выгрузка данных", "rpexport")]])


def budget_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        _button(f"➕ +{settings.GLOBAL_LIMIT_BONUS_STEP} ответов на сегодня", "gbonus")]])


# Карточки, под которыми в теме клиента есть кнопка «Панель клиента»: закреплённая панель видна не во всех приложениях Telegram
PANEL_BUTTON_KINDS = ("hot_lead", "escalation", "unanswered", "link", "verification", "attachment", "rate_limit", "rate_limit_reached",
                      "takeover", "pause_expired", "booking", "stale")


def build_keyboard(kind: str, uid: Optional[str], extra: Optional[dict] = None) -> Optional[InlineKeyboardMarkup]:
    keyboard = _card_keyboard(kind, uid, extra)
    if not (uid and settings.OWNER_GROUP_ID and kind in PANEL_BUTTON_KINDS):
        return keyboard
    rows = list(keyboard.inline_keyboard) if keyboard else []
    rows.append([_button("📋 Панель клиента", "cpanel", uid)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _card_keyboard(kind: str, uid: Optional[str], extra: Optional[dict] = None) -> Optional[InlineKeyboardMarkup]:
    if kind == "budget":
        return budget_keyboard()
    if kind == "report":
        return report_keyboard()
    if kind == "manual_info":
        booking_id = str((extra or {}).get("booking_id", ""))
        rows = [[_button("✅ Я отправил", "mdone", uid or "")]] if uid else []
        if booking_id:
            rows.append([_button("📅 Открыть запись", "bko", booking_id)])
        return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    if not uid:
        return None
    if kind == "email_draft":
        draft_id = str((extra or {}).get("draft_id", ""))
        if not draft_id:
            return None
        return InlineKeyboardMarkup(inline_keyboard=[[
            _button("🚀 Отправить", "esend", draft_id),
            _button("✏️ Изменить", "eedit", draft_id),
            _button("❌ Удалить", "edel", draft_id),
        ]])
    if kind == "booking":
        booking_id = str((extra or {}).get("booking_id", ""))
        return InlineKeyboardMarkup(inline_keyboard=[[_button("📅 Открыть запись", "bko", booking_id)]]) if booking_id else None
    if kind == "chat_draft":
        draft_id = str((extra or {}).get("draft_id", ""))
        if not draft_id:
            return None
        return InlineKeyboardMarkup(inline_keyboard=[
            [_button("🚀 Отправить", "csend", draft_id), _button("✏️ Редактировать", "cedit", draft_id)],
            [_button("✍️ Ответить вручную", "cman", draft_id)],
        ])
    take = _button("✋ Взять диалог", "take", uid)
    if kind in ("hot_lead", "attachment", "leak_blocked", "injection", "link", "unanswered"):
        return InlineKeyboardMarkup(inline_keyboard=[[take]])
    if kind == "escalation":
        return InlineKeyboardMarkup(inline_keyboard=[[take, _button("🤖 Оставить боту", "keep", uid)]])
    if kind in ("rate_limit", "rate_limit_reached"):
        return InlineKeyboardMarkup(inline_keyboard=[[
            _button(f"➕ +{settings.BONUS_DAILY_LIMIT_STEP} сообщений", "bonus", uid), take]])
    if kind == "stale":
        return InlineKeyboardMarkup(inline_keyboard=[[
            _button("💬 Ответить сейчас", "reply", uid), _button("🙈 Игнорировать", "ign", uid)]])
    if kind == "verification" and extra and extra.get("phone"):
        return InlineKeyboardMarkup(inline_keyboard=[[
            _button("✅ Да, это он", "vyes", uid, extra["phone"]), _button("❌ Нет", "vno", uid)]])
    if kind == "takeover":
        return pause_keyboard(uid)
    if kind == "pause_reminder":
        return InlineKeyboardMarkup(inline_keyboard=[
            [_button(_extend_label(), "ext", uid), _button("👌 Оставить как есть", "asis", uid)],
            [_button("▶️ Вернуть боту сейчас", "res", uid)],
        ])
    if kind == "pause_expired":
        return InlineKeyboardMarkup(inline_keyboard=[[
            _button(_extend_label(), "ext", uid), _button("⛔ Отключить до ручного включения", "perm", uid)]])
    return None


def mode_keyboard(current: str) -> InlineKeyboardMarkup:
    # По одной кнопке в строке: три названия в один ряд на телефоне обрезаются
    return InlineKeyboardMarkup(inline_keyboard=[
        [_button(("✅ " if mode == current else "") + MODE_TITLES[mode], "mode", mode)] for mode in MODES])


def mode_text(current: str) -> str:
    text = (f"Режим ответов бота: <b>{MODE_TITLES[current]}</b>.\n\n"
            "<b>Автономный</b>: бот отвечает клиентам сам.\n"
            f"<b>Полуавтономный</b>: в рабочее время ({schedule_text()}) каждый ответ приходит Вам карточкой, "
            "а в нерабочее время, выходные и праздники бот отвечает сам.\n"
            "<b>Черновики</b>: каждый ответ приходит Вам карточкой с кнопками «Отправить», «Редактировать» и «Ответить вручную».")
    if current == "semi":
        text += ("\n\nСейчас рабочее время: ответы приходят Вам карточками." if is_working_time()
                 else "\n\nСейчас нерабочее время: бот отвечает сам.")
    return text


# ---- КАРТОЧКИ ----

# Сначала обрезаем исходный текст, потом экранируем: иначе обрезка может попасть внутрь «&amp;», Telegram отклонит
# разметку, и карточка потеряется. Экранирование удлиняет текст (& -> &amp;), поэтому сокращаем, пока не уложимся в лимит
def _escape_within(text: str, limit: int) -> str:
    cut = text[:limit]
    while len(html.escape(cut)) > limit:
        cut = cut[: int(len(cut) * 0.8)]
    return html.escape(cut)


def format_card(kind: str, text: str, user, uid: Optional[str]) -> str:
    # Любой текст в карточке (причина от модели, слова клиента) экранируем: иначе символы < > & сломают разметку
    lines = [f"<b>{KIND_TITLES.get(kind, KIND_TITLES['info'])}</b>"]
    if uid and "@" in uid:  # почтовый клиент: идентификатор — адрес, ссылки на чат Telegram у него нет
        name = html.escape(user.name) if user and user.name else "без имени"
        client = f"{name} · {html.escape(uid)}"
        lines.append(f"✉️ Клиент: {client}")
    elif uid:
        name = html.escape(user.name) if user and user.name else "без имени"
        client = f'<a href="tg://user?id={html.escape(uid)}">{name}</a> · id {html.escape(uid)}'
        if user and user.phone:
            client += f" · {html.escape(user.phone)}"
        lines.append(f"👤 Клиент: {client}")
    lines.append("")
    lines.append(_escape_within(text, MAX_CARD_LEN))
    return "\n".join(lines)


async def deliver_card(bot: Bot, text: str, kind: str, uid: Optional[str], extra: Optional[dict]) -> None:
    """Карточка по клиенту уходит в его тему в группе владельца (если группа включена и тема принимает сообщения), остальные карточки и
    резерв при сбое группы идут каждому админу в личный чат. Доставлена, если её получил хотя бы один; если никто, исключение
    уходит наверх. Карточка передачи менеджеру у клиента одна: новая (со всеми моментами) заменяет прежнюю."""
    if kind == "escalation" and uid:
        async with _escalation_locks[uid]:
            old = await _escalation_refs(uid)
            refs = await _send_card(bot, text, kind, uid, extra)
            await set_state(_escalation_key(uid), json.dumps(refs))
            await _delete_refs(bot, [ref for ref in old if ref not in refs])
        return
    await _send_card(bot, text, kind, uid, extra)


async def _send_card(bot: Bot, text: str, kind: str, uid: Optional[str], extra: Optional[dict]) -> list:
    """Отправляет карточку; возвращает ссылки на отправленные сообщения (make_ref)."""
    user = await get_user(uid) if uid and kind != "manual_text" else None
    if uid and topics.enabled():
        try:
            ref = await topics.send_in_topic(
                bot, uid, lambda thread: _deliver_to(bot, settings.OWNER_GROUP_ID, text, kind, uid, extra, user, thread))
            return [ref] if ref else []
        except Exception:
            log.exception("Карточка не дошла до темы клиента %s: отправляю в личные чаты админов", uid)
    refs, last_error = [], None
    delivered = 0
    for chat_id in admin_ids():
        try:
            ref = await _deliver_to(bot, chat_id, text, kind, uid, extra, user)
            delivered += 1
            if ref:
                refs.append(ref)
        except Exception as exc:
            last_error = exc
            if len(admin_ids()) > 1:
                log.warning("Карточка не доставлена админу %s (нажат ли у него Start в боте?)", chat_id)
    if not delivered and last_error is not None:
        raise last_error
    return refs


# Карточка передачи менеджеру: ссылки на её сообщения (в теме или у каждого админа), чтобы заменить её следующей
_escalation_locks: dict = defaultdict(asyncio.Lock)


def _escalation_key(uid: str) -> str:
    return f"esccards:{uid}"


async def _escalation_refs(uid: str) -> list:
    raw = await get_state(_escalation_key(uid))
    try:
        return list(json.loads(raw)) if raw else []
    except ValueError:
        return []


async def _delete_refs(bot: Bot, refs: list) -> None:
    for ref in refs:
        try:
            chat_id, real_id = split_ref(ref)
            await bot.delete_message(chat_id=chat_id, message_id=real_id)
        except Exception:
            log.info("Не удалось удалить прежнюю карточку %s (возможно, её уже убрали)", ref)


async def _deliver_to(bot: Bot, chat_id: int, text: str, kind: str, uid: Optional[str], extra: Optional[dict], user,
                      thread_id: Optional[int] = None):
    if kind == "manual_text":
        # Голый текст для клиента без заголовка, кнопок и разметки: копируется и пересылается как обычное сообщение Telegram
        await bot.send_message(chat_id=chat_id, text=text[:MAX_CARD_LEN], parse_mode=None, message_thread_id=thread_id)
        return None
    sent = await bot.send_message(
        chat_id=chat_id,
        message_thread_id=thread_id,
        text=format_card(kind, text, user, uid),
        reply_markup=build_keyboard(kind, uid, extra),
    )
    ref = make_ref(chat_id, getattr(sent, "message_id", None))
    if uid and kind in PAUSE_CARD_KINDS and ref:
        await _remember_pause_card(uid, ref)
    if uid and kind == "link" and ref:
        await set_state(link_card_key(ref), uid)     # ответ владельца на эту карточку привяжет клиента
    return ref


def link_card_key(message_id: int) -> str:
    return f"linkcard:{message_id}"


async def _followup(uid: str) -> bool:
    try:
        return bool(hooks.followup_after_link and await hooks.followup_after_link(uid))
    except Exception:
        log.exception("Не удалось вернуться к вопросу клиента %s после подтверждения личности", uid)
        return False


async def link_client_by_phone(uid: str, text: str) -> str:
    """Ответ владельца на карточку «привяжите клиента»: номер телефона из таблицы CRM. Возвращает текст результата."""
    phone = normalize_phone(text)
    if not phone:
        return "Нужен номер телефона клиента из Вашей таблицы (не меньше 9 цифр). Ответьте на карточку ещё раз."
    row = find_client_in_business_crm(phone)
    if row is None:
        return "В таблице клиентов нет такого номера. Проверьте номер и ответьте на карточку ещё раз."
    if await get_user(uid) is None:
        return "Клиент не найден в базе бота."
    await set_verified_phone(uid, phone)
    answered = await _followup(uid)
    tail = " Бот отвечает на его вопрос." if answered else " Бот ответит по делу на следующее сообщение клиента."
    return f"✅ Клиент авторизован: {row.get('client_name', '')}, {row.get('service_name', '')}.{tail}"


# Карточки о паузе клиента запоминаем, чтобы убрать их, когда бот снова отвечает (иначе в чате остаётся «бот приостановлен»)
PAUSE_CARD_KINDS = ("takeover", "pause_reminder", "pause_expired")
_bot_holder: dict = {}


def _cards_key(uid: str) -> str:
    return f"pausecards:{uid}"


async def _remember_pause_card(uid: str, message_id: int) -> None:
    raw = await get_state(_cards_key(uid))
    ids = json.loads(raw) if raw else []
    await set_state(_cards_key(uid), json.dumps((ids + [message_id])[-10:]))


async def retire_pause_cards(uid: str, keep_message_id: Optional[int] = None) -> None:
    """Удаляет у владельца прежние карточки о паузе этого клиента (кроме той, на которую он сейчас нажал)."""
    raw = await get_state(_cards_key(uid))
    ids = json.loads(raw) if raw else []
    kept = []
    bot = _bot_holder.get("bot")
    for message_id in ids:       # здесь это номер с учётом чата админа (см. admins.make_ref)
        if message_id == keep_message_id:
            kept.append(message_id)
            continue
        try:
            if bot is not None:
                chat_id, real_id = split_ref(message_id)
                await bot.delete_message(chat_id=chat_id, message_id=real_id)
        except Exception:
            log.info("Не удалось удалить устаревшую карточку %s (возможно, её уже убрали)", message_id)
    await set_state(_cards_key(uid), json.dumps(kept))


# ---- ДЕЙСТВИЯ ПО КНОПКАМ ----

STATUS_ACTIONS = ("take", "keep", "ext", "perm", "res")


async def apply_action(action: str, uid: str, arg: str = "", keep_message_id: Optional[int] = None) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    """Выполняет действие владельца. Возвращает строку статуса для карточки и новую клавиатуру (None -> кнопки убираем)."""
    if action in ("take", "keep", "cman") and hooks.owner_acted is not None and action != "cman":
        await hooks.owner_acted(uid)
    if action == "take":
        await escalation_digest.clear(uid)       # менеджер ведёт диалог: следующая передача начнёт новую карточку
        until = await pause_bot(uid, settings.PAUSE_DEFAULT_HOURS)
        return f"✋ Бот на паузе до {_fmt_time(until)}. Диалог ведёте Вы.", pause_keyboard(uid)

    if action == "keep":
        # «Оставить боту» значит, что клиентом занимается бот: если эскалация поставила его на паузу, пауза снимается
        await resume_bot(uid)
        await retire_pause_cards(uid, keep_message_id)
        await escalation_digest.mark_kept(uid)
        rechecked = False
        if hooks.recheck_after_keep is not None:
            try:
                rechecked = bool(await hooks.recheck_after_keep(uid))
            except Exception:
                log.exception("Не удалось перечитать недавние сообщения клиента %s после «Оставить боту»", uid)
        if not rechecked and hooks.kick_processing:
            await hooks.kick_processing(uid)
        return "🤖 Оставлено боту: он отвечает этому клиенту.", None

    if action == "ext":
        until = await extend_pause(uid)
        if until is None:
            return "ℹ️ Пауза бессрочная или клиент не найден: продлевать нечего.", pause_keyboard(uid)
        return f"⏩ Пауза продлена, бот вернётся {_fmt_time(until)}.", pause_keyboard(uid)

    if action == "perm":
        await pause_bot(uid, None)
        return ("⛔ Бот отключён для этого клиента до ручного включения.",
                InlineKeyboardMarkup(inline_keyboard=[[_button("▶️ Вернуть боту сейчас", "res", uid)]]))

    if action == "res":
        await resume_bot(uid)
        await retire_pause_cards(uid, keep_message_id)       # карточки «бот на паузе» больше не актуальны
        if hooks.kick_processing:
            await hooks.kick_processing(uid)  # если во время паузы что-то осталось в очереди — обработать
        return "▶️ Бот снова отвечает этому клиенту.", None

    if action == "bonus":
        await grant_bonus_daily_limit(uid)
        # то, что клиент прислал, пока бот ждал решения владельца: текст сразу, голосовые после расшифровки
        released = await (hooks.release_held(uid) if hooks.release_held else release_rate_limited(uid))
        if released and hooks.kick_processing:
            await hooks.kick_processing(uid)
        waiting = (f" Бот отвечает на ожидавшие сообщения клиента: {len(released)}." if released
                   else " Бот ответит на следующее сообщение клиента.")
        return f"➕ Лимит клиента увеличен на {settings.BONUS_DAILY_LIMIT_STEP} сообщений до конца дня.{waiting}", None

    if action == "reply":
        ids = await requeue_stale(uid)
        if not ids:
            return "ℹ️ Текст сообщения не сохранился (голосовое или вложение): ответьте клиенту вручную.", None
        if hooks.kick_processing:
            await hooks.kick_processing(uid)
        return f"💬 Возвращено в обработку сообщений: {len(ids)}. Бот ответит.", None

    if action == "ign":
        return "🙈 Оставлено без ответа.", None

    # Для почтовых действий вместо id клиента в поле uid приходит id черновика
    if action in ("esend", "edel"):
        if hooks.mail_backend is None:
            return "⚠️ Почта не подключена (проверьте GMAIL_ADDRESS и GMAIL_APP_PASSWORD).", None
        handler = send_draft if action == "esend" else delete_draft
        status = await handler(hooks.mail_backend, int(uid))
        keyboard = None if not status.startswith("❌ Не удалось") else build_keyboard(
            "email_draft", "x", {"draft_id": uid})  # при сбое отправки кнопки остаются
        return status, keyboard

    # Для действий с черновиками чата вместо id клиента в поле uid приходит id черновика
    if action in ("csend", "cman"):
        handler = hooks.send_chat_draft if action == "csend" else hooks.close_chat_draft
        if handler is None:
            return "⚠️ Канал Telegram не подключён.", None
        status = await handler(int(uid))
        keyboard = build_keyboard("chat_draft", "x", {"draft_id": uid}) if status.startswith("❌ Не удалось") else None
        if action == "cman" and status.startswith("✍️"):
            owner_draft = await get_chat_draft(int(uid))
            if owner_draft is not None and hooks.owner_acted is not None:
                await hooks.owner_acted(owner_draft.user_external_id)
            # Владелец сам отвечает клиенту: сразу даём выбрать, сколько бот молчит (продлить, до ручного включения) или вернуть его в работу
            draft = await get_chat_draft(int(uid))
            if draft is not None:
                keyboard = pause_keyboard(draft.user_external_id)
        return status, keyboard

    if action == "mdone":
        # Владелец сам отправил клиенту сообщение (окно 24 часа было закрыто): бот считает клиента проинформированным
        done = await finish_manual_send(uid)
        return ("✅ Отмечено: сообщение клиенту отправлено, бот продолжает работу." if done
                else "ℹ️ Нечего подтверждать: ожидающего сообщения для этого клиента нет."), None

    if action == "mode":
        if uid not in MODES:
            return "Неизвестный режим.", None
        await set_reply_mode(uid)
        status = f"✅ Режим ответов: {MODE_TITLES[uid]}."
        if uid == "semi":
            status += (" Сейчас рабочее время: ответы приходят Вам карточками." if is_working_time()
                       else " Сейчас нерабочее время: бот отвечает сам.")
        return status, mode_keyboard(uid)

    if action == "gbonus":
        new_limit = await grant_bonus()
        return f"➕ Суточный потолок ответов на сегодня увеличен до {new_limit}. Бот продолжит отвечать.", budget_keyboard()

    if action == "asis":
        return "👌 Оставлено как есть, бот вернётся в срок.", None

    if action == "vrev":
        await set_verified_phone(uid, None)
        return "🔓 Подтверждение личности снято: бот больше ничего не сообщает о деле.", None

    if action == "vyes":
        await set_verified_phone(uid, arg)
        answered = await _followup(uid)
        return "✅ Личность подтверждена, боту открыты данные дела." + (" Бот отвечает на вопрос клиента." if answered else ""), None

    if action == "vno":
        return "❌ Личность не подтверждена, бот ничего не сообщает о деле.", None

    return "Неизвестное действие.", None


# Кнопки панели клиента -> базовое действие. После него панель перерисовывается целиком из актуальных данных БД
PANEL_ACTIONS = {"ptake": "take", "pext": "ext", "pperm": "perm", "pres": "res", "pbonus": "bonus",
                 "pvyes": "vyes", "pvrev": "vrev"}


@router.callback_query()
async def on_callback(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer()  # посторонним не отвечаем по существу
        return

    parts = (callback.data or "").split(":", 2)
    action = parts[0]
    uid = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""

    if action == "noop":
        await callback.answer()
        return

    if action == "cpanel":
        # Свежая панель клиента в его теме (или там, где нажата кнопка): замена закрепу, который виден не во всех приложениях
        await callback.answer()
        if callback.message is not None and uid:
            text, keyboard = await render_client_panel(uid)
            await callback.message.answer(text, reply_markup=keyboard, parse_mode="HTML", disable_notification=True)
        return

    if action == "cp":
        # Кнопка закреплённой панели управления: показываем экран ответом, сама панель остаётся на месте
        if uid == "clean":
            count = await general_cleanup.clear(callback.bot, general_keep_ids)
            await callback.answer(f"Удалено сообщений: {count}" if count else "Убирать нечего", show_alert=False)
            return
        await callback.answer()
        if callback.message is not None:
            await show_view(callback.message, uid)
        return

    if action == "rpcsv":
        await callback.answer()
        if callback.message is not None:
            report = await build_report()
            await callback.message.answer_document(BufferedInputFile(await build_csv(report.start, report.end), filename=csv_filename(report)),
                                                   caption="Обращения за период отчёта: без текстов сообщений и телефонов.")
        return

    if action == "rpexport":
        await callback.answer()
        if callback.message is not None:
            await _send_export(callback.message)
        return

    if action == "eedit":
        # Редактирование текста: владелец отвечает (reply) на это сообщение новым текстом письма, см. on_edit_reply
        await callback.answer()
        if callback.message is not None:
            prompt = await callback.message.answer(
                "✏️ Пришлите новый текст письма ОТВЕТОМ (reply) на это сообщение. Он заменит черновик целиком.")
            await update_email_draft(int(uid), edit_prompt_message_id=msg_ref(prompt))
        return

    if action == "pbook":
        # Ручная запись: бот по очереди спрашивает имя, телефон, тему, дату и время (см. admin_bookings.start_flow)
        await callback.answer()
        if callback.message is not None:
            await admin_bookings.start_flow(callback.message, callback.message.chat.id,
                                            callback.message.message_thread_id if callback.message.is_topic_message else None, uid)
        return

    if action == "plink":
        # Привязка клиента к базе из панели клиента: владелец отвечает (reply) номером телефона из своей таблицы
        await callback.answer()
        if callback.message is not None:
            prompt = await callback.message.answer(
                "🔐 Авторизация клиента. Пришлите ОТВЕТОМ (reply) на это сообщение номер телефона этого клиента из Вашей таблицы. "
                "После этого бот сможет говорить в этом чате о деле, оплатах и записях только этого клиента, чужих данных он не увидит.")
            await set_state(link_card_key(msg_ref(prompt)), uid)
        return

    if action == "cedit":
        # Редактирование текста: владелец отвечает (reply) на это сообщение исправленным ответом, см. on_edit_reply
        await callback.answer()
        draft = await get_chat_draft(int(uid)) if uid.isdigit() else None
        if callback.message is not None and draft is not None and draft.status == "pending":
            prompt = await callback.message.answer(
                "✏️ Скопируйте текст ниже (нажатие на текст копирует), исправьте и пришлите ОТВЕТОМ (reply) на это "
                "сообщение. Он заменит ответ целиком.\n\n<code>" + _escape_within(draft.draft_text, MAX_CARD_LEN) + "</code>")
            await update_chat_draft(draft.id, edit_prompt_message_id=msg_ref(prompt))
        elif callback.message is not None:
            await callback.message.answer("Черновик уже обработан или заменён, править нечего.")
        return

    try:
        if action in ("list", "open") or action in PANEL_ACTIONS:
            if action == "list":
                text, keyboard = await render_client_list(int(uid or 0))
            elif action == "open":
                text, keyboard = await render_client_panel(uid)
            else:
                status, _ = await apply_action(PANEL_ACTIONS[action], uid, arg,
                                               keep_message_id=msg_ref(callback.message))
                text, keyboard = await render_client_panel(uid, status)
            await callback.answer()
            await _edit_card(callback, text, keyboard)
            return
        status, keyboard = await apply_action(action, uid, arg,
                                              keep_message_id=msg_ref(callback.message))
        if uid and action in STATUS_ACTIONS:
            refresh_panel(uid)           # закреплённая панель показывает статус бота: «отвечает» или «на паузе»
    except Exception:
        log.exception("Сбой действия %s для клиента %s", action, uid)
        await callback.answer("Не получилось, подробности в логе", show_alert=True)
        return

    await callback.answer()
    if callback.message is not None:
        body = callback.message.html_text if hasattr(callback.message, "html_text") else (callback.message.text or "")
        await _edit_card(callback, f"{body}\n\n{html.escape(status)}", keyboard)


async def _edit_card(callback: CallbackQuery, text: str, keyboard: Optional[InlineKeyboardMarkup]) -> None:
    if callback.message is None:
        return
    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except Exception:
        log.info("Не удалось обновить карточку (возможно, текст не изменился)")


# ---- КОМАНДЫ ----

BUTTON_PAUSED = "⏸ На паузе"
BUTTON_STATUS = "📊 Статус"
BUTTON_HELP = "❓ Помощь"
BUTTON_MODE = "🔀 Режим"
BUTTON_BOOKINGS = admin_bookings.BOOKINGS_BUTTON
BUTTON_REPORT = "📈 Отчёт"

# Единый список команд: из него строятся и меню Telegram (подсказки при вводе «/»), и текст /help, чтобы они не расходились
BOT_COMMANDS = [
    ("clients", "Список клиентов и управление ботом по каждому"),
    ("paused", "Клиенты, для которых бот приостановлен"),
    ("status", "Общее состояние: клиенты, очередь, паузы"),
    ("mode", "Режим ответов: автономный, полуавтономный или черновики"),
    ("bookings", "Записи клиентов: список, отмена, перенос"),
    ("report", "Отчёт за 7 дней и выгрузка обращений в CSV"),
    ("export", "Полная выгрузка данных: клиенты, переписка, записи (zip)"),
    ("backup", "Зашифрованная копия базы в этот чат (сама раз в 3 дня)"),
    ("nudge", "Напоминание клиентам, которые замолчали после ответа: on или off"),
    ("resume", "Вернуть бота клиенту: /resume ID (проще кнопкой в панели клиента)"),
    ("panel", "Закрепить в группе панель управления с кнопками"),
    ("help", "Список команд с описанием"),
]


admin_bookings.RESERVED_TEXTS.update({BUTTON_PAUSED, BUTTON_STATUS, BUTTON_HELP, BUTTON_MODE, BUTTON_BOOKINGS, BUTTON_REPORT, CLIENTS_BUTTON})


def main_keyboard() -> ReplyKeyboardMarkup:
    """Постоянные кнопки внизу экрана: команды вводить вручную не нужно."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=CLIENTS_BUTTON), KeyboardButton(text=BUTTON_PAUSED)],
            [KeyboardButton(text=BUTTON_STATUS), KeyboardButton(text=BUTTON_HELP)],
            [KeyboardButton(text=BUTTON_MODE), KeyboardButton(text=BUTTON_BOOKINGS)],
            [KeyboardButton(text=BUTTON_REPORT)],
        ],
        resize_keyboard=True,
    )


def help_text() -> str:
    lines = ["<b>Команды админ-панели</b>"]
    lines += [f"/{command} — {html.escape(description)}" for command, description in BOT_COMMANDS]
    lines.append("\nТе же действия есть на кнопках внизу экрана. Управление конкретным клиентом (пауза, "
                 "верификация, лимит) открывается из списка «Клиенты». Карточки событий приходят сами, "
                 "с кнопками под сообщением.")
    return "\n".join(lines)


CONTROL_BUTTONS = [
    [("👥 Клиенты", "clients"), ("⏸ На паузе", "paused")],
    [("📊 Статус", "status"), ("🔀 Режим", "mode")],
    [("📅 Записи", "bookings"), ("📈 Отчёт", "report")],
    [("❓ Помощь", "help"), ("🧹 Очистить чат", "clean")],
]
CONTROL_TEXT = ("🎛 <b>Панель управления</b>\n\nКнопки ниже открывают списки и настройки. Управление конкретным клиентом (взять диалог, "
                "пауза, записать) закреплено в его теме.")
CONTROL_KEY = "controlpanel:msg"
CONTROL_VERSION_KEY = "controlpanel:version"
CONTROL_VERSION = "2"      # менять при изменении кнопок: панель в группе пересоздастся при запуске


def control_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[_button(label, "cp", name) for label, name in row] for row in CONTROL_BUTTONS])


async def show_view(target, name: str) -> None:
    """Экран админ-панели в ответ на команду или кнопку панели: target — любое сообщение, на которое можно ответить (message.answer)."""
    if name == "clients":
        text, keyboard = await render_client_list(0)
        await target.answer(text, reply_markup=keyboard)
    elif name == "paused":
        text, keyboard = await render_paused_list()
        await target.answer(text, reply_markup=keyboard)
    elif name == "status":
        stats = await get_status_counts()
        await target.answer(
            f"Клиентов в базе: {stats['users']}\n"
            f"Сообщений в очереди: {stats['pending']}\n"
            f"На паузе: {stats['paused']} (из них бессрочно: {stats['paused_forever']})\n"
            f"Ответов сегодня: {await used_today()} из {await daily_limit()}",
            reply_markup=budget_keyboard())
    elif name == "mode":
        current = await get_reply_mode()
        await target.answer(mode_text(current), reply_markup=mode_keyboard(current))
    elif name == "bookings":
        text, keyboard = await admin_bookings.render_list("up", 0)
        await target.answer(text, reply_markup=keyboard)
    elif name == "report":
        await target.answer(format_report(await build_report()), reply_markup=report_keyboard())
    elif name == "help":
        await target.answer(help_text())


async def ensure_control_panel(bot: Bot, force: bool = False) -> None:
    """Закреплённая панель управления в общей теме группы (General). Без force создаётся один раз; /panel пересоздаёт её."""
    if not settings.OWNER_GROUP_ID:
        return
    old = await get_state(CONTROL_KEY)
    if await get_state(CONTROL_VERSION_KEY) != CONTROL_VERSION:
        force = True
    if old and not force:
        return
    if old:
        try:
            await bot.unpin_chat_message(chat_id=settings.OWNER_GROUP_ID, message_id=int(old))
            await bot.delete_message(chat_id=settings.OWNER_GROUP_ID, message_id=int(old))
        except Exception:
            log.info("Старую панель управления убрать не удалось: удалите её в группе вручную")
    sent = await bot.send_message(chat_id=settings.OWNER_GROUP_ID, text=CONTROL_TEXT, reply_markup=control_keyboard(),
                                  disable_notification=True)
    await set_state(CONTROL_KEY, str(sent.message_id))
    await set_state(CONTROL_VERSION_KEY, CONTROL_VERSION)
    try:
        await bot.pin_chat_message(chat_id=settings.OWNER_GROUP_ID, message_id=sent.message_id, disable_notification=True)
    except Exception:
        log.info("Панель управления не закреплена (нужно право закреплять сообщения у бота в группе)")


async def general_keep_ids() -> set[int]:
    """Сообщения общей темы, которые уборка не трогает: закреплённая панель управления."""
    raw = await get_state(CONTROL_KEY)
    return {int(raw)} if raw else set()


@router.message(Command("panel"))
async def cmd_panel(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    if not settings.OWNER_GROUP_ID:
        await message.answer("Группа с темами не настроена (OWNER_GROUP_ID), панель создавать негде.")
        return
    # Команда внутри темы клиента: свежая панель этого клиента. В общей теме и в личном чате: панель управления, как раньше
    thread = getattr(message, "message_thread_id", None)
    if message.chat.id == settings.OWNER_GROUP_ID and thread:
        owners = {value: key.split(":", 1)[1] for key, value in (await get_states_with_prefix("topic:")).items()}
        client = owners.get(str(thread))
        if client:
            text, keyboard = await render_client_panel(client)
            await message.answer(text, reply_markup=keyboard, parse_mode="HTML", disable_notification=True)
            return
    await ensure_control_panel(message.bot, force=True)
    if message.chat.id != settings.OWNER_GROUP_ID:
        await message.answer("✅ Панель управления закреплена в группе.")


@router.message(Command("start"))
async def cmd_start(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await message.answer("Админ-панель активна.\n\n" + help_text(), reply_markup=main_keyboard())


@router.message(Command("help"))
@router.message(F.text == BUTTON_HELP)
async def cmd_help(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await message.answer(help_text(), reply_markup=main_keyboard())


@router.message(Command("clients"))
@router.message(F.text == CLIENTS_BUTTON)
async def cmd_clients(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await show_view(message, "clients")


@router.message(Command("status"))
@router.message(F.text == BUTTON_STATUS)
async def cmd_status(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await show_view(message, "status")


@router.message(Command("mode"))
@router.message(F.text == BUTTON_MODE)
async def cmd_mode(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await show_view(message, "mode")


@router.message(Command("report"))
@router.message(F.text == BUTTON_REPORT)
async def cmd_report(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await show_view(message, "report")


MAX_EXPORT_BYTES = 45 * 1024 * 1024    # лимит Telegram для бота 50 МБ


async def _send_export(message) -> None:
    data = await build_export_zip()
    if len(data) > MAX_EXPORT_BYTES:
        await message.answer("Выгрузка слишком большая для Telegram. Сделайте её на сервере: python -m app.tools.export_data (см. STOP.md).")
        return
    await message.answer_document(BufferedInputFile(data, filename="export.zip"),
                                  caption="Все данные: клиенты с телефонами, переписка, записи. Файл содержит персональные данные: храните его бережно.")


BACKUP_DONE_KEY = "backup_last_sent"
BACKUP_NOTICE_KEY = "backup_failed_notice"
NO_KEY_TEXT = ("❌ Копии отключены: нет ключа шифрования.\n"
               "Выполните на сервере: python -m app.tools.backup_key --write-env, сохраните ключ в менеджере паролей и перезапустите бота.")


async def send_backup_to_owner(now=None) -> str:
    """Делает зашифрованную копию и присылает файлом в админ-чат. Возвращает текст результата; пустая строка: админ-бот не запущен."""
    bot = _bot_holder.get("bot")
    if bot is None:
        return ""
    if not settings.BACKUP_ENCRYPTION_KEY:
        return NO_KEY_TEXT
    try:
        blob, filename = await asyncio.to_thread(backup_core.make_encrypted_backup, settings.BACKUP_ENCRYPTION_KEY.get_secret_value())
    except Exception:
        log.exception("Не удалось сделать копию")
        return "❌ Не удалось сделать копию, подробности в журнале сервера."
    if len(blob) > backup_core.MAX_TELEGRAM_BYTES:
        return (f"❌ Копия весит {len(blob) / 1048576:.0f} МБ: это больше лимита Telegram (50 МБ). "
                f"Сделайте копию на сервере: python -m app.tools.backup_db")
    await bot.send_document(
        chat_id=settings.ADMIN_TELEGRAM_ID, document=BufferedInputFile(blob, filename=filename),
        caption=(f"🗄 Копия базы за {to_business_tz(now or now_utc()):%d.%m.%Y}, {len(blob) / 1048576:.1f} МБ. Файл зашифрован.\n"
                 "Для восстановления нужен ключ из Вашего менеджера паролей. Файл не пересылайте."))
    await set_state(BACKUP_DONE_KEY, to_business_tz(now or now_utc()).date().isoformat())
    return "✅ Копия отправлена в этот чат."


async def send_backup_if_due(now=None) -> None:
    """Раз в BACKUP_EVERY_DAYS дней, после BACKUP_HOUR по Варшаве. Сбой не повторяем каждые минуты: владельцу карточка один раз в день."""
    local = to_business_tz(now or now_utc())
    if local.hour < settings.BACKUP_HOUR:
        return
    last = await get_state(BACKUP_DONE_KEY)
    if last:
        try:
            if (local.date() - date.fromisoformat(last)).days < settings.BACKUP_EVERY_DAYS:
                return
        except ValueError:
            pass
    status = await send_backup_to_owner(now)
    if status and not status.startswith("✅") and await get_state(BACKUP_NOTICE_KEY) != local.date().isoformat():
        await set_state(BACKUP_NOTICE_KEY, local.date().isoformat())
        await notify_owner(status, kind="error")


@router.message(Command("nudge"))
async def cmd_nudge(message: Message, command: CommandObject) -> None:
    """/nudge on | off: напоминание клиенту, который получил ответ и замолчал (один раз, в рабочее время следующего дня)."""
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    from app.core import followups
    arg = (command.args or "").strip().lower()
    if arg in ("on", "off"):
        await followups.set_nudge_enabled(arg == "on")
    state = "включено" if await followups.nudge_enabled() else "выключено"
    await message.answer(
        f"Напоминание замолчавшим клиентам: {state}.\n\n"
        "Если клиент получил ответ и больше не писал, бот один раз напомнит о себе: на следующий день в рабочее время и только "
        "пока Telegram разрешает боту писать (24 часа после сообщения клиента). В режиме «Черновики» и в рабочее время "
        "полуавтономного режима текст сначала придёт Вам карточкой.\n\nКоманды: /nudge on, /nudge off")


@router.message(Command("backup"))
async def cmd_backup(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    status = await send_backup_to_owner()
    if status:
        await message.answer(status)


@router.message(Command("export"))
async def cmd_export(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await _send_export(message)


@router.message(Command("window_test"))
async def cmd_window_test(message: Message, command: CommandObject) -> None:
    """Скрытая команда для проверки: /window_test on | off. Клиентам при этом ничего не отправляется."""
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    arg = (command.args or "").strip().lower()
    if arg == "on":
        until = await window_test.activate()
        await message.answer(f"Проверочный режим «окно 24 часа закрыто» включён до {_fmt_time(until)}: бот не сможет ничего отправить "
                             f"клиентам, вместо этого пришлёт готовый текст Вам. Выключить: /window_test off")
    elif arg == "off":
        await window_test.deactivate()
        await message.answer("Проверочный режим выключен: бот снова отправляет сообщения клиентам.")
    else:
        await message.answer("Включён." if await window_test.is_active() else "Выключен. Команды: /window_test on, /window_test off")


@router.message(Command("bookings"))
@router.message(F.text == BUTTON_BOOKINGS)
async def cmd_bookings(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await show_view(message, "bookings")


@router.message(Command("paused"))
@router.message(F.text == BUTTON_PAUSED)
async def cmd_paused(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await show_view(message, "paused")


@router.message(F.reply_to_message, F.text, ~F.text.startswith("/"))  # команда, отправленная ответом, сюда не попадает
async def on_edit_reply(message: Message) -> None:
    """Ответ владельца на «Пришлите новый текст»: заменяет текст черновика и показывает обновлённую карточку."""
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    replied = msg_ref(message.reply_to_message)
    link_uid = await get_state(link_card_key(replied))
    if link_uid:
        await message.answer(await link_client_by_phone(link_uid, message.text))
        return
    draft = await get_email_draft_by_prompt(replied)
    if draft is None:
        chat_draft = await get_chat_draft_by_prompt(replied)
        if chat_draft is None:
            return  # это ответ на какое-то другое сообщение
        status = await edit_chat_draft(chat_draft.id, message.text.strip())
        updated = await get_chat_draft(chat_draft.id)
        await message.answer(status)
        if updated is not None and updated.status == "pending":
            await deliver_card(message.bot, draft_card_text(updated.incoming_text, updated.draft_text), "chat_draft",
                               updated.user_external_id, {"draft_id": updated.id})
        return
    if hooks.mail_backend is None:
        await message.answer("⚠️ Почта не подключена.")
        return
    status = await edit_draft(hooks.mail_backend, draft.id, message.text.strip())
    updated = await get_email_draft(draft.id)
    await message.answer(status)
    if updated is not None and updated.status == "pending":
        await deliver_card(message.bot, await preview_text(updated), "email_draft", updated.client_email,
                           {"draft_id": updated.id})


@router.message(Command("resume"))
async def cmd_resume(message: Message, command: CommandObject) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    uid = (command.args or "").strip()
    if not uid:
        await message.answer("Укажите ID клиента: /resume 123456789. Проще: «⏸ На паузе» -> выбрать клиента -> "
                             "«Вернуть боту сейчас».")
        return
    status, _ = await apply_action("res", uid)
    await message.answer(status)


# ---- ЗАПУСК ----

def build_admin_bot(extra_routers: tuple[Router, ...] = ()) -> tuple[Bot, Dispatcher]:
    bot = Bot(
        token=settings.TELEGRAM_BOT_TOKEN.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher()
    if topics.enabled():
        bot.session.middleware(general_cleanup.RecordSent())
        dispatcher.message.outer_middleware(general_cleanup.RecordIncoming())
    dispatcher.include_router(admin_bookings.router)   # раньше основного: тот ловит любые кнопки
    dispatcher.include_router(router)
    for extra in extra_routers:  # например, бизнес-роутер Telegram Business
        dispatcher.include_router(extra)

    async def send(text: str, kind: str, uid: Optional[str], extra: Optional[dict]) -> None:
        await deliver_card(bot, text, kind, uid, extra)

    set_owner_sender(send)
    _bot_holder["bot"] = bot
    set_card_retirer(retire_pause_cards)
    if topics.enabled():
        set_turn_logger(lambda uid, client_text, bot_text: log_turn_to_topic(bot, uid, client_text, bot_text))
        topics.set_panel_poster(post_client_panel)
        set_panel_refresher(lambda uid: schedule_panel_refresh(bot, uid))
        from app.channels.telegram import maintenance
        maintenance.EXTRA_STEPS[:] = [step for step in maintenance.EXTRA_STEPS if step[0] != "архив тем клиентов"]
        maintenance.EXTRA_STEPS.append(("архив тем клиентов", lambda: topics.archive_idle_topics(bot)))
    else:
        set_turn_logger(None)
        set_panel_refresher(None)
    return bot, dispatcher


async def post_client_panel(bot: Bot, uid: str, thread: int) -> None:
    """Панель клиента с кнопками в его теме, закреплённая: управление ботом и записью без команд."""
    text, keyboard = await render_client_panel(uid)
    sent = await bot.send_message(chat_id=settings.OWNER_GROUP_ID, message_thread_id=thread, text=text, reply_markup=keyboard,
                                  parse_mode="HTML", disable_notification=True)
    await set_state(panel_key(uid), str(sent.message_id))
    try:
        await bot.pin_chat_message(chat_id=settings.OWNER_GROUP_ID, message_id=sent.message_id, disable_notification=True)
    except Exception:
        log.info("Панель клиента %s не закреплена (нужно право закреплять сообщения у бота в группе)", uid)


def panel_key(uid: str) -> str:
    return f"panelmsg:{uid}"


PANEL_REFRESH_DELAY_SEC = 20     # частые ходы диалога склеиваются в одну правку панели: у Telegram ограничение на число правок
_panel_tasks: dict = {}


def schedule_panel_refresh(bot: Bot, uid: str) -> None:
    """Обновить закреплённую панель клиента чуть позже; если обновление уже ждёт, второе не нужно."""
    task = _panel_tasks.get(uid)
    if task is not None and not task.done():
        return

    async def later():
        await asyncio.sleep(PANEL_REFRESH_DELAY_SEC)
        _panel_tasks.pop(uid, None)
        await refresh_client_panel(bot, uid)

    _panel_tasks[uid] = asyncio.create_task(later())


async def refresh_client_panel(bot: Bot, uid: str) -> None:
    """Закреплённая панель раньше рисовалась один раз при создании темы и потом показывала «пока нет данных» (живой тест 10 декабря).
    Теперь её текст правится. Темы, созданные до этого, номера панели не знают: им один раз кладётся новая закреплённая панель."""
    try:
        thread = await topics.get_thread(uid)
        if thread is None:
            return
        raw = await get_state(panel_key(uid))
        if raw:
            text, keyboard = await render_client_panel(uid)
            try:
                await bot.edit_message_text(chat_id=settings.OWNER_GROUP_ID, message_id=int(raw), text=text, reply_markup=keyboard,
                                            parse_mode="HTML")
                return
            except TelegramBadRequest as exc:
                if "not modified" in str(exc).lower():
                    return
                log.info("Панель клиента %s не обновилась (%s): кладу новую", uid, exc)
        await post_client_panel(bot, uid, thread)
    except Exception:
        log.exception("Не удалось обновить панель клиента %s", uid)


async def log_turn_to_topic(bot: Bot, uid: str, client_text: str, bot_text: str) -> None:
    """Автоответ бота (режим без карточки): в теме клиента остаётся, что он написал и что бот ответил. Без звука."""
    body = (f"💬 <b>Клиент:</b>\n{_escape_within(client_text, MAX_CARD_LEN // 2)}\n\n"
            f"🤖 <b>Бот ответил:</b>\n{_escape_within(bot_text, MAX_CARD_LEN // 2)}")
    await topics.send_in_topic(
        bot, uid, lambda thread: bot.send_message(
            chat_id=settings.OWNER_GROUP_ID, message_thread_id=thread, text=body, disable_notification=True))


async def setup_menu(bot: Bot) -> None:
    """Меню команд (подсказки при вводе «/» и кнопка «Меню») только для владельца: остальным пользователям бота оно не показывается."""
    targets = list(admin_ids()) + ([settings.OWNER_GROUP_ID] if settings.OWNER_GROUP_ID else [])
    for chat_id in targets:
        try:
            await bot.set_my_commands(
                [BotCommand(command=command, description=description) for command, description in BOT_COMMANDS],
                scope=BotCommandScopeChat(chat_id=chat_id),
            )
            if chat_id == settings.OWNER_GROUP_ID:
                continue
            await bot.set_chat_menu_button(chat_id=chat_id, menu_button=MenuButtonCommands())
        except Exception:
            log.warning("Не удалось установить меню команд админ-бота для %s", chat_id)


async def run_admin_bot(bot: Bot, dispatcher: Dispatcher) -> None:
    """Ошибка админ-бота (неверный токен, нет сети) не должна останавливать userbot, поэтому здесь всё логируется."""
    await setup_menu(bot)
    cleanup_task = None
    if topics.enabled():
        try:
            await ensure_control_panel(bot)
        except Exception:
            log.warning("Не удалось создать панель управления в группе (бот администратор группы?)")
        cleanup_task = asyncio.create_task(general_cleanup.periodic(bot, general_keep_ids))
    for chat_id in admin_ids():
        try:
            await bot.send_message(chat_id, "✅ Админ-панель запущена. /help — список команд.", reply_markup=main_keyboard())
        except Exception:
            log.warning("Не удалось написать админу %s: проверьте токен админ-бота и что у него в боте нажат Start", chat_id)
    try:
        await dispatcher.start_polling(bot, handle_signals=False)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Админ-бот остановился с ошибкой")
    finally:
        if cleanup_task is not None:
            cleanup_task.cancel()
        set_owner_sender(None)
        set_turn_logger(None)
