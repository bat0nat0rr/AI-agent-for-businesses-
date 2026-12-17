from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import Integer, String, cast, select, desc, func, update
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.core.timeutils import as_utc, business_day_start_utc, business_today_iso, hours_ago, now_utc
from app.db.base import async_session
from app.db.models import Booking, ChatDraft, Event, AppState, User, MessageHistory, EmailDraft, InboxMessage

MAX_PROCESSING_ATTEMPTS = 3


# 1. Найти клиента в базе или создать нового при первом обращении
async def get_or_create_user(external_id: str, channel: str) -> User:
    async with async_session() as session:
        result = await session.execute(select(User).where(User.external_id == external_id))
        user = result.scalar_one_or_none()

        if user is None:
            user = User(external_id=external_id, channel=channel, dossier={})
            session.add(user)
            try:
                await session.commit()
            except IntegrityError:
                # Параллельная задача успела создать того же клиента — берём готовую запись
                await session.rollback()
                result = await session.execute(select(User).where(User.external_id == external_id))
                return result.scalar_one()
            await session.refresh(user)

        return user


# 2. Найти клиента без создания (None, если он ещё не писал)
async def get_user(external_id: str) -> Optional[User]:
    async with async_session() as session:
        result = await session.execute(select(User).where(User.external_id == external_id))
        return result.scalar_one_or_none()


# 3. Сохранить новое сообщение (от клиента или от бота) в историю
async def add_message(user_external_id: str, role: str, content: str) -> None:
    async with async_session() as session:
        session.add(MessageHistory(user_external_id=user_external_id, role=role, content=content))
        await session.commit()


# 3a. Реплики клиента с датами (для сводки в теме клиента и проверки импорта): последние N по порядку от старых к новым и общее число
async def get_recent_messages_dated(user_external_id: str, limit: int = 15) -> tuple[list[dict], int]:
    async with async_session() as session:
        total = (await session.execute(
            select(func.count(MessageHistory.id)).where(MessageHistory.user_external_id == user_external_id))).scalar_one()
        rows = (await session.execute(
            select(MessageHistory).where(MessageHistory.user_external_id == user_external_id)
            .order_by(desc(MessageHistory.id)).limit(limit))).scalars().all()
    return [{"role": r.role, "content": r.content, "created_at": r.created_at} for r in reversed(rows)], int(total)


# 4. История для запроса к модели без «дыр». include_private=False скрывает ходы, в которых бот видел закрытые данные CRM
# (нужно после снятия подтверждения личности: иначе модель повторит свои прежние ответы с суммой оплаты). Реплики, уже вошедшие в сводку (id <= summarized_up_to_id), модель видит в сводке,
# а все остальные — целиком: так между сводкой и окном нет пропущенных реплик, а дублей почти нет.
# Берём не меньше HISTORY_WINDOW последних реплик и не больше HISTORY_HARD_LIMIT (если сжатие давно не удаётся).
async def get_history_for_prompt(user_external_id: str, include_private: bool = True) -> list[dict]:
    async with async_session() as session:
        user = (await session.execute(select(User).where(User.external_id == user_external_id))).scalar_one_or_none()
        cursor = user.summarized_up_to_id if user else 0

        stmt = select(MessageHistory).where(MessageHistory.user_external_id == user_external_id)
        if not include_private:
            stmt = stmt.where(MessageHistory.private.is_(False))
        rows = list(reversed((await session.execute(
            stmt.order_by(desc(MessageHistory.id)).limit(settings.HISTORY_HARD_LIMIT))).scalars().all()))

    unsummarized = sum(1 for row in rows if row.id > cursor)
    take = min(max(unsummarized, settings.HISTORY_WINDOW), settings.HISTORY_HARD_LIMIT)
    return [{"role": row.role, "content": row.content} for row in rows[-take:]]


# 4b. Реплики, вышедшие за окно и ещё не вошедшие в сводку (от старых к новым, не больше SUMMARY_MAX_ROWS_PER_RUN)
async def get_summary_batch(user_external_id: str) -> tuple[Optional[User], list[dict]]:
    async with async_session() as session:
        user = (await session.execute(select(User).where(User.external_id == user_external_id))).scalar_one_or_none()
        if user is None:
            return None, []
        stmt = (
            select(MessageHistory)
            .where(MessageHistory.user_external_id == user_external_id)
            .order_by(desc(MessageHistory.id))
            .offset(settings.HISTORY_WINDOW)   # пропускаем окно: эти реплики модель и так видит целиком
            .limit(500)
        )
        older = [row for row in reversed((await session.execute(stmt)).scalars().all()) if row.id > user.summarized_up_to_id]
        batch = [{"id": row.id, "role": row.role, "content": row.content, "private": row.private}
                 for row in older[: settings.SUMMARY_MAX_ROWS_PER_RUN]]
        return user, batch


async def save_summary(user_external_id: str, public: str, private: Optional[str], up_to_id: int) -> None:
    async with async_session() as session:
        await session.execute(
            update(User).where(User.external_id == user_external_id).values(
                conversation_summary=public, conversation_summary_private=private, summarized_up_to_id=up_to_id))
        await session.commit()


# 5. Сколько сообщений в истории клиента и когда было последнее (для логики приветствий).
# Считаем именно MessageHistory (обработанную переписку), а не входящие: свежая запись во входящих не делает диалог "продолжением".
async def get_conversation_state(user_external_id: str) -> tuple[int, Optional[datetime]]:
    async with async_session() as session:
        stmt = select(func.count(MessageHistory.id), func.max(MessageHistory.created_at)).where(
            MessageHistory.user_external_id == user_external_id
        )
        count, last_at = (await session.execute(stmt)).one()
        return count, (as_utc(last_at) if last_at else None)


# 6. Слияние новых фактов с досье: details дописываем, остальные поля заменяем свежим значением
def _merge_dossier(old: dict, new_facts: dict) -> dict:
    merged = dict(old or {})
    for key, value in new_facts.items():
        if key == "important_details":
            previous = merged.get("important_details")
            if previous and value in previous:
                continue
            merged[key] = (f"{previous}; {value}" if previous else value)[-1500:]  # хранится не больше 1500 последних символов
        else:
            merged[key] = value
    return merged


def _apply_memory(user: User, name, phone, language, new_dossier_facts, verified_phone) -> None:
    if name:
        user.name = name
    if phone:
        user.phone = phone
    if language:
        user.language = language
    if verified_phone:
        if user.verified_phone != verified_phone or user.verified_at is None:
            user.verified_at = now_utc()
        user.verified_phone = verified_phone
    if new_dossier_facts:
        user.dossier = _merge_dossier(user.dossier, new_dossier_facts)


# 7. Обновить анкету и долгосрочное JSON-досье клиента новыми фактами
async def update_user_memory(
    external_id: str,
    name: Optional[str] = None,
    phone: Optional[str] = None,
    language: Optional[str] = None,
    new_dossier_facts: Optional[dict] = None,
    verified_phone: Optional[str] = None
) -> None:
    async with async_session() as session:
        user = (await session.execute(select(User).where(User.external_id == external_id))).scalar_one_or_none()
        if user is None:
            return
        _apply_memory(user, name, phone, language, new_dossier_facts, verified_phone)
        await session.commit()


# 8. Зафиксировать ход диалога ОДНОЙ транзакцией после отправки ответа:
# реплика клиента + ответ бота + память о клиенте + пометка входящих как обработанных
async def commit_turn(
    external_id: str,
    user_text: str,
    reply_text: str,
    inbox_ids: list[int],
    memory: dict
) -> None:
    private = bool(memory.get("private_turn"))  # ход шёл с открытыми данными CRM: потом скрываем его из истории для модели
    async with async_session() as session:
        session.add(MessageHistory(user_external_id=external_id, role="user", content=user_text, private=private))
        session.add(MessageHistory(user_external_id=external_id, role="assistant", content=reply_text, private=private))

        user = (await session.execute(select(User).where(User.external_id == external_id))).scalar_one_or_none()
        if user is not None:
            _apply_memory(
                user,
                memory.get("name"),
                memory.get("phone"),
                memory.get("language"),
                memory.get("new_dossier_facts"),
                memory.get("verified_phone"),
            )

        if inbox_ids:
            await session.execute(
                update(InboxMessage).where(InboxMessage.id.in_(inbox_ids)).values(status="processed")
            )
        await session.commit()


# 9. Пауза бота для клиента (владелец перехватил диалог или сработала эскалация)
# Пауза «активна», только если она включена и срок (если задан) ещё не вышел. Просроченную паузу
# функции чтения считают снятой сразу, а в БД её снимает фоновая проверка expire_pauses (она же уведомляет владельца).
def is_pause_active(user: Optional[User], now: Optional[datetime] = None) -> bool:
    if user is None or not user.is_bot_paused:
        return False
    return user.pause_until is None or as_utc(user.pause_until) > (now or now_utc())


# hours=None -> бессрочная пауза (до ручного включения). Возвращает момент окончания паузы (None, если бессрочная)
async def pause_bot(external_id: str, hours: Optional[float] = None) -> Optional[datetime]:
    until = now_utc() + timedelta(hours=hours) if hours is not None else None
    async with async_session() as session:
        await session.execute(
            update(User).where(User.external_id == external_id).values(
                is_bot_paused=True, pause_until=until, pause_reminder_stage=0)
        )
        await session.commit()
    return until


# Продлевает временную паузу на hours часов, отсчитывая от её КОНЦА. Если пауза уже кончилась — отсчёт от текущего момента.
# Для бессрочной паузы и неизвестного клиента возвращает None (продлевать нечего).
async def extend_pause(external_id: str, hours: Optional[float] = None) -> Optional[datetime]:
    hours = settings.PAUSE_EXTEND_HOURS if hours is None else hours
    async with async_session() as session:
        user = (await session.execute(select(User).where(User.external_id == external_id))).scalar_one_or_none()
        if user is None or (user.is_bot_paused and user.pause_until is None):
            return None
        now = now_utc()
        base = as_utc(user.pause_until) if user.is_bot_paused and as_utc(user.pause_until) > now else now
        user.is_bot_paused = True
        user.pause_until = base + timedelta(hours=hours)
        user.pause_reminder_stage = 0  # новый срок -> напоминания за 3 ч и 1 ч снова актуальны
        await session.commit()
        return user.pause_until


async def resume_bot(external_id: str) -> None:
    async with async_session() as session:
        await session.execute(
            update(User).where(User.external_id == external_id).values(
                is_bot_paused=False, pause_until=None, pause_reminder_stage=0)
        )
        await session.commit()


# Снимает паузы, срок которых вышел. Возвращает id клиентов, которых вернули боту (чтобы уведомить владельца)
async def expire_pauses(now: Optional[datetime] = None) -> list[str]:
    now = now or now_utc()
    async with async_session() as session:
        stmt = select(User).where(User.is_bot_paused.is_(True), User.pause_until.is_not(None))
        expired = [u for u in (await session.execute(stmt)).scalars().all() if as_utc(u.pause_until) <= now]
        for user in expired:
            user.is_bot_paused = False
            user.pause_until = None
            user.pause_reminder_stage = 0
        await session.commit()
        return [u.external_id for u in expired]


async def list_paused() -> list[User]:
    async with async_session() as session:
        stmt = select(User).where(User.is_bot_paused.is_(True)).order_by(User.id)
        return [u for u in (await session.execute(stmt)).scalars().all() if is_pause_active(u)]


# Напоминания о конце временной паузы: за 3 часа (этап 1) и за 1 час (этап 2).
# Если пауза короткая, пропущенное напоминание не дублируется: отправляется только то, что ещё актуально.
PAUSE_REMINDER_STEPS = ((1.0, 2), (3.0, 1))  # (осталось не более часов, этап напоминания)


async def get_due_pause_reminders(now: Optional[datetime] = None) -> list[tuple[str, int, int, datetime]]:
    """Возвращает (id клиента, "за сколько часов", этап, момент окончания). Этап отмечает mark_pause_reminder после доставки карточки."""
    now = now or now_utc()
    async with async_session() as session:
        stmt = select(User).where(User.is_bot_paused.is_(True), User.pause_until.is_not(None))
        due = []
        for user in (await session.execute(stmt)).scalars().all():
            hours_left = (as_utc(user.pause_until) - now).total_seconds() / 3600
            if hours_left <= 0:
                continue  # пауза кончилась: об этом сообщит expire_pauses
            for threshold, stage in PAUSE_REMINDER_STEPS:
                if hours_left <= threshold and user.pause_reminder_stage < stage:
                    due.append((user.external_id, int(threshold), stage, as_utc(user.pause_until)))
                    break
        return due


async def mark_pause_reminder(external_id: str, stage: int) -> None:
    async with async_session() as session:
        await session.execute(update(User).where(User.external_id == external_id).values(pause_reminder_stage=stage))
        await session.commit()


# ---- СПИСОК КЛИЕНТОВ ДЛЯ АДМИН-ПАНЕЛИ ----

# Порядок: сначала те, кто писал недавно (последняя реплика в истории, а для новых без истории — дата создания)
async def list_client_ids() -> list[str]:
    async with async_session() as session:
        last_activity = func.coalesce(func.max(MessageHistory.created_at), User.created_at)
        stmt = (
            select(User.external_id)
            .outerjoin(MessageHistory, MessageHistory.user_external_id == User.external_id)
            .group_by(User.id)
            .order_by(desc(last_activity), desc(User.id))
        )
        return [row[0] for row in (await session.execute(stmt)).all()]


async def get_users_by_ids(external_ids: list[str]) -> list[User]:
    if not external_ids:
        return []
    async with async_session() as session:
        rows = (await session.execute(select(User).where(User.external_id.in_(external_ids)))).scalars().all()
    by_id = {u.external_id: u for u in rows}
    return [by_id[i] for i in external_ids if i in by_id]


# Запомнить, что владельцу уже отправлен запрос подтверждения личности для этого номера
async def set_verification_requested(external_id: str, phone_digits: str) -> None:
    async with async_session() as session:
        await session.execute(
            update(User).where(User.external_id == external_id).values(verification_requested_phone=phone_digits)
        )
        await session.commit()


# Данные для команды /status
async def get_status_counts() -> dict:
    async with async_session() as session:
        pending = (await session.execute(
            select(func.count(InboxMessage.id)).where(InboxMessage.status == "pending")
        )).scalar_one()
        users = (await session.execute(select(func.count(User.id)))).scalar_one()
    paused = await list_paused()
    return {
        "users": users,
        "pending": pending,
        "paused": len(paused),
        "paused_forever": sum(1 for u in paused if u.pause_until is None),
    }


# 10. Подтвердить, что клиент владеет этим номером (кнопка «Да» у владельца)
async def set_verified_phone(external_id: str, phone_digits: Optional[str]) -> None:  # None -> снять подтверждение
    async with async_session() as session:
        await session.execute(update(User).where(User.external_id == external_id).values(
            verified_phone=phone_digits, verified_at=now_utc() if phone_digits else None))
        await session.commit()


# 11. Кнопка «+25 сообщений»: разовое увеличение суточного лимита клиента (действует до конца текущих суток)
async def grant_bonus_daily_limit(external_id: str, extra: Optional[int] = None) -> None:
    extra = extra or settings.BONUS_DAILY_LIMIT_STEP
    today = business_today_iso()
    async with async_session() as session:
        user = (await session.execute(select(User).where(User.external_id == external_id))).scalar_one_or_none()
        if user is None:
            return
        user.bonus_daily_limit = (user.bonus_daily_limit if user.bonus_limit_day == today else 0) + extra
        user.bonus_limit_day = today
        await session.commit()


# ---- ВХОДЯЩИЕ СООБЩЕНИЯ (INBOX) ----

# 12. Записать входящее. Возвращает id, либо None, если такое сообщение уже есть (повторная доставка после catch_up/рестарта).
# chat_ref и message_id принимаются числом или строкой и хранятся строкой: у Telegram идентификаторы числовые, у Meta строковые
async def add_inbox_message(
    user_external_id: str,
    chat_ref: str | int,
    message_id: str | int,
    text: str,
    received_at: datetime,
    status: str = "pending",
    channel: str = "telegram",
    media_ref: Optional[str] = None
) -> Optional[int]:
    async with async_session() as session:
        row = InboxMessage(
            user_external_id=user_external_id,
            channel=channel,
            chat_ref=str(chat_ref),
            external_message_id=str(message_id),
            text=text,
            media_ref=media_ref,
            received_at=as_utc(received_at),
            status=status,
        )
        session.add(row)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return None
        return row.id


# Сообщения, которые бот сохранил, но не успел расшифровать (остановка во время расшифровки голосового): возвращаем их в очередь
# с запасным текстом, чтобы клиент не остался без ответа. Возвращает число таких строк
async def release_extracting(fallback_text: str) -> int:
    async with async_session() as session:
        result = await session.execute(update(InboxMessage).where(InboxMessage.status == "extracting")
                                       .values(status="pending", text=fallback_text))
        await session.commit()
        return result.rowcount or 0


async def inbox_message_exists(user_external_id: str, message_id: str | int) -> bool:
    async with async_session() as session:
        stmt = select(InboxMessage.id).where(
            InboxMessage.user_external_id == user_external_id,
            InboxMessage.external_message_id == str(message_id),
        )
        return (await session.execute(stmt)).first() is not None


async def get_inbox_message(user_external_id: str, message_id: str | int) -> Optional[InboxMessage]:
    async with async_session() as session:
        stmt = select(InboxMessage).where(
            InboxMessage.user_external_id == user_external_id,
            InboxMessage.external_message_id == str(message_id),
        )
        return (await session.execute(stmt)).scalars().first()


async def update_inbox_text(inbox_id: int, text: str) -> None:
    async with async_session() as session:
        await session.execute(update(InboxMessage).where(InboxMessage.id == inbox_id).values(text=text))
        await session.commit()


# Ожидающие ответа сообщения по идентификаторам канала. При удалении в личном чате Telegram не сообщает, в каком именно чате,
# но id сообщений в личных чатах сквозные в пределах аккаунта, поэтому поиск только по id однозначен. channel сужает поиск,
# когда у бота несколько каналов
async def get_pending_by_message_ids(message_ids: list[str | int], channel: str | None = None) -> list[InboxMessage]:
    if not message_ids:
        return []
    async with async_session() as session:
        stmt = select(InboxMessage).where(
            InboxMessage.external_message_id.in_([str(i) for i in message_ids]),
            InboxMessage.status == "pending",
        )
        if channel:
            stmt = stmt.where(InboxMessage.channel == channel)
        return list((await session.execute(stmt)).scalars().all())


async def get_pending_inbox(user_external_id: str) -> list[InboxMessage]:
    async with async_session() as session:
        stmt = (
            select(InboxMessage)
            .where(InboxMessage.user_external_id == user_external_id, InboxMessage.status == "pending")
            .order_by(InboxMessage.id)
        )
        return list((await session.execute(stmt)).scalars().all())


async def get_users_with_pending_inbox() -> list[tuple[str, str]]:
    async with async_session() as session:
        stmt = (
            select(InboxMessage.user_external_id, func.max(InboxMessage.chat_ref))
            .where(InboxMessage.status == "pending")
            .group_by(InboxMessage.user_external_id)
        )
        return [(uid, chat_ref) for uid, chat_ref in (await session.execute(stmt)).all()]


async def mark_inbox(ids: list[int], status: str) -> None:
    if not ids:
        return
    async with async_session() as session:
        await session.execute(update(InboxMessage).where(InboxMessage.id.in_(ids)).values(status=status))
        await session.commit()


# Кнопка «Ответить сейчас» под карточкой о старом сообщении: возвращает такие сообщения в очередь как свежие.
# Возвращает id вернувшихся строк (пусто, если текста для ответа не сохранилось)
async def requeue_stale(user_external_id: str) -> list[int]:
    async with async_session() as session:
        stmt = select(InboxMessage).where(
            InboxMessage.user_external_id == user_external_id,
            InboxMessage.status == "stale",
            InboxMessage.text != "",
        )
        rows = list((await session.execute(stmt)).scalars().all())
        for row in rows:
            row.status = "pending"
            row.received_at = now_utc()
        await session.commit()
        return [row.id for row in rows]


# При сбое обработки считаем попытку; после MAX_PROCESSING_ATTEMPTS сообщение помечается failed, чтобы не зацикливаться
async def mark_inbox_failed(ids: list[int]) -> None:
    if not ids:
        return
    async with async_session() as session:
        await session.execute(
            update(InboxMessage).where(InboxMessage.id.in_(ids)).values(attempts=InboxMessage.attempts + 1)
        )
        await session.execute(
            update(InboxMessage)
            .where(InboxMessage.id.in_(ids), InboxMessage.attempts >= MAX_PROCESSING_ATTEMPTS)
            .values(status="failed")
        )
        await session.commit()


# ---- ЛИМИТЫ ----

@dataclass
class RateLimitVerdict:
    allowed: bool
    first_violation: bool = False  # первое превышение в этом окне: именно тогда пишем владельцу, чтобы не засыпать его уведомлениями
    window: str = ""               # "hour" | "day"
    reached: str = ""              # сообщение разрешено, но оно последнее в лимите: "hour" | "day" (владельцу пишем сразу после ответа)


# 13. Проверка лимитов ДО записи нового сообщения (25 в час, 60 в календарные сутки; разовый бонус кнопки «+25» увеличивает оба)
async def check_rate_limit(user_external_id: str, now: Optional[datetime] = None) -> RateLimitVerdict:
    now = now or now_utc()
    hour_start = hours_ago(1, now)
    day_start = business_day_start_utc(now)

    async with async_session() as session:
        user = (await session.execute(select(User).where(User.external_id == user_external_id))).scalar_one_or_none()
        bonus = user.bonus_daily_limit if user and user.bonus_limit_day == business_today_iso(now) else 0

        async def count(since: datetime, status: Optional[str] = None) -> int:
            stmt = select(func.count(InboxMessage.id)).where(
                InboxMessage.user_external_id == user_external_id,
                InboxMessage.received_at >= since,
            )
            # Ждущие из-за лимита сообщения в счёт лимита не входят: иначе они сами продлевали бы блокировку
            stmt = stmt.where(InboxMessage.status == status) if status else stmt.where(InboxMessage.status.notin_(("stale", "rate_limited")))
            return (await session.execute(stmt)).scalar_one()

        hour_limit, day_limit = settings.RATE_LIMIT_PER_HOUR + bonus, settings.RATE_LIMIT_PER_DAY + bonus
        hour_count, day_count = await count(hour_start), await count(day_start)
        if hour_count >= hour_limit:
            return RateLimitVerdict(False, await count(hour_start, "rate_limited") == 0, "hour")
        if day_count >= day_limit:
            return RateLimitVerdict(False, await count(day_start, "rate_limited") == 0, "day")
        reached = "hour" if hour_count + 1 >= hour_limit else ("day" if day_count + 1 >= day_limit else "")
        return RateLimitVerdict(True, reached=reached)


# Сообщения, которые ждали из-за лимита, возвращаются в очередь (текст у них есть только у обычных текстовых сообщений;
# старше STALE_MESSAGE_HOURS и без текста не отвечаем). Возвращает id строк, поставленных в очередь
async def release_rate_limited(user_external_id: str) -> list[int]:
    cutoff = hours_ago(settings.STALE_MESSAGE_HOURS)
    async with async_session() as session:
        rows = list((await session.execute(select(InboxMessage).where(
            InboxMessage.user_external_id == user_external_id, InboxMessage.status == "rate_limited"))).scalars().all())
        released = []
        for row in rows:
            fresh = as_utc(row.received_at) >= cutoff
            if row.text and fresh:
                row.status = "pending"
                released.append(row.id)
            elif row.media_ref and fresh:
                continue        # голосовое без текста: его расшифрует и вернёт в очередь pipeline.release_held
            else:
                row.status = "stale"
        await session.commit()
        return released


async def get_rate_limited_media(user_external_id: str) -> list[InboxMessage]:
    """Ждущие из-за лимита сообщения без текста, у которых сохранена ссылка на файл (голосовые): их ещё нужно расшифровать."""
    async with async_session() as session:
        stmt = select(InboxMessage).where(
            InboxMessage.user_external_id == user_external_id, InboxMessage.status == "rate_limited",
            InboxMessage.media_ref.is_not(None)).order_by(InboxMessage.id)
        return [row for row in (await session.execute(stmt)).scalars().all() if not row.text]


async def get_users_with_held_messages() -> list[str]:
    async with async_session() as session:
        stmt = select(InboxMessage.user_external_id).where(InboxMessage.status == "rate_limited").distinct()
        return list((await session.execute(stmt)).scalars().all())


# ---- СЛУЖЕБНЫЕ ЗНАЧЕНИЯ (переживают перезапуск) ----

async def get_state(key: str) -> Optional[str]:
    async with async_session() as session:
        row = (await session.execute(select(AppState).where(AppState.key == key))).scalar_one_or_none()
        return row.value if row else None


async def get_states_with_prefix(prefix: str) -> dict[str, str]:
    async with async_session() as session:
        rows = (await session.execute(select(AppState).where(AppState.key.startswith(prefix, autoescape=True)))).scalars().all()
        return {row.key: row.value for row in rows}


async def set_state(key: str, value: str) -> None:
    async with async_session() as session:
        row = (await session.execute(select(AppState).where(AppState.key == key))).scalar_one_or_none()
        if row is None:
            session.add(AppState(key=key, value=value))
        else:
            row.value = value
        await session.commit()


# Атомарный счётчик в служебной таблице: увеличивает значение одним UPDATE, поэтому два одновременных ответа не «потеряют» единицу.
# Возвращает новое значение. Первый вызов создаёт запись (при гонке двух первых вызовов второй просто повторяет UPDATE)
async def incr_state(key: str) -> int:
    for _ in range(3):
        async with async_session() as session:
            result = await session.execute(
                update(AppState).where(AppState.key == key).values(value=cast(cast(AppState.value, Integer) + 1, String)))
            if result.rowcount == 0:
                session.add(AppState(key=key, value="1"))
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                continue
        return int(await get_state(key) or 0)
    raise RuntimeError(f"Не удалось увеличить счётчик {key}")


# ---- ПОЧТОВЫЕ ЧЕРНОВИКИ (шаг 7) ----

# 14. Сохранить сгенерированный Умный Черновик. Возвращает None, если на это письмо черновик уже есть (повторная доставка)
async def create_email_draft(
    gmail_draft_id: str,
    client_email: str,
    subject: str,
    draft_text: str,
    incoming_message_id: str,
    incoming_text: str,
    in_reply_to: str = "",
    references: str = "",
    private_turn: bool = False,
    received_at: Optional[datetime] = None,
    from_spam: bool = False
) -> Optional[EmailDraft]:
    async with async_session() as session:
        draft = EmailDraft(
            gmail_draft_id=gmail_draft_id,
            client_email=client_email,
            subject=subject[:500],
            draft_text=draft_text,
            incoming_message_id=incoming_message_id,
            incoming_text=incoming_text,
            in_reply_to=in_reply_to[:255],
            references=references[:2000],
            private_turn=private_turn,
            received_at=as_utc(received_at) if received_at else None,
            from_spam=from_spam,
        )
        session.add(draft)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return None
        await session.refresh(draft)
        return draft


async def get_email_draft(draft_id: int) -> Optional[EmailDraft]:
    async with async_session() as session:
        return (await session.execute(select(EmailDraft).where(EmailDraft.id == draft_id))).scalar_one_or_none()


async def email_draft_exists(incoming_message_id: str) -> bool:
    async with async_session() as session:
        stmt = select(EmailDraft.id).where(EmailDraft.incoming_message_id == incoming_message_id)
        return (await session.execute(stmt)).first() is not None


async def get_email_draft_by_prompt(prompt_message_id: int) -> Optional[EmailDraft]:
    async with async_session() as session:
        stmt = select(EmailDraft).where(
            EmailDraft.edit_prompt_message_id == prompt_message_id, EmailDraft.status == "pending")
        return (await session.execute(stmt)).scalars().first()


# Атомарная смена статуса: срабатывает только если сейчас статус ровно from_status (защита от двойного нажатия кнопок)
async def claim_email_draft(draft_id: int, from_status: str, to_status: str) -> bool:
    async with async_session() as session:
        result = await session.execute(
            update(EmailDraft).where(EmailDraft.id == draft_id, EmailDraft.status == from_status).values(status=to_status))
        await session.commit()
        return result.rowcount == 1


async def update_email_draft(draft_id: int, **fields) -> None:
    async with async_session() as session:
        await session.execute(update(EmailDraft).where(EmailDraft.id == draft_id).values(**fields))
        await session.commit()


# Черновики, карточка по которым не дошла до владельца (админ-бот был недоступен): повторяем отправку карточки
async def get_drafts_without_preview() -> list[EmailDraft]:
    async with async_session() as session:
        stmt = select(EmailDraft).where(EmailDraft.status == "pending", EmailDraft.preview_sent.is_(False))
        return list((await session.execute(stmt)).scalars().all())


# Неотправленные черновики клиента (ждут решения владельца или уже отправляются), от старых к новым.
# Нужны как контекст для следующего письма того же клиента: в историю диалога они попадают только после отправки
async def get_pending_drafts(client_email: str, exclude_id: Optional[int] = None, limit: int = 3) -> list[EmailDraft]:
    async with async_session() as session:
        stmt = select(EmailDraft).where(
            EmailDraft.client_email == client_email, EmailDraft.status.in_(("pending", "sending")))
        if exclude_id is not None:
            stmt = stmt.where(EmailDraft.id != exclude_id)
        rows = (await session.execute(stmt.order_by(desc(EmailDraft.id)).limit(limit))).scalars().all()
        return list(reversed(rows))


# Сколько черновиков по письмам из папки «Спам» создано с указанного момента (суточный предел защищает от настоящего спама)
async def count_spam_drafts_since(since: datetime) -> int:
    async with async_session() as session:
        stmt = select(func.count(EmailDraft.id)).where(EmailDraft.from_spam.is_(True), EmailDraft.created_at >= since)
        return (await session.execute(stmt)).scalar_one()


async def count_email_drafts_since(client_email: str, since: datetime) -> int:
    async with async_session() as session:
        stmt = select(func.count(EmailDraft.id)).where(
            EmailDraft.client_email == client_email, EmailDraft.created_at >= since)
        return (await session.execute(stmt)).scalar_one()


# ---- ЧЕРНОВИКИ ОТВЕТОВ В ЧАТАХ (режим «Черновики») ----

async def create_chat_draft(user_external_id: str, channel: str, chat_ref: str, incoming_text: str, draft_text: str,
                            inbox_ids: list[int], memory: dict) -> ChatDraft:
    async with async_session() as session:
        draft = ChatDraft(user_external_id=user_external_id, channel=channel, chat_ref=chat_ref, incoming_text=incoming_text,
                          draft_text=draft_text, inbox_ids=list(inbox_ids), memory=dict(memory))
        session.add(draft)
        await session.commit()
        await session.refresh(draft)
        return draft


async def get_chat_draft(draft_id: int) -> Optional[ChatDraft]:
    async with async_session() as session:
        return (await session.execute(select(ChatDraft).where(ChatDraft.id == draft_id))).scalar_one_or_none()


async def get_chat_draft_by_prompt(prompt_message_id: int) -> Optional[ChatDraft]:
    async with async_session() as session:
        stmt = select(ChatDraft).where(
            ChatDraft.edit_prompt_message_id == prompt_message_id, ChatDraft.status == "pending")
        return (await session.execute(stmt)).scalars().first()


async def get_pending_chat_drafts(user_external_id: str) -> list[ChatDraft]:
    async with async_session() as session:
        stmt = select(ChatDraft).where(ChatDraft.user_external_id == user_external_id, ChatDraft.status == "pending")
        return list((await session.execute(stmt)).scalars().all())


# Атомарная смена статуса: срабатывает только если сейчас статус ровно from_status (защита от двойного нажатия кнопок)
async def claim_chat_draft(draft_id: int, from_status: str, to_status: str) -> bool:
    async with async_session() as session:
        result = await session.execute(
            update(ChatDraft).where(ChatDraft.id == draft_id, ChatDraft.status == from_status).values(status=to_status))
        await session.commit()
        return result.rowcount == 1


async def update_chat_draft(draft_id: int, **fields) -> None:
    async with async_session() as session:
        await session.execute(update(ChatDraft).where(ChatDraft.id == draft_id).values(**fields))
        await session.commit()


# Вернуть строки входящих в очередь: клиент дописал, и черновик на них заменяется новым ответом на всю пачку
async def requeue_inbox(ids: list[int]) -> None:
    if not ids:
        return
    async with async_session() as session:
        await session.execute(
            update(InboxMessage).where(InboxMessage.id.in_(ids), InboxMessage.status == "drafted").values(status="pending"))
        await session.commit()


# ---- ЗАПИСИ НА ВСТРЕЧИ ----

ACTIVE_BOOKING_STATUSES = ("confirmed", "awaiting", "held")


async def create_booking(user_external_id: str, client_name: str, contact: str, service: str, start_at: datetime,
                         end_at: datetime, status: str = "confirmed", event_id: Optional[str] = None, note: str = "",
                         meeting_format: str = "") -> Booking:
    async with async_session() as session:
        booking = Booking(user_external_id=user_external_id, client_name=client_name, contact=contact, service=service,
                          start_at=as_utc(start_at), end_at=as_utc(end_at), status=status, event_id=event_id, note=note,
                          meeting_format=meeting_format or "")
        session.add(booking)
        await session.commit()
        await session.refresh(booking)
        return booking


async def get_booking(booking_id: int) -> Optional[Booking]:
    async with async_session() as session:
        return (await session.execute(select(Booking).where(Booking.id == booking_id))).scalar_one_or_none()


async def update_booking(booking_id: int, **fields) -> None:
    async with async_session() as session:
        await session.execute(update(Booking).where(Booking.id == booking_id).values(**fields))
        await session.commit()


# Занятые окна по нашей базе: подтверждённые записи и записи, ждущие ответа клиента на перенос (для них занят и предложенный интервал)
async def get_active_bookings_between(start: datetime, end: datetime) -> list[Booking]:
    async with async_session() as session:
        stmt = select(Booking).where(Booking.status.in_(ACTIVE_BOOKING_STATUSES),
                                     Booking.start_at < as_utc(end), Booking.end_at > as_utc(start) - timedelta(hours=12))
        return list((await session.execute(stmt)).scalars().all())


async def list_bookings(statuses: tuple[str, ...], *, upcoming: Optional[bool] = None, limit: int = 20,
                        offset: int = 0) -> tuple[list[Booking], int]:
    """upcoming=True: начало не раньше сейчас (от ближайшей); False: уже прошедшие (от свежих); None: без фильтра по времени."""
    async with async_session() as session:
        stmt = select(Booking).where(Booking.status.in_(statuses))
        if upcoming is True:
            stmt = stmt.where(Booking.start_at >= now_utc()).order_by(Booking.start_at)
        elif upcoming is False:
            stmt = stmt.where(Booking.start_at < now_utc()).order_by(desc(Booking.start_at))
        else:
            stmt = stmt.order_by(Booking.start_at)
        total = len((await session.execute(stmt)).scalars().all())
        rows = list((await session.execute(stmt.limit(limit).offset(offset))).scalars().all())
        return rows, total


async def get_awaiting_booking(user_external_id: str) -> Optional[Booking]:
    async with async_session() as session:
        stmt = (select(Booking).where(Booking.user_external_id == user_external_id, Booking.status == "awaiting")
                .order_by(desc(Booking.id)))
        return (await session.execute(stmt)).scalars().first()


# Куда писать клиенту, когда ответ инициирует владелец (перенос записи): последняя ссылка на его чат из входящих
async def get_last_chat_ref(user_external_id: str) -> Optional[str]:
    async with async_session() as session:
        stmt = (select(InboxMessage.chat_ref).where(InboxMessage.user_external_id == user_external_id)
                .order_by(desc(InboxMessage.id)).limit(1))
        return (await session.execute(stmt)).scalar_one_or_none()


async def list_user_bookings(user_external_id: str, limit: int = 5) -> list[Booking]:
    async with async_session() as session:
        stmt = (select(Booking).where(Booking.user_external_id == user_external_id).order_by(desc(Booking.id)).limit(limit))
        return list((await session.execute(stmt)).scalars().all())


# ---- НАПОМИНАНИЯ ----

# Клиенты, писавшие после указанного момента, и время их последнего сообщения (служебные реплики с минусом в номере не считаются)
async def list_last_client_messages(since: datetime) -> list[tuple[str, datetime]]:
    async with async_session() as session:
        stmt = (select(InboxMessage.user_external_id, func.max(InboxMessage.received_at))
                .where(InboxMessage.received_at >= as_utc(since), InboxMessage.external_message_id.notlike("-%"))
                .group_by(InboxMessage.user_external_id))
        return [(uid, as_utc(moment)) for uid, moment in (await session.execute(stmt)).all()]


async def get_last_message_role(user_external_id: str) -> Optional[str]:
    async with async_session() as session:
        stmt = (select(MessageHistory.role).where(MessageHistory.user_external_id == user_external_id)
                .order_by(desc(MessageHistory.id)).limit(1))
        return (await session.execute(stmt)).scalar_one_or_none()


async def has_events_since(user_external_id: str, kinds: tuple[str, ...], since: datetime) -> bool:
    async with async_session() as session:
        stmt = select(func.count(Event.id)).where(Event.user_external_id == user_external_id, Event.kind.in_(kinds),
                                                  Event.created_at >= as_utc(since))
        return bool((await session.execute(stmt)).scalar_one())


# ---- ЖУРНАЛ СОБЫТИЙ И ОТЧЁТ ----

async def create_event(kind: str, user_external_id: Optional[str] = None, data: Optional[dict] = None) -> None:
    async with async_session() as session:
        session.add(Event(kind=kind, user_external_id=user_external_id, data=data or {}))
        await session.commit()


async def count_events_by_kind(start: datetime, end: datetime) -> dict[str, int]:
    async with async_session() as session:
        stmt = (select(Event.kind, func.count()).where(Event.created_at >= as_utc(start), Event.created_at < as_utc(end))
                .group_by(Event.kind))
        return {kind: count for kind, count in (await session.execute(stmt)).all()}


async def first_event_time() -> Optional[datetime]:
    async with async_session() as session:
        value = (await session.execute(select(func.min(Event.created_at)))).scalar_one_or_none()
        return as_utc(value) if value else None


async def report_inbox_rows(start: datetime, end: datetime) -> list:
    """Обращения за период с именем клиента: строки с полями received_at, user_external_id, channel, status, text, name."""
    async with async_session() as session:
        stmt = (select(InboxMessage.received_at.label("received_at"), InboxMessage.user_external_id.label("user_external_id"),
                       InboxMessage.channel.label("channel"), InboxMessage.status.label("status"), InboxMessage.text.label("text"),
                       User.name.label("name"))
                .join(User, User.external_id == InboxMessage.user_external_id, isouter=True)
                .where(InboxMessage.received_at >= as_utc(start), InboxMessage.received_at < as_utc(end))
                .order_by(InboxMessage.received_at))
        rows = (await session.execute(stmt)).all()
        return [r._replace(received_at=as_utc(r.received_at)) if hasattr(r, "_replace") else r for r in rows]


async def count_new_users(start: datetime, end: datetime) -> int:
    async with async_session() as session:
        stmt = select(func.count()).select_from(User).where(User.created_at >= as_utc(start), User.created_at < as_utc(end))
        return (await session.execute(stmt)).scalar_one()


async def count_bookings_by_status(start: datetime, end: datetime) -> dict[str, int]:
    async with async_session() as session:
        stmt = (select(Booking.status, func.count()).where(Booking.created_at >= as_utc(start), Booking.created_at < as_utc(end))
                .group_by(Booking.status))
        return {status: count for status, count in (await session.execute(stmt)).all()}


# ---- ПОЛНАЯ ВЫГРУЗКА ДАННЫХ ----

async def export_users() -> list[User]:
    async with async_session() as session:
        return list((await session.execute(select(User).order_by(User.id))).scalars().all())


async def export_messages() -> list[MessageHistory]:
    async with async_session() as session:
        return list((await session.execute(select(MessageHistory).order_by(MessageHistory.id))).scalars().all())


async def export_bookings() -> list[Booking]:
    async with async_session() as session:
        return list((await session.execute(select(Booking).order_by(Booking.id))).scalars().all())


# Удержанные (режим «Черновики») записи, ответ по которым так и не отправили: освобождаем время
async def release_old_held(hours: float = 24.0) -> int:
    async with async_session() as session:
        result = await session.execute(update(Booking).where(Booking.status == "held", Booking.created_at < hours_ago(hours))
                                       .values(status="cancelled", note="Ответ не был отправлен клиенту за сутки"))
        await session.commit()
        return result.rowcount or 0


# Сколько из этих сообщений исчерпали попытки и помечены failed
async def count_failed_inbox(ids: list[int]) -> int:
    if not ids:
        return 0
    async with async_session() as session:
        stmt = select(func.count(InboxMessage.id)).where(InboxMessage.id.in_(ids), InboxMessage.status == "failed")
        return (await session.execute(stmt)).scalar_one()
