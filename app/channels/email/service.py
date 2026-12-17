import asyncio
import logging
from datetime import timedelta
from typing import Optional

from app.channels.email.backend import MailBackend, MailboxChanged
from app.channels.email.parsing import IncomingEmail, build_reply_message, parse_email, reply_subject
from app.config import settings
from app.core import escalation_digest
from app.core.budget import daily_limit, first_notification_today, has_budget, used_today
from app.core.llm_engine import generate_agent_response
from app.core.notifications import notify_owner, owner_reason
from app.core.summarizer import schedule_summary
from app.core.timeutils import as_utc, business_today_iso, hours_ago, now_utc
from app.db.models import EmailDraft
from app.db.repository import (
    add_message,
    claim_email_draft,
    commit_turn,
    count_email_drafts_since,
    count_spam_drafts_since,
    create_email_draft,
    email_draft_exists,
    get_drafts_without_preview,
    get_email_draft,
    get_pending_drafts,
    get_state,
    get_user,
    set_state,
    set_verification_requested,
    update_email_draft,
    update_user_memory,
)

log = logging.getLogger(__name__)

BASELINE_UID_KEY = "email_baseline_uid"          # номер последнего письма в ящике на момент первого подключения
BASELINE_VALIDITY_KEY = "email_uidvalidity"      # UIDVALIDITY ящика, к которому относится рубеж
SPAM_BASELINE_UID_KEY = "email_spam_baseline_uid"          # то же для папки «Спам» (у неё своя нумерация писем)
SPAM_BASELINE_VALIDITY_KEY = "email_spam_uidvalidity"
MAX_ATTEMPTS = 3          # сколько раз пробуем обработать одно письмо, прежде чем оставить его человеку
PREVIEW_CLIENT_CHARS = 600
PREVIEW_DRAFT_CHARS = 2200

_failures: dict[str, int] = {}              # uid письма -> число неудачных попыток (в памяти процесса)
_limit_notified: set[tuple[str, str]] = set()  # (отправитель, день): владельцу о превышении лимита пишем один раз в день


def _client_text(mail: IncomingEmail) -> str:
    """Что видит модель: тема, текст письма без цитат, список вложений (содержимое файлов недоступно)."""
    parts = [f"Тема письма: {mail.subject or '(без темы)'}",
             mail.body[: settings.EMAIL_MAX_BODY_CHARS] or "(текст письма пуст)"]
    if mail.attachments:
        parts.append(f"[К письму приложены файлы: {', '.join(mail.attachments)}. Содержимое файлов недоступно]")
    return "\n\n".join(parts)


def format_preview(draft: EmailDraft) -> str:
    """Текст карточки для владельца: кто написал, что написал и что предлагает бот."""
    client_part = draft.incoming_text.split("\n\n", 1)[-1] if draft.incoming_text else ""
    return (
        f"Тема: {draft.subject}\n\n"
        f"Письмо клиента:\n{client_part[:PREVIEW_CLIENT_CHARS]}\n\n"
        f"Черновик ответа:\n{draft.draft_text[:PREVIEW_DRAFT_CHARS]}"
    )


async def _pending_context(client_email: str) -> list[dict]:
    """Письма этого клиента, на которые ответ ещё не отправлен: (письмо клиента, черновик ответа). В историю они попадут после отправки."""
    context = []
    for earlier in await get_pending_drafts(client_email):
        context.append({"role": "user", "content": earlier.incoming_text, "private": earlier.private_turn})
        context.append({"role": "assistant", "content": f"[ЧЕРНОВИК, клиенту ещё не отправлен] {earlier.draft_text}",
                        "private": earlier.private_turn})
    return context


async def preview_text(draft: EmailDraft) -> str:
    """Карточка черновика; если по этому клиенту есть ещё неотправленные черновики, владелец видит предупреждение."""
    others = await get_pending_drafts(draft.client_email, exclude_id=draft.id)
    note = ""
    if draft.from_spam:
        note += ("⚠️ Письмо найдено в папке «Спам»: Gmail счёл его подозрительным. Проверьте отправителя, "
                 "прежде чем отправлять ответ.\n\n")
    # Письмо пролежало долго (бот был выключен или не мог его обработать): клиент давно ждёт, а ответ мог устареть
    if draft.received_at and now_utc() - as_utc(draft.received_at) > timedelta(hours=settings.STALE_MESSAGE_HOURS):
        days = (now_utc() - as_utc(draft.received_at)).days
        note += f"⚠️ Письмо получено {days} дн. назад: проверьте, не устарел ли ответ.\n\n"
    if others:
        ids = ", ".join(f"№{d.id}" for d in others)
        note += (f"⚠️ Есть неотправленные черновики на предыдущие письма этого клиента ({ids}). "
                 f"Если отправите несколько, клиент получит несколько писем: лишние удалите.\n\n")
    return note + format_preview(draft)


async def send_preview(draft: EmailDraft) -> bool:
    """Отправляет владельцу карточку черновика. Флаг «доставлено» ставится только после успешной доставки."""
    delivered = await notify_owner(
        await preview_text(draft), kind="email_draft", user_external_id=draft.client_email, extra={"draft_id": draft.id})
    if delivered:
        await update_email_draft(draft.id, preview_sent=True)
    return delivered


async def process_email(backend: MailBackend, uid: str, raw: bytes, mailbox: str = "inbox") -> Optional[int]:
    """Одно входящее письмо -> черновик в Gmail + карточка владельцу. Возвращает id черновика или None, если отвечать не нужно.
    mailbox: "inbox" или "spam" (письма из спама обрабатываются так же, но с суточным пределом и пометкой в карточке)."""
    mail = parse_email(raw, uid)
    from_spam = mailbox == "spam"

    if not mail.from_addr or mail.from_addr == (settings.GMAIL_ADDRESS or "").lower():
        await backend.mark_seen(uid, mailbox)  # письмо от самого себя
        return None
    if mail.automatic:
        log.info("Письмо от %s пропущено как автоматическое (%s)", mail.from_addr, mail.automatic_reason)
        await backend.mark_seen(uid, mailbox)
        return None
    if await email_draft_exists(mail.message_id):
        await backend.mark_seen(uid, mailbox)  # повторная доставка: черновик уже есть
        return None

    # Спам: общий суточный предел черновиков, чтобы настоящая рассылка не завалила владельца карточками и не жгла запросы к модели
    if from_spam and await count_spam_drafts_since(hours_ago(24)) >= settings.EMAIL_MAX_SPAM_DRAFTS_PER_DAY:
        await backend.mark_seen(uid, mailbox)
        key = ("spam", business_today_iso())
        if key not in _limit_notified:
            _limit_notified.add(key)
            await notify_owner(
                f"Из папки «Спам» за сутки уже создано {settings.EMAIL_MAX_SPAM_DRAFTS_PER_DAY} черновиков, новые письма оттуда "
                f"сегодня не обрабатываются. Проверьте «Спам» вручную.", kind="rate_limit")
        return None

    sent_today = await count_email_drafts_since(mail.from_addr, hours_ago(24))
    if sent_today >= settings.EMAIL_MAX_DRAFTS_PER_SENDER_PER_DAY:
        await backend.mark_seen(uid, mailbox)
        key = (mail.from_addr, business_today_iso())
        if key not in _limit_notified:
            _limit_notified.add(key)
            await notify_owner(f"Отправитель {mail.from_addr} превысил лимит писем за сутки, черновики больше не создаются",
                               kind="rate_limit", user_external_id=mail.from_addr)
        return None

    # Общий суточный потолок ответов исчерпан: письмо остаётся непрочитанным и будет обработано, когда потолок вырастет
    if not await has_budget():
        if await first_notification_today():
            await notify_owner(
                f"Общий суточный потолок ответов исчерпан ({await used_today()} из {await daily_limit()}): черновики на новые "
                f"письма не создаются. Нажмите «+» в /status, если нужно продолжить сегодня.", kind="budget")
        return None

    # 1. Ответ модели (в БД ничего не пишется, кроме клиента: историю фиксируем только когда владелец отправит письмо)
    client_text = _client_text(mail)
    turn = await generate_agent_response(
        external_id=mail.from_addr, channel="email", user_text=client_text,
        pending_context=await _pending_context(mail.from_addr))
    result = turn.response

    # 2. Память о клиенте сохраняем сразу (факты верны, даже если владелец потом удалит черновик)
    user = await get_user(mail.from_addr)
    memory = turn.memory
    await update_user_memory(
        mail.from_addr,
        name=memory.get("name") or (mail.from_name[:100] if user and not user.name and mail.from_name else None),
        phone=memory.get("phone"), language=memory.get("language"),
        new_dossier_facts=memory.get("new_dossier_facts"), verified_phone=memory.get("verified_phone"),
    )

    # 3. Черновик в Gmail, затем запись в БД (если запись не удалась из-за дубля, лишний черновик в Gmail удаляем)
    draft_message = build_reply_message(
        from_addr=settings.GMAIL_ADDRESS, to_addr=mail.from_addr, subject=mail.subject, body=result.reply_to_user,
        in_reply_to=mail.message_id, references=mail.references)
    await backend.save_draft(draft_message)
    draft = await create_email_draft(
        gmail_draft_id=draft_message["Message-ID"], client_email=mail.from_addr, subject=reply_subject(mail.subject),
        draft_text=result.reply_to_user, incoming_message_id=mail.message_id, incoming_text=client_text,
        in_reply_to=mail.message_id, references=mail.references, private_turn=bool(memory.get("private_turn")),
        received_at=mail.sent_at, from_spam=from_spam)
    if draft is None:
        await backend.delete_draft(draft_message["Message-ID"])
        await backend.mark_seen(uid, mailbox)
        return None
    await backend.mark_seen(uid, mailbox)

    # 4. Владельцу: карточка с кнопками и, при необходимости, флаги модели
    await send_preview(draft)
    if turn.blocked_leaks:
        await notify_owner(
            f"В черновике фильтр утечек вырезал закрытые данные ({', '.join(turn.blocked_leaks)}): модель пыталась назвать их "
            f"неподтверждённому отправителю. Возможна попытка обмана.", kind="leak_blocked", user_external_id=mail.from_addr)
    if result.needs_human_escalation:
        card = await escalation_digest.add_moment(mail.from_addr, owner_reason(result.internal_reasoning), mail.subject or mail.body,
                                                  getattr(turn, "unanswered_question", None))
        await notify_owner(card, kind="escalation", user_external_id=mail.from_addr)
    elif result.is_ready_for_manager:
        await notify_owner("Готов к звонку специалиста (письмо). Проверьте досье клиента.",
                           kind="hot_lead", user_external_id=mail.from_addr)
    if getattr(turn, "unanswered_question", None) and not result.needs_human_escalation:
        await notify_owner(f"В письме вопрос, на который нет ответа в данных агентства:\n❓ {turn.unanswered_question}\n\n"
                           "В черновике бот написал, что уточнит его у специалиста. Допишите ответ в черновик перед отправкой.",
                           kind="unanswered", user_external_id=mail.from_addr)
    if turn.verification_phone:
        delivered = await notify_owner(
            f"Письмо с адреса {mail.from_addr} совпало с клиентом CRM ({turn.verification_name}, {turn.verification_phone}). "
            f"До подтверждения бот ничего о деле не сообщает. Подтвердите, что это он, чтобы бот мог отвечать по его делу.",
            kind="verification", user_external_id=mail.from_addr, extra={"phone": turn.verification_phone})
        if delivered:
            await set_verification_requested(mail.from_addr, turn.verification_phone)
    return draft.id


_BASELINE_KEYS = {
    "inbox": (BASELINE_UID_KEY, BASELINE_VALIDITY_KEY),
    "spam": (SPAM_BASELINE_UID_KEY, SPAM_BASELINE_VALIDITY_KEY),
}
_FOLDER_TITLES = {"inbox": "«Входящие»", "spam": "«Спам»"}


async def _store_position(backend: MailBackend, mailbox: str):
    position = await backend.position(mailbox)
    uid_key, validity_key = _BASELINE_KEYS[mailbox]
    await set_state(uid_key, str(position.last_uid))
    await set_state(validity_key, str(position.uidvalidity))
    return position


async def ensure_baseline(backend: MailBackend, mailbox: str = "inbox") -> tuple[int, int]:
    """Рубеж «бот начал работать с этого момента»: номер последнего письма в папке при первом подключении.

    У каждой папки свой рубеж (письма нумеруются в каждой папке отдельно). Рубеж хранится в БД, поэтому переживает перезапуск
    и сбои: письма, пришедшие позже рубежа (в том числе пока бот был выключен), остаются непрочитанными и обработаются
    при следующем запуске. Письма до рубежа не трогаем никогда. Возвращает (рубеж, UIDVALIDITY)."""
    uid_key, validity_key = _BASELINE_KEYS[mailbox]
    stored_uid = await get_state(uid_key)
    if stored_uid is None:
        position = await _store_position(backend, mailbox)
        log.info("Папка %s: рубеж установлен на письме №%s", mailbox, position.last_uid)
        await notify_owner(
            f"📬 Бот начал проверять папку {_FOLDER_TITLES[mailbox]}. Он отвечает только на письма, пришедшие с этого момента "
            f"(после письма №{position.last_uid}). Старые письма в папке не обрабатываются."
            + (" Письма, уже лежащие в «Спаме», он не увидит: отправьте тестовое письмо заново." if mailbox == "spam" else ""),
            kind="info")
        return position.last_uid, position.uidvalidity
    return int(stored_uid), int(await get_state(validity_key) or 0)


async def _poll_folder(backend: MailBackend, mailbox: str) -> int:
    created = 0
    baseline, validity = await ensure_baseline(backend, mailbox)
    # Письма, которые не удаётся обработать, остаются непрочитанными и идут первыми в выборке: добавляем их число к лимиту,
    # иначе 20 «застрявших» писем заблокировали бы все новые
    stuck = sum(1 for key, count in _failures.items() if count >= MAX_ATTEMPTS and key.startswith(f"{mailbox}:"))
    try:
        batch = await backend.fetch_unseen(limit=20 + stuck, after_uid=baseline, expect_validity=validity, mailbox=mailbox)
    except MailboxChanged:
        position = await _store_position(backend, mailbox)
        log.warning("Gmail перенумеровал письма в папке %s, новый рубеж: №%s", mailbox, position.last_uid)
        await notify_owner(
            f"⚠️ Gmail перенумеровал письма в папке {_FOLDER_TITLES[mailbox]} (изменился UIDVALIDITY). Рубеж сброшен: бот "
            f"продолжит с новых писем, а письма, пришедшие за время сбоя, нужно проверить вручную.", kind="error")
        return 0

    for uid, raw in batch:
        key = f"{mailbox}:{uid}"
        if _failures.get(key, 0) >= MAX_ATTEMPTS:
            continue  # письмо не удаётся обработать: оно остаётся непрочитанным в Gmail для человека
        try:
            if await process_email(backend, uid, raw, mailbox):
                created += 1
            _failures.pop(key, None)
        except Exception:
            _failures[key] = _failures.get(key, 0) + 1
            log.exception("Не удалось обработать письмо %s (попытка %d из %d)", key, _failures[key], MAX_ATTEMPTS)
            if _failures[key] == MAX_ATTEMPTS:
                await notify_owner(f"Не удалось подготовить ответ на письмо (папка {_FOLDER_TITLES[mailbox]}, uid {uid}). "
                                   f"Оно осталось непрочитанным в Gmail.", kind="error")
    return created


async def poll_once(backend: MailBackend) -> int:
    created = await _poll_folder(backend, "inbox")
    if settings.EMAIL_CHECK_SPAM:
        try:
            created += await _poll_folder(backend, "spam")
        except asyncio.CancelledError:
            raise
        except Exception:
            # Сбой со «Спамом» (например, папка не найдена) не должен останавливать обработку «Входящих»
            log.exception("Не удалось проверить папку «Спам»")
    return created


async def retry_previews() -> int:
    """Карточки, которые не дошли до владельца (админ-бот был недоступен), отправляем повторно."""
    sent = 0
    for draft in await get_drafts_without_preview():
        if await send_preview(draft):
            sent += 1
    return sent


async def email_loop(backend: MailBackend) -> None:
    while True:
        try:
            await poll_once(backend)
            await retry_previews()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Сбой опроса почты")  # нет сети или Gmail недоступен: пробуем снова на следующем круге
        await asyncio.sleep(settings.EMAIL_POLL_INTERVAL_SEC)


# ---- ДЕЙСТВИЯ ВЛАДЕЛЬЦА НАД ЧЕРНОВИКОМ ----

def _message_from_draft(draft: EmailDraft, new_id: bool = False):
    # Для отправки берём свежий Message-ID: Gmail склеивает письма с одинаковым ID, а черновик с прежним ID мы как раз удаляем
    return build_reply_message(
        from_addr=settings.GMAIL_ADDRESS, to_addr=draft.client_email, subject=draft.subject, body=draft.draft_text,
        in_reply_to=draft.in_reply_to, references=draft.references,
        message_id=None if new_id else draft.gmail_draft_id)


async def _remove_gmail_draft(backend: MailBackend, draft: EmailDraft) -> None:
    try:
        await backend.delete_draft(draft.gmail_draft_id)
    except Exception:
        log.exception("Не удалось удалить черновик %s из Gmail (его можно удалить вручную)", draft.id)


async def send_draft(backend: MailBackend, draft_id: int) -> str:
    # Атомарный захват: два быстрых нажатия «Отправить» не отправят письмо дважды
    if not await claim_email_draft(draft_id, "pending", "sending"):
        draft = await get_email_draft(draft_id)
        return "Черновик не найден." if draft is None else f"Черновик уже обработан ({draft.status})."
    draft = await get_email_draft(draft_id)
    try:
        await backend.send(_message_from_draft(draft, new_id=True))
    except Exception:
        log.exception("Не удалось отправить письмо (черновик %s)", draft_id)
        await claim_email_draft(draft_id, "sending", "pending")  # черновик остаётся: можно нажать «Отправить» ещё раз
        return "❌ Не удалось отправить письмо. Черновик сохранён, попробуйте ещё раз."

    await update_email_draft(draft_id, status="sent", is_sent=True)
    await _remove_gmail_draft(backend, draft)
    # В историю диалога письмо попадает только теперь, в том виде, в каком реально ушло клиенту
    await commit_turn(draft.client_email, draft.incoming_text, draft.draft_text, [],
                      {"private_turn": draft.private_turn})
    schedule_summary(draft.client_email)
    return f"🚀 Письмо отправлено на {draft.client_email}."


async def delete_draft(backend: MailBackend, draft_id: int) -> str:
    if not await claim_email_draft(draft_id, "pending", "deleted"):
        draft = await get_email_draft(draft_id)
        return "Черновик не найден." if draft is None else f"Черновик уже обработан ({draft.status})."
    draft = await get_email_draft(draft_id)
    await _remove_gmail_draft(backend, draft)
    # Письмо клиента запоминаем, чтобы контекст не потерялся, хотя ответ не отправлялся
    await add_message(draft.client_email, "user", draft.incoming_text)
    schedule_summary(draft.client_email)
    return "❌ Черновик удалён, письмо клиенту не отправлено."


async def edit_draft(backend: MailBackend, draft_id: int, new_text: str) -> str:
    draft = await get_email_draft(draft_id)
    if draft is None or draft.status != "pending":
        return "Черновик уже обработан, изменить его нельзя."
    await update_email_draft(draft_id, draft_text=new_text, edit_prompt_message_id=None)
    draft = await get_email_draft(draft_id)
    try:  # заменяем черновик в Gmail: старый удаляем, новый сохраняем с тем же Message-ID
        await backend.delete_draft(draft.gmail_draft_id)
        await backend.save_draft(_message_from_draft(draft))
    except Exception:
        log.exception("Не удалось обновить черновик %s в Gmail", draft_id)
        return "✏️ Текст обновлён, но в Gmail черновик заменить не удалось. Отправка использует новый текст."
    return "✏️ Текст черновика обновлён."
