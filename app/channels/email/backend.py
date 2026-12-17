import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

import aioimaplib
import aiosmtplib

from app.config import settings

log = logging.getLogger(__name__)


class MailError(Exception):
    pass


class MailboxChanged(MailError):
    """Gmail перенумеровал письма (изменился UIDVALIDITY): сохранённый рубеж больше недействителен."""


@dataclass
class MailboxPosition:
    """Где сейчас «конец» ящика: uidvalidity меняется, если Gmail перенумеровал письма (тогда прежние номера недействительны)."""
    uidvalidity: int
    last_uid: int


class MailBackend(Protocol):
    """Всё, что почтовому конвейеру нужно от ящика. В тестах подставляется фейковая реализация, без сети."""

    # mailbox: "inbox" (Входящие) или "spam" (папка «Спам»; у каждой папки своя нумерация писем и свой рубеж)
    async def position(self, mailbox: str = "inbox") -> MailboxPosition: ...
    async def fetch_unseen(self, limit: int, after_uid: int = 0, expect_validity: int = 0,
                           mailbox: str = "inbox") -> list[tuple[str, bytes]]: ...
    async def mark_seen(self, uid: str, mailbox: str = "inbox") -> None: ...
    async def save_draft(self, message: EmailMessage) -> None: ...
    async def delete_draft(self, message_id: str) -> None: ...
    async def send(self, message: EmailMessage) -> None: ...


def _quote(value: str) -> str:
    """Строка в кавычках для команд IMAP (имена папок и значения заголовков с символами [ ] < > @ нельзя передавать «голыми»)."""
    return '"' + value.replace(chr(92), chr(92) * 2).replace('"', chr(92) + '"') + '"'


def _ok(response, action: str) -> None:
    if response.result != "OK":
        raise MailError(f"IMAP: {action} завершилось с результатом {response.result}")


def _uids(response) -> list[str]:
    """Номера из ответа SEARCH. Берём только числа: в зависимости от режима библиотека может оставить в строке слово SEARCH."""
    found: list[str] = []
    for line in response.lines:
        if isinstance(line, (bytes, bytearray)):
            found += [token for token in line.decode("utf-8", errors="ignore").split() if token.isdigit()]
    return found


def _uidvalidity(response) -> int:
    """UIDVALIDITY из ответа SELECT (приходит как «[UIDVALIDITY 123] UIDs valid»). 0 — не нашли: проверку тогда не делаем."""
    for line in response.lines:
        if isinstance(line, (bytes, bytearray)):
            match = re.search(r"UIDVALIDITY\s+(\d+)", line.decode("utf-8", errors="ignore"), re.IGNORECASE)
            if match:
                return int(match.group(1))
    return 0


def _folder_from_list(response, flag: str) -> str | None:
    """Имя папки с флагом SPECIAL-USE (Drafts, Junk, ...) из ответа LIST. Gmail называет системные папки по языку интерфейса
    ("[Gmail]/Черновики", "[Gmail]/Wersje robocze", "[Gmail]/Спам"), поэтому ищем по флагу, а не по названию.
    Имя возвращаем ровно так, как прислал сервер (оно в modified UTF-7)."""
    for line in response.lines:
        if not isinstance(line, (bytes, bytearray)):
            continue
        text = line.decode("utf-8", errors="ignore")
        if text.startswith("LIST "):
            text = text[5:]
        flags, _, rest = text.partition(")")
        if chr(92) + flag not in flags.lstrip("(").split():  # lstrip: флаг может стоять первым, сразу после «(»
            continue
        _, _, name = rest.strip().partition(" ")   # пропускаем разделитель иерархии ("/")
        name = name.strip()
        if name:
            return name if name.startswith('"') else _quote(name)
    return None


class ImapSmtpBackend:
    """Gmail по IMAP (чтение входящих, черновики) и SMTP (отправка). Пароль приложения Google, не пароль аккаунта.

    Соединение открывается на каждую операцию: опрос раз в минуту, а долгие простаивающие IMAP-соединения Gmail рвёт сам.
    Не проверено на живом ящике (разработка шла без доступа к почте): первый запуск делайте под наблюдением.
    """

    def __init__(self) -> None:
        if not settings.email_enabled:
            raise MailError("Почта не настроена: задайте GMAIL_ADDRESS и GMAIL_APP_PASSWORD в .env")
        self.address = settings.GMAIL_ADDRESS
        self._password = settings.GMAIL_APP_PASSWORD.get_secret_value()
        self._folders: dict[str, str] = {}  # системные папки, найденные по флагу SPECIAL-USE (запоминаем после первого поиска)

    async def _special_folder(self, client, flag: str, fallback: str) -> str:
        if flag not in self._folders:
            found = await client.list('""', '"*"')
            self._folders[flag] = (_folder_from_list(found, flag) if found.result == "OK" else None) or _quote(fallback)
        return self._folders[flag]

    async def _drafts_folder(self, client) -> str:
        return await self._special_folder(client, "Drafts", settings.GMAIL_DRAFTS_FOLDER)

    async def _mailbox_name(self, client, mailbox: str) -> str:
        if mailbox == "spam":
            return await self._special_folder(client, "Junk", settings.GMAIL_SPAM_FOLDER)  # у Gmail «Спам» имеет флаг \Junk
        return "INBOX"

    @asynccontextmanager
    async def _imap(self):
        client = aioimaplib.IMAP4_SSL(host=settings.IMAP_HOST, port=settings.IMAP_PORT)
        await client.wait_hello_from_server()
        try:
            _ok(await client.login(self.address, self._password), "вход")
            yield client
        finally:
            try:
                await client.logout()
            except Exception:
                log.debug("Не удалось корректно закрыть IMAP-соединение")

    async def position(self, mailbox: str = "inbox") -> MailboxPosition:
        """Номер последнего письма в папке и UIDVALIDITY: точка отсчёта «бот начал работать с этого момента»."""
        async with self._imap() as client:
            selected = await client.select(await self._mailbox_name(client, mailbox))
            _ok(selected, f"выбор папки {mailbox}")
            found = await client.uid_search("ALL")
            _ok(found, "поиск писем")
            return MailboxPosition(_uidvalidity(selected), max((int(u) for u in _uids(found)), default=0))

    async def fetch_unseen(self, limit: int, after_uid: int = 0, expect_validity: int = 0,
                           mailbox: str = "inbox") -> list[tuple[str, bytes]]:
        """Непрочитанные письма НОВЕЕ рубежа after_uid, от старых к новым. Всё, что было в ящике до подключения, не трогаем."""
        async with self._imap() as client:
            selected = await client.select(await self._mailbox_name(client, mailbox))
            _ok(selected, f"выбор папки {mailbox}")
            validity = _uidvalidity(selected)
            if expect_validity and validity and validity != expect_validity:
                raise MailboxChanged(f"UIDVALIDITY изменился: было {expect_validity}, стало {validity}")
            # uid("search", ...) библиотека не поддерживает (бросает Abort), поэтому uid_search.
            # Диапазон «N:*» в IMAP всегда включает последнее письмо, даже если его номер меньше N, поэтому номера фильтруем ещё и в коде
            found = await client.uid_search("UID", f"{after_uid + 1}:*", "UNSEEN")
            _ok(found, "поиск непрочитанных")
            uids = sorted((u for u in _uids(found) if int(u) > after_uid), key=int)[:limit]

            messages = []
            for uid in uids:
                fetched = await client.uid("fetch", uid, "(BODY.PEEK[])")  # PEEK: письмо остаётся непрочитанным, пока не создан черновик
                _ok(fetched, f"чтение письма {uid}")
                # Тело письма приходит литералом (bytearray); берём самый длинный фрагмент ответа
                raw = max((bytes(line) for line in fetched.lines if isinstance(line, (bytes, bytearray))), key=len, default=b"")
                if raw:
                    messages.append((uid, raw))
            return messages

    async def mark_seen(self, uid: str, mailbox: str = "inbox") -> None:
        async with self._imap() as client:
            _ok(await client.select(await self._mailbox_name(client, mailbox)), f"выбор папки {mailbox}")
            _ok(await client.uid("store", uid, "+FLAGS", "(" + chr(92) + "Seen)"), "пометка прочитанным")

    async def save_draft(self, message: EmailMessage) -> None:
        async with self._imap() as client:
            _ok(await client.append(message.as_bytes(), mailbox=await self._drafts_folder(client),
                                    flags=chr(92) + "Draft"), "сохранение черновика")

    async def delete_draft(self, message_id: str) -> None:
        async with self._imap() as client:
            _ok(await client.select(await self._drafts_folder(client)), "выбор папки черновиков")
            found = await client.uid_search("HEADER", "Message-ID", _quote(message_id))
            _ok(found, "поиск черновика")
            for uid in _uids(found):
                _ok(await client.uid("store", uid, "+FLAGS", "(" + chr(92) + "Deleted)"), "удаление черновика")
            _ok(await client.expunge(), "очистка папки черновиков")

    async def send(self, message: EmailMessage) -> None:
        await aiosmtplib.send(
            message, hostname=settings.SMTP_HOST, port=settings.SMTP_PORT, use_tls=True,
            username=self.address, password=self._password,
        )
