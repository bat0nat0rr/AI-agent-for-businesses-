"""Общее ядро приёма и ответа на сообщения. Не знает конкретного канала: всё, что нужно от канала, берёт из адаптера
(app/channels/base.py). Разбор событий каналов (Telethon, Telegram Business, позже WhatsApp и Instagram) остаётся в самих каналах
и вызывает функции отсюда: accept_incoming, handle_edit, handle_deleted, handle_owner_message, kick_pending, recover_pending_inbox.

Идентификаторы клиентов (uid), чатов (chat_ref) и сообщений везде строки."""
import asyncio
import logging
import random
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Optional

from app.channels.base import ChannelAdapter
from app.core import escalation_digest
from app.core.events import record_event
from app.core.manual_send import clear_pending, get_pending, offer_manual_send, same_text
from app.config import settings
from app.core.budget import daily_limit, first_notification_today, has_budget, used_today
from app.core.client_profile import format_facts
from app.core import tools
from app.core.llm_engine import generate_agent_response
from app.core.attachments import VOICE_FAILED_TEXT
from app.core.attachments import summary as attachment_summary
from app.core.notifications import log_turn, notify_owner, owner_reason, refresh_panel, retire_cards
from app.core.reply_mode import get_effective_mode
from app.core.summarizer import schedule_summary
from app.core.timeutils import as_utc, now_utc, to_business_tz
from app.db.repository import (
    add_inbox_message,
    add_message,
    release_extracting,
    check_rate_limit,
    claim_chat_draft,
    count_failed_inbox,
    commit_turn,
    create_chat_draft,
    get_chat_draft,
    get_last_chat_ref,
    get_recent_messages_dated,
    get_users_with_held_messages,
    release_rate_limited,
    get_rate_limited_media,
    list_user_bookings,
    update_booking,
    get_conversation_state,
    get_inbox_message,
    get_pending_by_message_ids,
    get_pending_chat_drafts,
    get_pending_inbox,
    get_state,
    get_user,
    get_users_with_pending_inbox,
    inbox_message_exists,
    is_pause_active,
    mark_inbox,
    mark_inbox_failed,
    pause_bot,
    requeue_inbox,
    set_state,
    set_verification_requested,
    update_chat_draft,
    update_inbox_text,
)

log = logging.getLogger(__name__)

# После собственной отправки бота игнорируем исходящие события этого окна: канал может прислать событие о нашем же
# сообщении раньше, чем отправка вернёт его id
OWN_SEND_GRACE_SEC = 5.0
# Исходящее сообщение старше этого возраста не считается живым вмешательством владельца
OWN_MESSAGE_MAX_AGE_SEC = 120.0

# Достаёт текст входящего сообщения (расшифровывает голосовое и т.п.). Вызывается только после всех проверок, чтобы не платить зря
ExtractText = Callable[[], Awaitable[str | None]]


class RecentMessageIds:
    """Id сообщений, которые отправил сам бот (ограниченная память). Остальные исходящие считаются ручными сообщениями владельца."""

    def __init__(self, size: int = 1000):
        self._order: deque[tuple[str, str]] = deque(maxlen=size)
        self._set: set[tuple[str, str]] = set()

    def add(self, chat_ref: str | int, message_id: str | int) -> None:
        key = (str(chat_ref), str(message_id))
        if len(self._order) == self._order.maxlen:
            self._set.discard(self._order[0])
        self._order.append(key)
        self._set.add(key)

    def __contains__(self, key: tuple[str | int, str | int]) -> bool:
        return (str(key[0]), str(key[1])) in self._set


bot_sent_ids = RecentMessageIds()


@dataclass
class UserState:
    """Оперативное состояние пачки сообщений одного клиента. Тексты лежат в БД (inbox), здесь только тайминги и флаги."""
    arrivals: list[tuple[int, float]] = field(default_factory=list)  # (id во входящих, monotonic-время прихода) для пачки в работе
    sending: bool = False       # точка невозврата: ответ уже отправляется, отменять задачу нельзя
    followup: bool = False      # во время отправки / после потолка пришло сообщение: нужен ещё один цикл
    task: asyncio.Task | None = None
    retry_task: asyncio.Task | None = None     # быстрая повторная попытка после сбоя
    sender_phone: str | None = None
    last_bot_send_at: float = 0.0   # monotonic-время последней отправки ботом (для отличия своих сообщений от ручных)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


states: dict[str, UserState] = defaultdict(UserState)


# 1. Потолок ожидания пачки: 10 минут, если в ней 4+ сообщения и ВСЕ интервалы >= 60 секунд, иначе 5 минут
def wait_ceiling_sec(arrival_times: list[float]) -> float:
    gaps_are_long = all(b - a >= settings.WAIT_LONG_MIN_GAP_SEC for a, b in zip(arrival_times, arrival_times[1:]))
    if len(arrival_times) >= settings.WAIT_LONG_MIN_MESSAGES and gaps_are_long:
        return settings.WAIT_CEILING_LONG_SEC
    return settings.WAIT_CEILING_SHORT_SEC


# Сколько секунд ожидания (склейка + «не прочитано») ещё допустимо до потолка, отсчитанного от первого сообщения пачки
def _remaining_wait(state: UserState) -> float:
    times = [t for _, t in state.arrivals]
    if not times:
        return 0.0
    return max(0.0, times[0] + wait_ceiling_sec(times) - time.monotonic())


# 2. Имитация ЖИВОЙ ПРЕРЫВИСТОЙ ПЕЧАТИ в личном аккаунте
async def simulate_human_typing(adapter: ChannelAdapter, chat_ref: str, reply_text: str, quick: bool = False) -> None:
    char_count = len(reply_text)
    # Время набора текста из расчёта ~7.5 символов в секунду (от 6 до 25 сек). В идущем диалоге (quick) нижней границы 6 секунд нет:
    # короткий ответ уходит почти сразу (пауза не меньше секунды), длинный печатается дольше, но не дольше потолка в 25 секунд
    factor = settings.HUMAN_TIMING_FACTOR
    if quick:
        total_typing_time = max(min(char_count / 7.5 * factor, 25.0 * factor), 1.0)
    else:
        total_typing_time = min(max(char_count / 7.5, 6.0), 25.0) * factor
    elapsed = 0.0

    while elapsed < total_typing_time:
        typing_burst = random.uniform(3.5, 4.8) * factor
        await adapter.typing(chat_ref, typing_burst)  # адаптер включает статус «печатает…» на это время
        elapsed += typing_burst

        # Пауза между подходами печати (менеджер перечитывает или обдумывает фразу)
        if elapsed < total_typing_time:
            pause_time = random.uniform(2.0, 4.0) * factor
            await asyncio.sleep(pause_time)
            elapsed += pause_time


async def _dialog_active(uid: str) -> bool:
    """Диалог идёт: последняя реплика (клиента или бота) была недавно."""
    rows, _ = await get_recent_messages_dated(uid, 1)
    if not rows or not rows[-1].get("created_at"):
        return False
    return now_utc() - as_utc(rows[-1]["created_at"]) <= timedelta(minutes=settings.ACTIVE_DIALOG_MINUTES)


_ATTACHMENT_LINE = re.compile(r"^\[Клиент прислал (фото|видео|аудиофайл|документ)\](?:: (.*))?$", re.DOTALL)


def merge_attachments(texts: list[str]) -> list[str]:
    """Несколько вложений подряд становятся одной строкой «[Клиент прислал 3 вложений: фото 2, документов 1]» с подписями.
    Иначе модель отвечает на каждый файл отдельной строкой («Файл 1 получен…, Файл 2 получен…»)."""
    merged: list[str] = []
    run: list[tuple[str, str]] = []

    def flush() -> None:
        if len(run) == 1:
            kind, caption = run[0]
            merged.append(f"[Клиент прислал {kind}]" + (f": {caption}" if caption else ""))
        elif run:
            captions = "; ".join(caption for _, caption in run if caption)
            merged.append(f"[{attachment_summary([kind for kind, _ in run])}]" + (f". Подписи к файлам: {captions}" if captions else ""))
        run.clear()

    for text in texts:
        match = _ATTACHMENT_LINE.match(text.strip())
        if match:
            run.append((match.group(1), (match.group(2) or "").strip()))
        else:
            flush()
            merged.append(text)
    flush()
    return merged


def numbered_for_model(pending) -> str:
    """Для модели: несколько сообщений подряд пронумерованы, чтобы она ответила на каждое. Одно сообщение идёт как есть.
    Вложения, присланные подряд, считаются одним сообщением."""
    texts = merge_attachments([m.text for m in pending])
    if len(texts) < 2:
        return "\n".join(texts)
    lines = [f"{i}) {text}" for i, text in enumerate(texts, start=1)]
    return "Клиент прислал несколько сообщений подряд, ответь на каждое:\n" + "\n".join(lines)


async def _budget_ok() -> bool:
    if await has_budget():
        return True
    if await first_notification_today():  # карточку владельцу шлём один раз в сутки, а не на каждое сообщение
        await notify_owner(
            f"Общий суточный потолок ответов исчерпан ({await used_today()} из {await daily_limit()}). Бот молчит, сообщения "
            f"клиентов ждут в очереди. Нажмите «+», если нужно продолжить сегодня, или проверьте, нет ли атаки.", kind="budget")
    return False


# 3. Один цикл ответа: Склейка -> Не прочитано -> Прочитано -> Чтение -> Генерация -> Печать -> Отправка.
# Отменить цикл можно на любом шаге ДО отправки: в БД к этому моменту ничего не записано, сообщения остаются во входящих.
async def _respond(uid: str, chat_ref: str, adapter: ChannelAdapter, state: UserState) -> None:
    if not await get_pending_inbox(uid):
        return

    # Общий суточный потолок ответов исчерпан: бот молчит (сообщения остаются в очереди и будут обработаны после «+N» владельца
    # или на следующие сутки). Проверка стоит ДО задержек, чтобы не ставить «прочитано» и не гонять пустые циклы
    if not await _budget_ok():
        return

    # ФАЗА 1: ждём тишины, пока клиент допишет короткие сообщения (но не дольше потолка). У клиента в чате ОДНА галочка.
    await asyncio.sleep(min(settings.DEBOUNCE_SECONDS, _remaining_wait(state)))

    pending = await get_pending_inbox(uid)
    if not pending:
        return

    # ФАЗА 2: не первое обращение -> случайная пауза, пока сообщение остаётся НЕПРОЧИТАННЫМ (тоже в пределах потолка)
    history_count, _ = await get_conversation_state(uid)
    active_dialog = await _dialog_active(uid)
    if history_count > 0 and not active_dialog:
        unread_delay = random.uniform(settings.HUMAN_DELAY_MIN_SEC, settings.HUMAN_DELAY_MAX_SEC)
        await asyncio.sleep(min(unread_delay, _remaining_wait(state)))

    # ФАЗА 3 (перенесена после генерации): «прочитано» ставится, только когда ответ готов и уйдёт клиенту сам. Если ответ ждёт решения
    # менеджера (черновик или эскалация), сообщение остаётся непрочитанным, пока менеджер не предпримет действие: клиент не должен
    # видеть «прочитано» и часами ждать ответа

    # ФАЗА 4: пауза на чтение глазами (зависит от длины текста клиента: ~25 символов в секунду + разброс)
    pending = await get_pending_inbox(uid)
    if not pending:
        return
    text_len = sum(len(m.text) for m in pending)
    if active_dialog:
        # В идущем диалоге читаем быстро: пауза от длины текста клиента, не больше 4 секунд
        await asyncio.sleep(min(max(text_len / 60.0, 0.5), 4.0) * settings.HUMAN_TIMING_FACTOR)
    else:
        await asyncio.sleep((min(max(text_len / 25.0, 2.5), 15.0) + random.uniform(1.0, 3.0)) * settings.HUMAN_TIMING_FACTOR)

    # Финальный срез: всё, что накопилось к этому моменту (включая сообщения, не отменившие цикл из-за потолка)
    pending = await get_pending_inbox(uid)
    if not pending:
        return
    ids = [m.id for m in pending]
    full_text = "\n".join(m.text for m in pending)
    shown_text = incoming_view(pending) if len(pending) > 1 else full_text     # в карточки владельцу: по сообщению с временем

    # Повторная проверка перед запросом к модели: за время задержек потолок мог исчерпаться другими клиентами
    if not await _budget_ok():
        return

    # ФАЗА 5: генерируем ответ (БД не меняется)
    # В режиме «Черновики» запись на встречу только удерживается (время занято), а создаётся, когда владелец отправит ответ клиенту
    # Полуавтономный режим: в рабочее время это «Черновики», в нерабочее время, выходные и праздники бот отвечает сам
    draft_mode = await get_effective_mode() == "draft"
    # Новая запись в любом режиме сначала только удерживается: событие в календаре и карточка владельцу появляются, когда ответ
    # с записью реально ушёл клиенту. Иначе запись оставалась бы в календаре, хотя клиент подтверждения не получил
    # (он дописал сообщение, владелец перехватил диалог или отправка не удалась)
    turn = await generate_agent_response(
        external_id=uid,
        channel=adapter.channel,
        user_text=numbered_for_model(pending),
        sender_phone=state.sender_phone,
        hold_bookings=True,
        draft_mode=draft_mode,
    )
    result = turn.response
    held = list(getattr(turn, "held_booking_ids", []) or [])
    drop_flags_after_keep(pending, turn)

    # Режим «Черновики»: ответ не уходит клиенту, а приходит владельцу карточкой с кнопками. Сообщение остаётся непрочитанным
    if draft_mode:
        if await _stop_if_paused(uid, state, ids, full_text):
            await _release_held(held)
            return
        await set_state(unread_key(uid), chat_ref)
        await _create_draft(adapter, uid, chat_ref, state, ids, full_text, turn, shown_text)
        return

    # Ответ требует человека: карточка владельцу, сообщение остаётся непрочитанным до его действия («Взять диалог», «Оставить боту»)
    if result.needs_human_escalation:
        await set_state(unread_key(uid), chat_ref)
    else:
        await adapter.mark_read(chat_ref)       # менеджер «открыл чат»: две галочки, дальше печать и ответ

    delivered = False
    try:
        # ФАЗА 6: живая прерывистая печать "печатает..."
        await simulate_human_typing(adapter, chat_ref, result.reply_to_user, quick=active_dialog)

        # Владелец мог перехватить диалог, пока бот "читал" и "печатал": тогда ответ не отправляем
        if await _stop_if_paused(uid, state, ids, full_text):
            return

        # ФАЗА 7: ТОЧКА НЕВОЗВРАТА. С этого момента пачка зафиксирована, новые сообщения пойдут в следующий цикл
        state.sending = True
        sent_id = await adapter.send_text(chat_ref, result.reply_to_user)
        delivered = True
    finally:
        # Ответ клиенту не ушёл (цикл отменён новым сообщением, пауза, сбой отправки): удержанное время освобождаем
        if not delivered and held:
            await asyncio.shield(_release_held(held))
    state.last_bot_send_at = time.monotonic()
    if sent_id:
        bot_sent_ids.add(chat_ref, sent_id)
    await record_event("bot_reply", uid)
    await log_turn(uid, full_text, result.reply_to_user)     # в теме клиента остаётся, что он написал и что ответил бот

    try:
        await commit_turn(uid, full_text, result.reply_to_user, ids, turn.memory)
    except Exception:
        # Ответ уже у клиента: главное не отправить его повторно
        log.exception("Не удалось записать ход диалога клиента %s (ответ отправлен)", uid)
        await mark_inbox(ids, "processed")
    state.arrivals = [a for a in state.arrivals if a[0] not in ids]
    schedule_summary(uid)  # старые реплики сжимаются в фоне, ответ клиенту это не задерживает
    refresh_panel(uid)     # закреплённая панель в теме клиента: досье и последние реплики
    await attach_phone_to_booking(uid, turn.memory.get("phone"))

    # Ответ с записью у клиента: теперь создаём событие в календаре и сообщаем владельцу
    try:
        await _confirm_held(held)
    except Exception:
        log.exception("Не удалось подтвердить удержанную запись клиента %s", uid)
        await notify_owner("Бот сообщил клиенту о записи, но не смог внести её в календарь. Проверьте экран «Записи».",
                           kind="error", user_external_id=uid)

    await _notify_turn_flags(uid, turn, full_text)


async def attach_phone_to_booking(uid: str, phone: Optional[str]) -> None:
    """Клиент назвал телефон (бот просит его один раз после записи): номер попадает в действующую запись, владелец получает карточку.
    В календаре описание события не меняется: номер виден в карточке и на экране «Записи»."""
    if not phone:
        return
    try:
        for booking in await list_user_bookings(uid):
            has_digits = sum(ch.isdigit() for ch in booking.contact or "") >= 7
            if booking.status in ("confirmed", "awaiting", "held") and as_utc(booking.start_at) >= now_utc() and not has_digits:
                await update_booking(booking.id, contact=phone)
                await notify_owner(f"Клиент оставил номер телефона для записи на {to_business_tz(booking.start_at):%d.%m %H:%M}: {phone}",
                                   kind="booking", user_external_id=uid, extra={"booking_id": booking.id})
                return
    except Exception:
        log.exception("Не удалось добавить телефон клиента %s в запись", uid)


# Владелец перехватил диалог, пока бот готовил ответ: ответ не нужен, реплики клиента сохраняем в историю
async def _stop_if_paused(uid: str, state: UserState, ids: list[int], full_text: str) -> bool:
    if not is_pause_active(await get_user(uid)):
        return False
    await add_message(uid, "user", full_text)
    await mark_inbox(ids, "paused_logged")
    state.arrivals = [a for a in state.arrivals if a[0] not in ids]
    log.info("Клиент %s на паузе: ответ не отправлен, реплики сохранены в историю", uid)
    return True


# Карточки владельцу после хода: утечка, эскалация, горячий лид, запрос подтверждения личности
async def _notify_turn_flags(uid: str, turn, client_text: str = "") -> None:
    result = turn.response
    # Фильтр утечек сработал: модель пыталась назвать закрытые данные неподтверждённому клиенту (признак попытки обмана)
    if turn.blocked_leaks:
        await notify_owner(
            f"Модель пыталась назвать закрытые данные неподтверждённому клиенту ({', '.join(turn.blocked_leaks)}). "
            f"Фраза вырезана из ответа. Проверьте переписку: возможна попытка обмана.",
            kind="leak_blocked", user_external_id=uid)
        await record_event("leak_blocked", uid)

    # Признаки внедрения команд во входящем тексте: сообщение обработано как обычное, но попытка попадает в журнал и недельный отчёт
    if getattr(turn, "injection_flags", None):
        await record_event("injection_attempt", uid, flags=turn.injection_flags)
        await notify_owner(
            f"В сообщении клиента найдены признаки попытки подменить инструкции бота ({', '.join(turn.injection_flags)}). "
            f"Бот им не последовал, ответил как на обычный вопрос. Проверьте переписку.",
            kind="injection", user_external_id=uid)

    # ФАЗА 8: флаги для владельца (карточки с кнопками, см. app/channels/telegram/admin_bot.py)
    if result.needs_human_escalation:
        if settings.PAUSE_ON_ESCALATION:
            await pause_bot(uid, settings.PAUSE_DEFAULT_HOURS)  # временная пауза, кнопки в карточке позволяют продлить
        # Одна карточка на клиента: новый момент дописывается к прежним, админ-бот заменяет старую карточку новой
        card = await escalation_digest.add_moment(uid, owner_reason(result.internal_reasoning), client_text,
                                                  getattr(turn, "unanswered_question", None))
        await notify_owner(card, kind="escalation", user_external_id=uid)
        await record_event("escalation", uid)
    # Агрессивный или требующий человека клиент — это эскалация, а не «горячий лид»; страховка на случай, если модель отметила оба флага
    if result.is_ready_for_manager and not result.needs_human_escalation:
        known = await get_user(uid)
        await notify_owner(
            f"Клиент готов к разговору со специалистом.\n\n📋 Что известно:\n{format_facts(known.dossier if known else {})}\n\n"
            f"👉 Свяжитесь с ним или возьмите диалог.",
            kind="hot_lead", user_external_id=uid)
        await record_event("hot_lead", uid)

    # Бот не нашёл ответа в данных агентства и пообещал клиенту уточнить: владелец получает сам вопрос. Из этих событий
    # складывается список того, чего не хватает в базе знаний. При эскалации отдельной карточки нет: вопрос дописан в её текст
    question = getattr(turn, "unanswered_question", None)
    if question:
        await record_event("unanswered", uid, question=question)
        if not result.needs_human_escalation:
            await notify_owner(unanswered_card_text(question), kind="unanswered", user_external_id=uid)

    # Клиент назвал номер из CRM, личность не подтверждена: один раз просим владельца подтвердить
    if turn.verification_phone:
        delivered = await notify_owner(
            f"Клиент назвал номер, который есть в базе: {turn.verification_name}, {turn.verification_phone} "
            f"(возможно, раньше, а не в последнем сообщении). До подтверждения бот ничего о деле не сообщает.\n\n"
            f"👉 Это он? Если да, нажмите «Да»: бот сможет отвечать по его делу.",
            kind="verification", user_external_id=uid, extra={"phone": turn.verification_phone})
        if delivered:
            # Флаг только после успешной доставки: потерянная карточка запроса будет отправлена при следующем сообщении клиента
            await set_verification_requested(uid, turn.verification_phone)
            await set_state(link_wait_key(uid), "1")

    # Клиент спрашивает о своём деле, а его аккаунт не привязан к базе. Номер у клиента бот не просит: владелец привязывает его сам,
    # один раз. Карточка не чаще раза в сутки на клиента
    elif getattr(turn, "link_request", False):
        today = to_business_tz(now_utc()).date().isoformat()
        await set_state(link_wait_key(uid), "1")
        if await get_state(f"link_asked:{uid}") != today:
            delivered = await notify_owner(LINK_CARD_TEXT, kind="link", user_external_id=uid)
            if delivered:
                await set_state(f"link_asked:{uid}", today)


def unanswered_card_text(question: str) -> str:
    return (f"Клиент спросил то, чего нет в данных агентства:\n❓ {question}\n\n"
            "Бот ответил на остальное и написал клиенту, что уточнит этот вопрос у специалиста.\n\n"
            "👉 Ответьте клиенту сами («Взять диалог»). Если вопрос частый, добавьте ответ в сведения об агентстве: бот начнёт отвечать сам.")


# ---- ПРИВЯЗКА КЛИЕНТА К БАЗЕ ----

LINK_CARD_TEXT = (
    "Клиент спрашивает о своём деле, но его чат не авторизован: бот не знает, какому клиенту из базы он принадлежит. Бот ответил, "
    "что уточнит у специалиста, и номер телефона у клиента не просил.\n\n"
    "👉 Ответьте на это сообщение (reply) номером телефона этого клиента из Вашей таблицы: бот авторизует чат и сам ответит "
    "на вопрос, видя только данные этого клиента. Это нужно один раз. Если это не Ваш клиент, ничего не делайте."
)
# Служебная реплика после привязки: по ней бот возвращается к вопросу клиента о деле (см. раздел «ДЕЛО КЛИЕНТА» в промпте)
LINK_FOLLOWUP_TEXT = "[Клиент ждёт ответа на свой вопрос о деле]"


def link_wait_key(uid: str) -> str:
    return f"link_wait:{uid}"


async def followup_after_link(adapter: ChannelAdapter, uid: str) -> bool:
    """Владелец подтвердил личность клиента, который ждал ответа о своём деле: бот возвращается к его вопросу."""
    if not await get_state(link_wait_key(uid)):
        return False
    await set_state(link_wait_key(uid), "")
    chat_ref = await get_last_chat_ref(uid)
    if not chat_ref or is_pause_active(await get_user(uid)):
        return False
    await add_inbox_message(uid, chat_ref, f"-{int(time.time() * 1000)}", LINK_FOLLOWUP_TEXT, now_utc(), channel=adapter.channel)
    return await kick_pending(adapter, uid)


# ---- «ОСТАВИТЬ БОТУ» ПОСЛЕ ВЫЗОВА МЕНЕДЖЕРА ----

RECHECK_MINUTES = 3
RECHECK_PREFIX = "[Менеджер вернул диалог боту"


async def recheck_after_keep(adapter: ChannelAdapter, uid: str) -> bool:
    """Менеджер нажал «Оставить боту»: бот перечитывает сообщения клиента за последние минуты и отвечает на те, на которые не ответил из-за вызова
    менеджера (ответ на которые знает), а про вопрос без ответа ещё раз говорит, что уточнит у специалиста. Нечего перечитывать: False.
    Сообщения, которые бот уже перечитывал после прежнего «Оставить боту», второй раз не берутся: иначе второе нажатие (например, на
    другой карточке) даёт клиенту повтор того же ответа."""
    chat_ref = await get_last_chat_ref(uid)
    if not chat_ref or is_pause_active(await get_user(uid)):
        return False
    rows, _ = await get_recent_messages_dated(uid, 10)
    last_recheck = max((i for i, r in enumerate(rows) if r["role"] == "user" and r["content"].startswith("[Менеджер")), default=-1)
    cutoff = now_utc() - timedelta(minutes=RECHECK_MINUTES)
    recent = [r["content"].strip() for r in rows[last_recheck + 1:]
              if r["role"] == "user" and r.get("created_at") and as_utc(r["created_at"]) >= cutoff and not r["content"].startswith("[Менеджер")]
    if not recent:
        return False
    quoted = "\n".join("- " + text.replace("\n", " ") for text in recent)
    text = (f"{RECHECK_PREFIX}. Клиент за последние {RECHECK_MINUTES} минуты писал:\n{quoted}\n"
            "Ответь на те сообщения, на которые ты не ответил и ответ на которые знаешь. На вопрос без известного ответа по существу не отвечай: "
            "скажи в этом же сообщении, что уточнишь его у менеджера и сообщишь, как только узнаешь детали. Менеджер уже видел эти сообщения "
            "и оставил клиента тебе: не пиши, что передаёшь вопрос специалисту, и needs_human_escalation не ставь.]")
    await add_inbox_message(uid, chat_ref, f"-{int(time.time() * 1000)}", text, now_utc(), channel=adapter.channel)
    return await kick_pending(adapter, uid)


def drop_flags_after_keep(pending, turn) -> None:
    """Ответ на перечитывание после «Оставить боту» (в пачке только служебная реплика): менеджер уже видел эти сообщения и оставил
    клиента боту. Повторная передача человеку и новая карточка замкнули бы круг (живой тест 10 декабря). Если клиент успел написать
    что-то новое, его сообщения тоже в пачке, и флаги остаются."""
    if pending and all(m.text.startswith(RECHECK_PREFIX) for m in pending):
        turn.response.needs_human_escalation = False
        turn.unanswered_question = None


# ---- РЕЖИМ «ЧЕРНОВИКИ» ----

# Текст карточки: что написал клиент и что предлагает бот (экранирование и обрезку делает админ-бот)
def incoming_view(pending) -> str:
    """Сообщения клиента для карточек владельцу: каждое отдельным блоком со временем (для модели текст склеивается без этого)."""
    from app.core.timeutils import as_utc, to_business_tz
    blocks = []
    for m in pending:
        when = f"🕒 {to_business_tz(as_utc(m.received_at)):%d.%m %H:%M}" if getattr(m, "received_at", None) else "🕒"
        blocks.append(f"{when}\n{m.text}")
    return "\n\n".join(blocks)


def draft_card_text(incoming_text: str, draft_text: str) -> str:
    return f"💬 Клиент написал:\n{incoming_text}\n\n🤖 Бот ответит:\n{draft_text}\n\n👉 Отправьте как есть, исправьте текст или ответьте сами."


async def _create_draft(adapter: ChannelAdapter, uid: str, chat_ref: str, state: UserState, ids: list[int],
                        full_text: str, turn, shown_text: Optional[str] = None) -> None:
    memory = dict(turn.memory)
    if getattr(turn, "held_booking_ids", None):
        memory["held_booking_ids"] = list(turn.held_booking_ids)
    if getattr(turn, "pending_moves", None):
        memory["pending_moves"] = list(turn.pending_moves)
    draft = await create_chat_draft(uid, adapter.channel, chat_ref, full_text, turn.response.reply_to_user, ids, memory)
    await mark_inbox(ids, "drafted")   # из очереди сообщения уходят, но клиент допишет: тогда они вернутся (supersede_drafts)
    state.arrivals = [a for a in state.arrivals if a[0] not in ids]
    delivered = await notify_owner(draft_card_text(shown_text or full_text, draft.draft_text), kind="chat_draft",
                                   user_external_id=uid, extra={"draft_id": draft.id})
    if delivered:
        await update_chat_draft(draft.id, preview_sent=True)
    await _notify_turn_flags(uid, turn, full_text)


def unread_key(uid: str) -> str:
    return f"unread:{uid}"


async def mark_read_after_owner_action(adapter: ChannelAdapter, uid: str) -> None:
    """Менеджер предпринял действие по клиенту: сообщения, которые бот держал непрочитанными, помечаются прочитанными."""
    chat_ref = await get_state(unread_key(uid))
    if not chat_ref or adapter is None:
        return
    await set_state(unread_key(uid), "")
    try:
        await adapter.mark_read(chat_ref)
    except Exception:
        log.info("Не удалось отметить сообщения клиента %s прочитанными", uid)


# Удержанные записи режима «Черновики»: подтверждаем, когда ответ ушёл клиенту, и освобождаем, когда не ушёл
async def _confirm_held(ids) -> None:
    service = tools.get_booking_service()
    for booking_id in ids or []:
        if service is None:
            return
        booking = await service.confirm_hold(int(booking_id))
        if booking is not None:
            await tools.emit_booking_event("failed" if booking.status == "failed" else "booked", booking)


async def _apply_pending_moves(uid: str, moves) -> None:
    """Перенос записи, согласованный в черновике: выполняется, когда ответ клиенту ушёл. Сбой переноса владелец видит карточкой."""
    service = tools.get_booking_service()
    for item in moves or []:
        if service is None:
            return
        try:
            booking = await service.move(int(item["booking_id"]), datetime.fromisoformat(item["start"]))
        except Exception as exc:
            log.exception("Не удалось выполнить перенос записи %s после отправки ответа", item)
            await notify_owner(f"Клиенту отправлен ответ о переносе записи, но сам перенос не выполнен: {exc}. "
                               f"Перенесите запись вручную на экране «Записи».", kind="error", user_external_id=uid)
            continue
        await tools.emit_booking_event("rescheduled", booking)


async def _release_held(ids) -> None:
    service = tools.get_booking_service()
    for booking_id in ids or []:
        if service is not None:
            await service.release_hold(int(booking_id))


# Клиент написал ещё, пока старый черновик ждал решения: старый заменяется (сообщения возвращаются в очередь и уйдут одной пачкой)
async def supersede_drafts(uid: str) -> int:
    count = 0
    for draft in await get_pending_chat_drafts(uid):
        if await claim_chat_draft(draft.id, "pending", "superseded"):
            await _release_held((draft.memory or {}).get("held_booking_ids"))
            await requeue_inbox(list(draft.inbox_ids or []))
            count += 1
    return count


# Кнопка «Отправить»: ответ (возможно, отредактированный владельцем) уходит клиенту
async def send_chat_draft(adapter: ChannelAdapter, draft_id: int) -> str:
    # Атомарный захват: два быстрых нажатия «Отправить» не отправят ответ дважды
    if not await claim_chat_draft(draft_id, "pending", "sending"):
        draft = await get_chat_draft(draft_id)
        if draft is None:
            return "Черновик не найден."
        if draft.status == "superseded":
            return "Клиент написал ещё: этот черновик заменён новым, смотрите последнюю карточку."
        return f"Черновик уже обработан ({draft.status})."
    draft = await get_chat_draft(draft_id)
    uid = draft.user_external_id
    try:
        try:  # короткое «печатает»: длительность по длине текста; сбой статуса не должен мешать отправке
            await adapter.typing(draft.chat_ref, min(max(len(draft.draft_text) / 25.0, 1.5), 4.0))
        except Exception:
            log.info("Не удалось показать статус «печатает» клиенту %s", uid)
        sent_id = await adapter.send_text(draft.chat_ref, draft.draft_text)
    except Exception:
        log.exception("Не удалось отправить ответ из черновика %s", draft_id)
        await claim_chat_draft(draft_id, "sending", "pending")  # черновик остаётся: можно нажать «Отправить» ещё раз
        # Чаще всего это окно 24 часа: бот писать не может, а владелец со своего аккаунта может
        await offer_manual_send(uid, draft.draft_text, purpose="ответ клиенту, который не удалось отправить через бота", draft_id=draft_id)
        return ("❌ Не удалось отправить ответ. Черновик сохранён: можно нажать «Отправить» ещё раз. Если прошло более 24 часов, "
                "бот писать не может: готовый текст пришёл отдельным сообщением, отправьте его сами и нажмите «Ответить вручную».")

    states[uid].last_bot_send_at = time.monotonic()
    if sent_id:
        bot_sent_ids.add(draft.chat_ref, sent_id)
    await update_chat_draft(draft_id, status="sent")
    await record_event("bot_reply", uid)
    await record_event("draft_sent", uid)
    # В историю диалога ответ попадает только теперь, в том виде, в каком реально ушёл клиенту
    try:
        if draft.incoming_text:
            await commit_turn(uid, draft.incoming_text, draft.draft_text, list(draft.inbox_ids or []), draft.memory or {})
        else:       # напоминание по инициативе бота: реплики клиента нет, в историю идёт только сообщение бота
            await add_message(uid, "assistant", draft.draft_text)
    except Exception:
        log.exception("Не удалось записать ход диалога клиента %s (ответ отправлен)", uid)
        await mark_inbox(list(draft.inbox_ids or []), "processed")
    schedule_summary(uid)
    await _confirm_held((draft.memory or {}).get("held_booking_ids"))
    await attach_phone_to_booking(uid, (draft.memory or {}).get("phone"))
    await _apply_pending_moves(uid, (draft.memory or {}).get("pending_moves"))
    await mark_read_after_owner_action(adapter, uid)
    return "🚀 Ответ отправлен клиенту."


# Кнопка «Ответить вручную»: черновик закрывается, владелец пишет клиенту сам, бот молчит час после его последнего сообщения
async def close_chat_draft_manual(draft_id: int) -> str:
    if not await claim_chat_draft(draft_id, "pending", "closed"):
        draft = await get_chat_draft(draft_id)
        return "Черновик не найден." if draft is None else f"Черновик уже обработан ({draft.status})."
    draft = await get_chat_draft(draft_id)
    uid = draft.user_external_id
    if draft.incoming_text:
        await add_message(uid, "user", draft.incoming_text)
    await mark_inbox(list(draft.inbox_ids or []), "paused_logged")
    until = await pause_bot(uid, settings.OWNER_TAKEOVER_SILENCE_MINUTES / 60.0)
    await cancel_pending_cycle(uid)
    await _release_held((draft.memory or {}).get("held_booking_ids"))
    await record_event("draft_manual", uid)
    return (f"✍️ Ответьте клиенту сами. Бот молчит с этим клиентом до {to_business_tz(until):%d.%m %H:%M}, "
            f"срок продлевается после каждого вашего сообщения.")


# Кнопка «Редактировать»: новый текст ответа вместо предложенного
async def edit_chat_draft(draft_id: int, new_text: str) -> str:
    draft = await get_chat_draft(draft_id)
    if draft is None or draft.status != "pending":
        return "Черновик уже обработан, изменить его нельзя."
    await update_chat_draft(draft_id, draft_text=new_text, edit_prompt_message_id=None)
    await record_event("draft_edited", draft.user_external_id)
    return "✏️ Текст ответа обновлён."


QUICK_RETRY_SEC = 20.0


def _schedule_quick_retry(uid: str, adapter: ChannelAdapter) -> None:
    """Повтор через QUICK_RETRY_SEC, не дожидаясь фоновой проверки (она раз в несколько минут)."""
    state = states[uid]
    if state.retry_task and not state.retry_task.done():
        state.retry_task.cancel()

    async def later() -> None:
        try:
            await asyncio.sleep(QUICK_RETRY_SEC)
            await kick_pending(adapter, uid)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Не удалось повторить обработку клиента %s", uid)

    state.retry_task = asyncio.create_task(later())


async def process_batch(uid: str, chat_ref: str, adapter: ChannelAdapter) -> None:
    state = states[uid]
    cancelled = False
    try:
        await _respond(uid, chat_ref, adapter, state)
    except asyncio.CancelledError:
        # Новое сообщение клиента отменило цикл до отправки: сообщения остаются во входящих, цикл перезапустит обработчик
        cancelled = True
        raise
    except Exception:
        log.exception("Сбой обработки клиента %s", uid)
        failed_ids = [i for i, _ in state.arrivals]
        pending_ids = failed_ids or [m.id for m in await get_pending_inbox(uid)]
        state.arrivals = []
        await mark_inbox_failed(pending_ids)
        if await count_failed_inbox(pending_ids):
            # Все попытки исчерпаны: сообщение без ответа, это уже важно владельцу
            await notify_owner("Бот не смог ответить клиенту после нескольких попыток, сообщение осталось без ответа.\n\n"
                               "👉 Ответьте клиенту сами.", kind="error", user_external_id=uid)
        else:
            _schedule_quick_retry(uid, adapter)       # разовый сбой (сеть, ответ модели): повторяем через пару секунд, владельца не тревожим
    finally:
        state.sending = False
        if state.followup and not cancelled:
            state.followup = False
            state.task = asyncio.create_task(process_batch(uid, chat_ref, adapter))


# 4. Постановка нового сообщения в обработку (общая для живых сообщений и восстановления после рестарта)
async def schedule_processing(adapter: ChannelAdapter, uid: str, chat_ref: str, inbox_id: int,
                              sender_phone: str | None, new_arrival: bool = True) -> None:
    state = states[uid]
    async with state.lock:  # два сообщения подряд не должны запустить два параллельных цикла
        if sender_phone:
            state.sender_phone = sender_phone
        # Исправление уже ожидающего сообщения (new_arrival=False) перезапускает ожидание, но не считается новым сообщением пачки
        if new_arrival or not any(i == inbox_id for i, _ in state.arrivals):
            state.arrivals.append((inbox_id, time.monotonic()))

        task = state.task
        if task and not task.done():
            times = [t for _, t in state.arrivals]
            past_ceiling = time.monotonic() - times[0] >= wait_ceiling_sec(times)
            if state.sending or past_ceiling:
                # Нельзя отменять: ответ уже уходит либо потолок ожидания исчерпан. Сообщение заберёт этот или следующий цикл
                state.followup = True
                return
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        state.followup = False
        state.task = asyncio.create_task(process_batch(uid, chat_ref, adapter))


# 5. Принять входящее сообщение клиента: повтор, слишком старое, лимиты, затем текст и постановка в очередь.
# preview: текст для карточки «старое сообщение» (голосовое здесь не расшифровываем ради старого сообщения).
async def accept_incoming(
    adapter: ChannelAdapter,
    *,
    uid: str,
    chat_ref: str,
    message_id: str | int,
    received_at,
    extract_text: ExtractText,
    preview: str = "",
    sender_phone: str | None = None,
    slow_extract: bool = False,
    media_ref: str | None = None,
) -> None:
    """slow_extract: получение текста долгое и может оборваться (расшифровка голосового). Тогда сообщение сохраняется во входящих
    ДО расшифровки: остановка бота посреди неё сообщение не потеряет (см. recover_pending_inbox)."""
    received_at = as_utc(received_at)

    # Повторная доставка (catch_up после рестарта, восстановление из inbox): уже видели
    if await inbox_message_exists(uid, message_id):
        return

    # Слишком старое сообщение (бот долго был выключен): автоответа нет, решает владелец
    if now_utc() - received_at > timedelta(hours=settings.STALE_MESSAGE_HOURS):
        await add_inbox_message(uid, chat_ref, message_id, preview, received_at, status="stale", channel=adapter.channel)
        shown = f"«{preview[:200]}»" if preview else "(голосовое или вложение)"
        await notify_owner(
            f"Сообщение старше {settings.STALE_MESSAGE_HOURS} ч. оставлено без автоответа: {shown}",
            kind="stale", user_external_id=uid)
        return

    # Лимиты (25 в час / 60 в сутки): клиент ничего не видит, решает владелец
    verdict = await check_rate_limit(uid)
    if not verdict.allowed:
        # Текст сохраняем (для обычных текстовых сообщений): когда владелец нажмёт «+N» или окно освободится, бот ответит на ожидавшие
        # У голосового текста ещё нет (расшифровка платная): сохраняем ссылку на файл и расшифруем, когда лимит будет снят
        await add_inbox_message(uid, chat_ref, message_id, preview, received_at, status="rate_limited", channel=adapter.channel,
                                media_ref=None if preview else media_ref)
        log.warning("Лимит сообщений превышен (%s): клиент %s", verdict.window, uid)
        if verdict.first_violation:
            await notify_owner(
                f"Клиент пишет дальше после исчерпания лимита ({'в час' if verdict.window == 'hour' else 'в сутки'}), его сообщения ждут. "
                f"Кнопка «+{settings.BONUS_DAILY_LIMIT_STEP} сообщений»: бот сразу ответит на всё, что клиент прислал, пока ждал. "
                f"Без нажатия бот ответит сам, когда лимит освободится.",
                kind="rate_limit", user_external_id=uid)
        return

    if slow_extract:
        inbox_id = await add_inbox_message(uid, chat_ref, message_id, preview, received_at, status="extracting", channel=adapter.channel)
        if inbox_id is None:
            return
        text = await extract_text()
        if not text:
            await mark_inbox([inbox_id], "deleted")
            return
        await update_inbox_text(inbox_id, text)
        await mark_inbox([inbox_id], "pending")
        await _queue_saved(adapter, uid, chat_ref, inbox_id, text, sender_phone)
    else:
        text = await extract_text()
        if not text:
            return
        await enqueue_text(adapter, uid, chat_ref, message_id, text, received_at, sender_phone)
    if verdict.reached:
        # Это сообщение бот ещё обработает, но оно последнее по лимиту: владельцу сообщаем заранее
        await notify_owner(
            f"Клиент исчерпал лимит сообщений ({'в час' if verdict.reached == 'hour' else 'в сутки'}). На это сообщение бот ответит, "
            f"дальше его сообщения будут ждать. «+{settings.BONUS_DAILY_LIMIT_STEP} сообщений» разрешает отвечать дальше сразу, "
            f"иначе бот ответит сам, когда лимит освободится.",
            kind="rate_limit_reached", user_external_id=uid)


# Как получить текст сообщения по сохранённой ссылке на файл (расшифровать голосовое): (uid, media_ref) -> текст. Задаёт канал в main.py
media_extractor: Optional[Callable[[str, str], Awaitable[Optional[str]]]] = None


async def release_held(uid: str) -> list[int]:
    """Вернуть в очередь всё, что клиент прислал, пока действовал лимит: текстовые сообщения сразу, голосовые после расшифровки.
    Возвращает id сообщений, на которые бот теперь ответит."""
    released = list(await release_rate_limited(uid))
    for row in await get_rate_limited_media(uid):
        text = None
        if media_extractor is not None:
            try:
                text = await media_extractor(uid, row.media_ref)
            except Exception:
                log.exception("Не удалось получить текст ждавшего голосового клиента %s", uid)
        await update_inbox_text(row.id, text or VOICE_FAILED_TEXT)
        await mark_inbox([row.id], "pending")
        released.append(row.id)
    return released


# Ждущие из-за лимита сообщения: когда окно освободилось само, возвращаем их в очередь и запускаем обработку
async def release_ready_rate_limited(kick: Callable[[str], Awaitable[bool]]) -> None:
    for uid in await get_users_with_held_messages():
        if (await check_rate_limit(uid)).allowed:
            if await release_held(uid):
                await kick(uid)


# Общий хвост для нового сообщения и для «исправления» уже отвеченного сообщения
async def enqueue_text(adapter: ChannelAdapter, uid: str, chat_ref: str, message_id: str | int, text: str,
                       received_at, sender_phone: str | None) -> None:
    # Сообщение попадает в БД СРАЗУ, до любой задержки: рестарт его не потеряет
    inbox_id = await add_inbox_message(uid, chat_ref, message_id, text, received_at, channel=adapter.channel)
    if inbox_id is None:
        return
    await _queue_saved(adapter, uid, chat_ref, inbox_id, text, sender_phone)


# Сообщение уже лежит во входящих: пауза, замена ждущего черновика и постановка в обработку
async def _queue_saved(adapter: ChannelAdapter, uid: str, chat_ref: str, inbox_id: int, text: str, sender_phone: str | None) -> None:
    # Бот на паузе (владелец ведёт диалог сам): только запоминаем реплику, чтобы контекст не потерялся
    if is_pause_active(await get_user(uid)):
        await add_message(uid, "user", text)
        await mark_inbox([inbox_id], "paused_logged")
        return

    await supersede_drafts(uid)  # ждущий черновик заменится новым ответом на всю пачку
    await schedule_processing(adapter, uid, chat_ref, inbox_id, sender_phone)


# 6c. Клиент изменил сообщение (text уже готов: канал сам разобрал вложения)
async def handle_edit(adapter: ChannelAdapter, uid: str, chat_ref: str, message_id: str | int, text: str | None,
                      sender_phone: str | None) -> None:
    row = await get_inbox_message(uid, message_id)
    if row is None or not text:
        return  # такого сообщения бот не видел (старое или не текст)

    state = states[uid]
    # Ответ на это сообщение ещё не ушёл: подменяем текст и перезапускаем ожидание, как при новом сообщении
    if row.status == "pending" and not state.sending:
        if text != row.text:
            await update_inbox_text(row.id, text)
            await schedule_processing(adapter, uid, chat_ref, row.id, sender_phone, new_arrival=False)
        return

    # Ответ уже ушёл (или уходит прямо сейчас): передаём исправление боту как новое сообщение, чтобы он мог отреагировать
    if row.status in ("processed", "pending"):
        if as_utc(row.received_at) < now_utc() - timedelta(hours=settings.STALE_MESSAGE_HOURS):
            return
        verdict = await check_rate_limit(uid)
        if not verdict.allowed:
            return
        correction = f"[Клиент исправил предыдущее сообщение: «{text}»]"
        synthetic_id = f"-{int(time.time() * 1000)}"  # с минусом: не пересекается с настоящими идентификаторами сообщений
        await enqueue_text(adapter, uid, chat_ref, synthetic_id, correction, now_utc(), sender_phone)


# 6d. Клиент удалил сообщения
async def handle_deleted(adapter: ChannelAdapter, message_ids: list[str | int]) -> None:
    rows = await get_pending_by_message_ids(
        [i for i in message_ids if not str(i).startswith("-")], channel=adapter.channel)
    by_user: dict[str, list] = defaultdict(list)
    for row in rows:
        by_user[row.user_external_id].append(row)

    for uid, user_rows in by_user.items():
        await mark_inbox([row.id for row in user_rows], "deleted")
        log.info("Клиент %s удалил сообщений до ответа: %d", uid, len(user_rows))
        await restart_cycle(adapter, uid, user_rows[0].chat_ref, {row.id for row in user_rows})


# Убирает удалённые сообщения из очереди и пересобирает ответ: либо отвечает на оставшиеся, либо не отвечает совсем
async def restart_cycle(adapter: ChannelAdapter, uid: str, chat_ref: str, removed_ids: set[int]) -> None:
    state = states[uid]
    async with state.lock:
        state.arrivals = [a for a in state.arrivals if a[0] not in removed_ids]
        if state.sending:
            return  # ответ уже уходит: поздно
        task = state.task
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        remaining = await get_pending_inbox(uid)
        if remaining:
            now = time.monotonic()
            state.arrivals = [(m.id, now) for m in remaining]
            state.followup = False
            state.task = asyncio.create_task(process_batch(uid, chat_ref, adapter))


# 6a. Владелец сам написал клиенту -> перехват диалога: бот молчит, пока не кончится пауза
async def handle_owner_message(uid: str, chat_ref: str, message_id: str | int, text: str | None, sent_at) -> None:
    if (chat_ref, message_id) in bot_sent_ids:
        return  # это сообщение отправил сам бот

    # Живое сообщение владельца пришло только что. Старое исходящее — повторная доставка после перезапуска (catch_up):
    # это либо ответ самого бота, либо давнее сообщение владельца, и перехватом диалога оно быть не может
    if now_utc() - as_utc(sent_at) > timedelta(seconds=OWN_MESSAGE_MAX_AGE_SEC):
        return

    state = states[uid]
    if state.sending or time.monotonic() - state.last_bot_send_at < OWN_SEND_GRACE_SEC:
        return  # событие о нашей собственной отправке, пришедшее раньше, чем мы узнали id сообщения

    # Реагируем только на клиентов бота: личные переписки владельца (друзья, семья) не трогаем
    user = await get_user(uid)
    if user is None:
        return

    # Это текст, который бот сам просил отправить вручную (окно 24 часа закрыто): не перехват диалога, бот не замолкает на час
    pending = await get_pending(uid)
    if pending and same_text(pending.get("text"), text):
        await finish_manual_send(uid, text)
        await record_event("owner_message", uid)
        return

    # Сначала пауза (всё, что уже в работе, увидит её), затем останавливаем неотправленный ответ бота и фиксируем реплики клиента,
    # и только потом кладём в историю реплику владельца: так порядок в истории совпадает с порядком в чате.
    # Бот молчит OWNER_TAKEOVER_SILENCE_MINUTES от ПОСЛЕДНЕГО сообщения владельца: каждое новое продлевает срок;
    # более длинную или бессрочную паузу, поставленную из админ-панели, сообщение владельца не сокращает
    silence_hours = settings.OWNER_TAKEOVER_SILENCE_MINUTES / 60.0
    newly_paused = not is_pause_active(user)
    until = None
    if newly_paused:
        until = await pause_bot(uid, silence_hours)
        await cancel_pending_cycle(uid)
    elif user.pause_until is not None and now_utc() + timedelta(hours=silence_hours) > as_utc(user.pause_until):
        await pause_bot(uid, silence_hours)

    await add_message(uid, "assistant", text or "[владелец отправил вложение]")
    await record_event("owner_message", uid)

    await escalation_digest.clear(uid)      # менеджер ведёт диалог сам: следующая передача начнёт новую карточку
    if newly_paused:
        await record_event("takeover", uid)
        await retire_cards(uid)      # прежние карточки о паузе этого клиента устарели
        await notify_owner(
            f"Вы написали клиенту сами: бот молчит до {to_business_tz(until):%d.%m %H:%M}.\n"
            f"Каждое Ваше сообщение продлевает паузу.",
            kind="takeover", user_external_id=uid)


# Сообщение клиенту по инициативе владельца (отмена, перенос записи). Сначала гасим неотправленный ответ бота на прошлую реплику
# клиента: иначе бот ответит «жду Вашего ответа» уже после сообщения владельца, и клиент получит два противоречащих ответа
async def send_owner_initiated(adapter: ChannelAdapter, uid: str, text: str) -> bool:
    chat_ref = await get_last_chat_ref(uid)
    if not chat_ref:
        return False
    await cancel_pending_cycle(uid)
    state = states[uid]
    # Как и ответ бота: «печатает…» с паузами, и событие об этой отправке не считается вмешательством владельца (иначе бот сам
    # поставил бы себя на паузу на час)
    state.sending = True
    try:
        await simulate_human_typing(adapter, chat_ref, text)
        sent_id = await adapter.send_text(chat_ref, text)
        state.last_bot_send_at = time.monotonic()
        if sent_id:
            bot_sent_ids.add(chat_ref, sent_id)
    except Exception:
        log.exception("Не удалось написать клиенту %s по инициативе владельца", uid)
        return False
    finally:
        state.sending = False
    await add_message(uid, "assistant", text)
    return True


# Сообщение клиенту по инициативе бота (напоминание о встрече, напоминание замолчавшему клиенту). В отличие от сообщения владельца
# оно ничего не прерывает: если бот прямо сейчас готовит клиенту ответ, отправка откладывается.
# Возвращает "sent", "busy" (идёт диалог), "paused" (диалог ведёт владелец), "no_chat" или "failed" (чаще всего закрыто окно 24 часа)
async def send_proactive(adapter: ChannelAdapter, uid: str, text: str) -> str:
    chat_ref = await get_last_chat_ref(uid)
    if not chat_ref:
        return "no_chat"
    if is_pause_active(await get_user(uid)):
        return "paused"
    state = states[uid]
    if (state.task and not state.task.done()) or state.sending or await get_pending_inbox(uid):
        return "busy"
    state.sending = True       # событие об этой отправке не должно считаться вмешательством владельца
    try:
        sent_id = await adapter.send_text(chat_ref, text)
        state.last_bot_send_at = time.monotonic()
        if sent_id:
            bot_sent_ids.add(chat_ref, sent_id)
    except Exception:
        log.info("Не удалось написать клиенту %s по инициативе бота (возможно, закрыто окно 24 часа)", uid)
        return "failed"
    finally:
        state.sending = False
    await add_message(uid, "assistant", text)
    return "sent"


# Владелец сам отправил клиенту то, что бот не смог (кнопка «Я отправил» или отправка того же текста): клиент проинформирован
async def finish_manual_send(uid: str, sent_text: str | None = None) -> str | None:
    pending = await get_pending(uid)
    if not pending:
        return None
    await clear_pending(uid)
    text = sent_text or pending.get("text") or ""
    draft_id = pending.get("draft_id")
    if draft_id:
        draft = await get_chat_draft(int(draft_id))
        if draft is not None and await claim_chat_draft(draft.id, "pending", "sent"):
            await record_event("draft_manual", uid)
            try:
                await commit_turn(uid, draft.incoming_text, text, list(draft.inbox_ids or []), draft.memory or {})
            except Exception:
                log.exception("Не удалось записать ход диалога клиента %s", uid)
                await mark_inbox(list(draft.inbox_ids or []), "processed")
            await _confirm_held((draft.memory or {}).get("held_booking_ids"))
            return "draft"
    await add_message(uid, "assistant", text)
    return "text"


# Останавливает ещё не отправленный ответ бота и переносит накопленные реплики клиента в историю (бот на паузе, ответа не будет)
async def cancel_pending_cycle(uid: str) -> None:
    state = states[uid]
    async with state.lock:
        if state.sending:
            return  # ответ уже уходит клиенту: останавливать поздно
        task = state.task
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        pending = await get_pending_inbox(uid)
        if pending:
            await add_message(uid, "user", "\n".join(m.text for m in pending))
            await mark_inbox([m.id for m in pending], "paused_logged")
        state.arrivals = []
        state.followup = False


# 6b. Запустить обработку накопленных сообщений клиента (кнопки «Вернуть боту», «Ответить сейчас» и фоновый повтор)
async def kick_pending(adapter: ChannelAdapter, uid: str) -> bool:
    pending = await get_pending_inbox(uid)
    if not pending or is_pause_active(await get_user(uid)):
        return False
    state = states[uid]
    async with state.lock:
        if state.task and not state.task.done():
            return False  # уже в работе
        now = time.monotonic()
        state.arrivals = [(m.id, now) for m in pending]
        state.followup = False
        state.task = asyncio.create_task(process_batch(uid, pending[0].chat_ref, adapter))
    return True


# Фоновый повтор: сообщения, оставшиеся в очереди после сбоя (до 3 попыток), без ожидания нового сообщения клиента.
# kick: как запускать обработку одного клиента (канал сам выбирает адаптер)
async def retry_stalled_inbox(kick: Callable[[str], Awaitable[bool]]) -> int:
    started = 0
    for uid, _ in await get_users_with_pending_inbox():
        try:
            if await kick(uid):
                started += 1
        except Exception:
            log.exception("Не удалось повторить обработку клиента %s", uid)  # сбой одного клиента не останавливает остальных
    return started


# Текст вместо голосового, которое бот не успел расшифровать до остановки
EXTRACT_LOST_TEXT = VOICE_FAILED_TEXT


# 7. После запуска: доработать то, что не успели обработать до остановки бота
async def recover_pending_inbox(adapter: ChannelAdapter) -> None:
    lost = await release_extracting(EXTRACT_LOST_TEXT)
    if lost:
        log.warning("Бот остановился во время расшифровки: %d сообщ. возвращены в очередь с просьбой написать текстом", lost)
    cutoff = now_utc() - timedelta(hours=settings.STALE_MESSAGE_HOURS)
    for uid, chat_ref in await get_users_with_pending_inbox():
        pending = await get_pending_inbox(uid)
        stale_ids = [m.id for m in pending if as_utc(m.received_at) < cutoff]
        if stale_ids:
            await mark_inbox(stale_ids, "stale")
            await notify_owner(f"{len(stale_ids)} сообщ. старше {settings.STALE_MESSAGE_HOURS} ч. оставлены без автоответа",
                               kind="stale", user_external_id=uid)
        fresh = [m for m in pending if m.id not in stale_ids]
        if not fresh:
            continue

        state = states[uid]
        try:
            state.sender_phone = await adapter.get_sender_phone(uid)
        except Exception:
            log.info("Не удалось получить профиль клиента %s при восстановлении", uid)
        now = time.monotonic()
        state.arrivals = [(m.id, now) for m in fresh]
        state.task = asyncio.create_task(process_batch(uid, chat_ref, adapter))
        log.info("Восстановлена обработка клиента %s: %d сообщ.", uid, len(fresh))
