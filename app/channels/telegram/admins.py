"""Кто управляет ботом. Главный админ задаётся ADMIN_TELEGRAM_ID, дополнительные (например, администратор агентства)
перечисляются в ADMIN_TELEGRAM_IDS. Карточки приходят каждому в личный чат с ботом, кнопки и команды работают у всех.

Номера сообщений Telegram в разных личных чатах совпадают, поэтому там, где бот запоминает своё сообщение по номеру
(карточка, на которую нужно ответить; карточка, которую нужно убрать), номер хранится вместе с порядковым номером админа."""
from app.config import settings

_REF_BASE = 10 ** 12      # номера сообщений Telegram намного меньше


def admin_ids() -> list[int]:
    return settings.admin_ids


def is_admin_id(user_id: int | None) -> bool:
    return user_id is not None and user_id in settings.admin_ids


def make_ref(chat_id: int | None, message_id: int | None) -> int | None:
    """Номер сообщения, уникальный среди чатов всех админов. У главного админа совпадает с номером сообщения."""
    if message_id is None:
        return None
    ids = settings.admin_ids
    if settings.OWNER_GROUP_ID and chat_id == settings.OWNER_GROUP_ID:
        index = len(ids)       # группа с темами занимает следующий слот после личных чатов админов
    else:
        index = ids.index(chat_id) if chat_id in ids else 0
    return int(message_id) + index * _REF_BASE


def msg_ref(message) -> int | None:
    if message is None:
        return None
    return make_ref(getattr(getattr(message, "chat", None), "id", None), getattr(message, "message_id", None))


def split_ref(ref: int) -> tuple[int, int]:
    """(id чата админа, номер сообщения в этом чате)."""
    ids = settings.admin_ids
    index = int(ref) // _REF_BASE
    if settings.OWNER_GROUP_ID and index == len(ids):
        return settings.OWNER_GROUP_ID, int(ref) % _REF_BASE
    return (ids[index] if index < len(ids) else ids[0]), int(ref) % _REF_BASE
