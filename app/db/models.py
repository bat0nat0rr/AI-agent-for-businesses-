from datetime import datetime, timezone
from typing import Optional
from sqlalchemy import String, Text, Boolean, ForeignKey, JSON, DateTime, BigInteger, Integer, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from app.db.base import Base


# ТАБЛИЦА 1: Профиль клиента и его долгосрочная память
class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    external_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    channel: Mapped[str] = mapped_column(String(32))

    name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    phone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    language: Mapped[str] = mapped_column(String(10), default="ru")

    dossier: Mapped[dict] = mapped_column(JSON, default=dict)
    # Сводка прошлого диалога. Публичная строится только из реплик БЕЗ закрытых данных CRM и показывается модели всегда;
    # полная (conversation_summary_private) строится из всех реплик и показывается, только пока личность подтверждена.
    conversation_summary: Mapped[str] = mapped_column(Text, default="")
    conversation_summary_private: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    summarized_up_to_id: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # id последней реплики, вошедшей в сводку

    # Пауза бота. is_bot_paused=True и pause_until=None — бессрочно (до ручного включения),
    # с pause_until — временная пауза, которая кончается сама.
    is_bot_paused: Mapped[bool] = mapped_column(Boolean, default=False)
    pause_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Какие напоминания о конце паузы уже отправлены: 0 — никаких, 1 — за 3 часа, 2 — за 1 час. Сбрасывается при смене срока паузы
    pause_reminder_stage: Mapped[int] = mapped_column(Integer, default=0)

    # Для какого номера владельцу уже отправлен запрос «подтвердить личность» (чтобы не спрашивать повторно)
    verification_requested_phone: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    # Номер (последние 9 цифр), владение которым подтверждено: совпал sender.phone или владелец нажал «Да».
    # Чувствительные поля CRM открываются, только если номер карточки совпадает с этим значением.
    verified_phone: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # Когда личность подтверждена (по нему отличаем нового клиента от действующего). None у подтверждённых до появления колонки
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Разовое увеличение суточного лимита (кнопка в админ-панели): действует только в указанный день.
    bonus_daily_limit: Mapped[int] = mapped_column(Integer, default=0)
    bonus_limit_day: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )


# ТАБЛИЦА 2: Архив всех сообщений (для контекстного окна Sliding Window)
class MessageHistory(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_external_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("users.external_id", ondelete="CASCADE"),
        index=True
    )
    role: Mapped[str] = mapped_column(String(20))
    content: Mapped[str] = mapped_column(Text)
    # True, если бот в этом ходе видел закрытые данные CRM (оплата, номер дела, заметки): такие реплики не показываем модели,
    # когда личность клиента не подтверждена (например, владелец снял подтверждение)
    private: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )


# ТАБЛИЦА 3: Умные черновики Gmail (ожидающие отправки по кнопке из Telegram)
class EmailDraft(Base):
    __tablename__ = "email_drafts"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    gmail_draft_id: Mapped[str] = mapped_column(String(255), unique=True)  # Message-ID самого черновика (по нему его находим в Gmail)
    client_email: Mapped[str] = mapped_column(String(255), index=True)
    subject: Mapped[str] = mapped_column(String(500))
    draft_text: Mapped[str] = mapped_column(Text)
    is_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    # pending -> ждёт решения владельца; sent -> отправлен; deleted -> удалён владельцем
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    incoming_message_id: Mapped[str] = mapped_column(String(255), unique=True)  # Message-ID письма клиента: защита от дублей
    incoming_text: Mapped[str] = mapped_column(Text, default="")                # что написал клиент (для истории диалога)
    in_reply_to: Mapped[str] = mapped_column(String(255), default="")
    references: Mapped[str] = mapped_column(String(2000), default="")
    private_turn: Mapped[bool] = mapped_column(Boolean, default=False)           # ответ составлен с открытыми данными CRM
    preview_sent: Mapped[bool] = mapped_column(Boolean, default=False)           # карточка с кнопками доставлена владельцу
    edit_prompt_message_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)  # сообщение «пришлите новый текст»
    received_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)  # когда клиент отправил письмо
    from_spam: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")             # письмо найдено в папке «Спам»
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )


# ТАБЛИЦА 5: Служебные значения «ключ -> значение», которые должны переживать перезапуск
# (например, рубеж почты: с какого письма бот начал работать)
class AppState(Base):
    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


# ТАБЛИЦА 4: Входящие сообщения клиентов. Пишутся сразу при получении, до любой обработки,
# чтобы перезапуск не терял сообщения, а лимиты считались по факту прихода.
# status: pending | processed | paused_logged | rate_limited | stale | failed | deleted
class InboxMessage(Base):
    __tablename__ = "inbox"
    __table_args__ = (
        UniqueConstraint("user_external_id", "external_message_id", name="uq_inbox_user_message"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_external_id: Mapped[str] = mapped_column(String(128), index=True)
    channel: Mapped[str] = mapped_column(String(16), default="telegram", server_default="telegram")
    # Куда отвечать: идентификатор чата в своей системе канала (Telegram: число, WhatsApp, Instagram: строка). Всегда строка
    chat_ref: Mapped[str] = mapped_column(String(128))
    # Идентификатор сообщения в системе канала (строка: у Meta он нечисловой)
    external_message_id: Mapped[str] = mapped_column(String(128))
    text: Mapped[str] = mapped_column(Text, default="")
    # Сообщение без текста (голосовое), которое ждёт из-за лимита: как получить его текст позже (например, «voice:<file_id>:<сек>:<байт>»).
    # Расшифровка платная, поэтому делается только когда владелец поднял лимит или лимит освободился
    media_ref: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )


# ТАБЛИЦА 6: Черновики ответов клиентам в чатах (режим «Черновики»): бот подготовил ответ, владелец решает по кнопкам.
# status: pending (ждёт решения) | sending | sent | closed (владелец ответил сам) | superseded (клиент написал ещё)
class ChatDraft(Base):
    __tablename__ = "chat_drafts"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_external_id: Mapped[str] = mapped_column(String(128), index=True)
    channel: Mapped[str] = mapped_column(String(16), default="telegram")
    chat_ref: Mapped[str] = mapped_column(String(128))
    incoming_text: Mapped[str] = mapped_column(Text, default="")        # что написал клиент (склеенная пачка)
    draft_text: Mapped[str] = mapped_column(Text)                        # ответ бота; владелец может его править
    inbox_ids: Mapped[list] = mapped_column(JSON, default=list)          # строки входящих, на которые это ответ
    memory: Mapped[dict] = mapped_column(JSON, default=dict)             # что запомнить о клиенте, когда ответ уйдёт
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    preview_sent: Mapped[bool] = mapped_column(Boolean, default=False)   # карточка с кнопками доставлена владельцу
    edit_prompt_message_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )


# ТАБЛИЦА 7: Записи на встречи. status: confirmed (в календаре) | awaiting (владелец предложил перенос, ждём ответа клиента) |
# failed (не удалось записать в календарь, нужно вмешательство владельца) | cancelled
class Booking(Base):
    __tablename__ = "bookings"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_external_id: Mapped[str] = mapped_column(String(128), index=True)
    client_name: Mapped[str] = mapped_column(String(200), default="")
    contact: Mapped[str] = mapped_column(String(200), default="")
    service: Mapped[str] = mapped_column(String(300), default="")
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(12), default="confirmed", index=True)
    event_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)           # событие в календаре
    proposed_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)  # предложенный перенос
    note: Mapped[str] = mapped_column(Text, default="")                                   # причина сбоя или отказа клиента
    # Формат встречи, выбранный клиентом: office | online | phone; пусто у записей, созданных до появления этого поля
    meeting_format: Mapped[str] = mapped_column(String(16), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )


# ТАБЛИЦА 8: Журнал событий для отчёта владельцу (ответ бота, передача менеджеру, действия владельца)
class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)
    user_external_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        index=True
    )
