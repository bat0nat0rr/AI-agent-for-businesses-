import hashlib
import html
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parsedate_to_datetime, parseaddr

from email_reply_parser import EmailReplyParser

# Адреса, от которых письма заведомо автоматические: отвечать на них нельзя, иначе два робота начнут переписываться
_AUTOMATIC_SENDER_PARTS = ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster", "notifications@")


@dataclass
class IncomingEmail:
    uid: str
    message_id: str
    from_addr: str
    from_name: str
    subject: str
    body: str                 # текст письма без цитат предыдущей переписки
    in_reply_to: str = ""
    references: str = ""
    attachments: list[str] = field(default_factory=list)
    automatic: bool = False
    automatic_reason: str = ""
    sent_at: datetime | None = None   # дата отправки из заголовка Date (None, если письмо без даты или дата нечитаема)


def _html_to_text(raw_html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw_html)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>", chr(10), text)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"[ \t]+", " ", re.sub(r"(" + chr(10) + r"\s*){3,}", chr(10) * 2, text)).strip()


def _body_text(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        content = part.get_content()
    except (LookupError, UnicodeDecodeError):  # неизвестная кодировка письма: читаем как есть, с заменой нечитаемых символов
        content = part.get_payload(decode=True).decode("utf-8", errors="replace")
    return _html_to_text(content) if part.get_content_type() == "text/html" else content


def _automatic_reason(msg: EmailMessage, from_addr: str) -> str:
    auto_submitted = (msg.get("Auto-Submitted") or "").strip().lower()
    if auto_submitted and auto_submitted != "no":
        return f"Auto-Submitted: {auto_submitted}"
    precedence = (msg.get("Precedence") or "").strip().lower()
    if precedence in ("bulk", "list", "junk", "auto_reply"):
        return f"Precedence: {precedence}"
    for header in ("List-Id", "List-Unsubscribe", "X-Auto-Response-Suppress"):
        if msg.get(header):
            return header
    if any(part in from_addr for part in _AUTOMATIC_SENDER_PARTS):
        return "служебный адрес отправителя"
    return ""


def parse_email(raw: bytes, uid: str = "") -> IncomingEmail:
    msg = message_from_bytes(raw, policy=policy.default)
    from_name, from_addr = parseaddr(str(msg.get("From") or ""))
    from_addr = from_addr.strip().lower()

    message_id = str(msg.get("Message-ID") or "").strip()
    if not message_id:
        # Письмо без Message-ID: стабильный идентификатор по содержимому. Хэш здесь только отпечаток для дедупликации,
        # не защита (usedforsecurity=False; иначе анализаторы безопасности справедливо ругаются на SHA-1)
        message_id = f"<no-id-{hashlib.sha1(raw, usedforsecurity=False).hexdigest()}@local>"

    try:
        sent_at = parsedate_to_datetime(str(msg.get("Date") or "")) if msg.get("Date") else None
        if sent_at is not None and sent_at.tzinfo is None:
            sent_at = sent_at.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        sent_at = None

    body = EmailReplyParser.parse_reply(_body_text(msg)).strip()
    attachments = [part.get_filename() or "без имени" for part in msg.iter_attachments()]

    return IncomingEmail(
        uid=uid,
        message_id=message_id,
        from_addr=from_addr,
        from_name=from_name.strip(),
        subject=str(msg.get("Subject") or "").strip(),
        body=body,
        in_reply_to=str(msg.get("In-Reply-To") or "").strip(),
        references=str(msg.get("References") or "").strip(),
        attachments=attachments,
        automatic_reason=_automatic_reason(msg, from_addr),
        automatic=bool(_automatic_reason(msg, from_addr)),
        sent_at=sent_at,
    )


def reply_subject(subject: str) -> str:
    subject = subject.strip() or "(без темы)"
    return subject if subject.lower().startswith(("re:", "ре:")) else f"Re: {subject}"


def build_reply_message(*, from_addr: str, to_addr: str, subject: str, body: str,
                        in_reply_to: str, references: str, message_id: str | None = None) -> EmailMessage:
    """Письмо-ответ. In-Reply-To и References кладут его в ту же цепочку у клиента и в Gmail."""
    message = EmailMessage()
    message["From"] = from_addr
    message["To"] = to_addr
    message["Subject"] = reply_subject(subject)
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = message_id or make_msgid(domain=from_addr.split("@")[-1] or "localhost")
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        message["References"] = f"{references} {in_reply_to}".strip() if in_reply_to not in references else references
    message.set_content(body)
    return message
