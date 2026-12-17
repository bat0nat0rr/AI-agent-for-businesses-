import asyncio
from email.message import EmailMessage
from types import SimpleNamespace as NS
from unittest import mock

from datetime import timedelta

from sqlalchemy import delete
from email.utils import format_datetime

from app.channels.email import service
from app.channels.email.backend import MailboxChanged, MailboxPosition
from app.channels.email.parsing import build_reply_message, parse_email, reply_subject
from app.channels.telegram import admin_bot as ab
from app.config import settings
from app.core import llm_engine
from app.core.client_profile import client_title, find_crm_row, number_to_verify
from app.core.timeutils import now_utc
from app.db import repository as r
from app.db.base import async_session
from app.db.models import AppState
from tests.support import DBTestCase, agent
from tests.test_admin_bot import ADMIN, FakeCallback
from tests.test_engine import FakeOpenAI, message

OWN = "agency@example.com"


def raw_email(frm="Anna <anna@example.com>", subject="Вопрос по карте", body="Сколько стоит карта побыту?",
              message_id="<m1@client>", extra_headers=None, attachment=None) -> bytes:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = frm, OWN, subject, message_id
    for key, value in (extra_headers or {}).items():
        msg[key] = value
    msg.set_content(body)
    if attachment:
        msg.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename=attachment)
    return msg.as_bytes()


class FakeMail:
    """Подставной ящик: хранит входящие, черновики и отправленные письма в памяти."""

    def __init__(self):
        self.inbox: dict[str, bytes] = {}
        self.seen: set[str] = set()
        self.drafts: dict[str, EmailMessage] = {}
        self.sent: list[EmailMessage] = []
        self.fail_send = False
        self.validity = 1   # UIDVALIDITY «Входящих»
        self.spam: dict[str, bytes] = {}            # папка «Спам» (своя нумерация писем)
        self.spam_seen: set[str] = set()
        self.spam_validity = 1
        self.spam_broken = False                    # имитация сбоя при чтении «Спама»

    def _box(self, mailbox):
        return (self.spam, self.spam_seen, self.spam_validity) if mailbox == "spam" else (self.inbox, self.seen, self.validity)

    async def position(self, mailbox="inbox"):
        box, _, validity = self._box(mailbox)
        return MailboxPosition(validity, max((int(uid) for uid in box), default=0))

    async def fetch_unseen(self, limit, after_uid=0, expect_validity=0, mailbox="inbox"):
        # Как настоящий IMAP-слой: только непрочитанные письма НОВЕЕ рубежа, от старых к новым
        if mailbox == "spam" and self.spam_broken:
            raise RuntimeError("папка «Спам» недоступна")
        box, seen, validity = self._box(mailbox)
        if expect_validity and validity != expect_validity:
            raise MailboxChanged("UIDVALIDITY изменился")
        uids = sorted((u for u in box if u not in seen and int(u) > after_uid), key=int)[:limit]
        return [(uid, box[uid]) for uid in uids]

    async def mark_seen(self, uid, mailbox="inbox"):
        self._box(mailbox)[1].add(uid)

    async def save_draft(self, msg):
        self.drafts[msg["Message-ID"]] = msg

    async def delete_draft(self, message_id):
        self.drafts.pop(message_id, None)

    async def send(self, msg):
        if self.fail_send:
            raise RuntimeError("SMTP недоступен")
        self.sent.append(msg)


class EmailTestBase(DBTestCase):
    preset_baseline = True  # большинству тестов рубеж не нужен: письма считаются пришедшими после подключения

    async def asyncSetUp(self):
        await super().asyncSetUp()
        service._failures.clear()
        service._limit_notified.clear()
        self.mail = FakeMail()
        if self.preset_baseline:
            await r.set_state(service.BASELINE_UID_KEY, "0")
            await r.set_state(service.BASELINE_VALIDITY_KEY, "1")
            await r.set_state(service.SPAM_BASELINE_UID_KEY, "0")
            await r.set_state(service.SPAM_BASELINE_VALIDITY_KEY, "1")
        self.notes: list[tuple[str, str | None, dict | None]] = []
        self.texts: list[tuple[str, str]] = []   # (kind, текст карточки)
        self.deliver = True

        async def fake_notify(text, *, kind="info", user_external_id=None, extra=None):
            self.notes.append((kind, user_external_id, extra))
            self.texts.append((kind, text))
            return self.deliver

        for patcher in (mock.patch.object(service, "notify_owner", fake_notify),
                        mock.patch.object(settings, "GMAIL_ADDRESS", OWN)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def poll(self, reply="Здравствуйте! Карта стоит 500 PLN.", **flags):
        fake = FakeOpenAI([message(parsed=agent(reply, **flags))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            created = await service.poll_once(self.mail)
        return fake, created


class ParsingTests(DBTestCase):
    def test_quoted_history_is_removed(self):
        raw = raw_email(body="Спасибо, а сроки?" + chr(10) * 2 + "On Mon, Bob wrote:" + chr(10) + "> старый текст цитаты")
        mail = parse_email(raw, "7")
        self.assertEqual(mail.body, "Спасибо, а сроки?")
        self.assertEqual((mail.from_addr, mail.from_name, mail.subject, mail.uid),
                         ("anna@example.com", "Anna", "Вопрос по карте", "7"))

    def test_attachments_are_listed(self):
        self.assertEqual(parse_email(raw_email(attachment="scan.pdf")).attachments, ["scan.pdf"])

    def test_automatic_mail_is_recognised(self):
        for headers in ({"Auto-Submitted": "auto-replied"}, {"Precedence": "bulk"}, {"List-Unsubscribe": "<mailto:x@y>"}):
            self.assertTrue(parse_email(raw_email(extra_headers=headers)).automatic, headers)
        self.assertTrue(parse_email(raw_email(frm="no-reply@shop.com")).automatic)
        self.assertFalse(parse_email(raw_email(extra_headers={"Auto-Submitted": "no"})).automatic)

    def test_missing_message_id_gets_stable_fallback(self):
        msg = EmailMessage()
        msg["From"], msg["Subject"] = "a@b.com", "x"
        msg.set_content("текст")
        raw = msg.as_bytes()
        self.assertEqual(parse_email(raw).message_id, parse_email(raw).message_id)

    def test_reply_threads_into_the_same_conversation(self):
        reply = build_reply_message(from_addr=OWN, to_addr="anna@example.com", subject="Вопрос", body="Текст",
                                    in_reply_to="<m1@client>", references="<m0@client>")
        self.assertEqual(reply["Subject"], "Re: Вопрос")
        self.assertEqual(reply["In-Reply-To"], "<m1@client>")
        self.assertEqual(reply["References"], "<m0@client> <m1@client>")
        self.assertEqual(reply_subject("Re: Вопрос"), "Re: Вопрос")  # «Re:» не удваивается


class PipelineTests(EmailTestBase):
    async def test_incoming_mail_becomes_gmail_draft_and_owner_card(self):
        self.mail.inbox["1"] = raw_email()
        fake, created = await self.poll()
        self.assertEqual(created, 1)
        self.assertIn("1", self.mail.seen)

        (draft_message,) = self.mail.drafts.values()
        self.assertEqual((draft_message["To"], draft_message["Subject"], draft_message["In-Reply-To"]),
                         ("anna@example.com", "Re: Вопрос по карте", "<m1@client>"))
        self.assertTrue(draft_message.get_content().startswith("Здравствуйте"))

        kind, uid, extra = [n for n in self.notes if n[0] == "email_draft"][0]
        draft = await r.get_email_draft(extra["draft_id"])
        self.assertEqual((uid, draft.status, draft.preview_sent), ("anna@example.com", "pending", True))
        # режим письма включён в промпт, а клиент заведён как почтовый
        self.assertIn("ЭЛЕКТРОННОЕ ПИСЬМО", fake.calls[0][0]["content"])
        user = await r.get_user("anna@example.com")
        self.assertEqual((user.channel, user.name), ("email", "Anna"))          # имя из заголовка «От»
        self.assertEqual(await r.get_history_for_prompt("anna@example.com"), [])  # история только после отправки

    async def test_same_mail_twice_gives_one_draft(self):
        self.mail.inbox["1"] = raw_email()
        await self.poll()
        self.mail.seen.clear()                     # то же письмо снова считается непрочитанным
        _, created = await self.poll()
        self.assertEqual((created, len(self.mail.drafts)), (0, 1))

    async def test_automatic_and_own_mail_get_no_draft(self):
        self.mail.inbox["1"] = raw_email(extra_headers={"Auto-Submitted": "auto-generated"}, message_id="<a@x>")
        self.mail.inbox["2"] = raw_email(frm=f"Me <{OWN}>", message_id="<b@x>")
        _, created = await self.poll()
        self.assertEqual((created, len(self.mail.drafts), self.mail.seen), (0, 0, {"1", "2"}))

    async def test_sender_limit_blocks_drafts_and_notifies_once(self):
        with mock.patch.object(settings, "EMAIL_MAX_DRAFTS_PER_SENDER_PER_DAY", 1):
            for n in (1, 2, 3):
                self.mail.inbox[str(n)] = raw_email(message_id=f"<m{n}@client>")
            fake = FakeOpenAI([message(parsed=agent("Ответ")), message(parsed=agent("Ответ"))])
            with mock.patch.object(llm_engine, "openai_client", fake):
                created = await service.poll_once(self.mail)
        self.assertEqual((created, len(self.mail.drafts)), (1, 1))
        self.assertEqual([n[0] for n in self.notes].count("rate_limit"), 1)

    async def test_failures_are_retried_three_times_then_left_to_a_human(self):
        self.mail.inbox["1"] = raw_email()
        with mock.patch.object(llm_engine, "openai_client", FakeOpenAI([])):  # модель «падает»: заготовленных ответов нет
            with self.assertLogs("app.channels.email.service", level="ERROR"):
                for _ in range(5):
                    await service.poll_once(self.mail)
        self.assertEqual(service._failures["inbox:1"], 3)
        self.assertNotIn("1", self.mail.seen)      # письмо осталось непрочитанным в Gmail
        self.assertEqual([n[0] for n in self.notes].count("error"), 1)

    async def test_preview_is_resent_if_owner_card_was_not_delivered(self):
        self.deliver = False
        self.mail.inbox["1"] = raw_email()
        await self.poll()
        self.assertEqual(len(await r.get_drafts_without_preview()), 1)
        self.deliver = True
        self.assertEqual(await service.retry_previews(), 1)
        self.assertEqual(await r.get_drafts_without_preview(), [])

    async def test_attachment_and_flags_reach_owner(self):
        self.mail.inbox["1"] = raw_email(attachment="passport.pdf")
        fake, _ = await self.poll(needs_human_escalation=True)
        self.assertIn("passport.pdf", fake.calls[0][-1]["content"])
        self.assertIn("escalation", [n[0] for n in self.notes])


class BaselineTests(EmailTestBase):
    """Рубеж подключения: старые письма ящика не обрабатываются, а пришедшие позже (в том числе во время сбоя) не теряются."""
    preset_baseline = False

    def add_old_emails(self, count=3):
        for uid in range(1, count + 1):
            self.mail.inbox[str(uid)] = raw_email(message_id=f"<old{uid}@client>", body=f"Старое письмо {uid}")

    async def test_old_mail_is_ignored_and_left_unread(self):
        self.add_old_emails()
        _, created = await self.poll()
        self.assertEqual((created, len(self.mail.drafts), self.mail.seen), (0, 0, set()))   # и не помечены прочитанными
        self.assertEqual(await r.get_state(service.BASELINE_UID_KEY), "3")
        self.assertIn("info", [n[0] for n in self.notes])                                    # владелец уведомлён о рубеже

        for _ in range(3):                                                                    # сколько ни опрашивай, старые не трогаем
            _, created = await self.poll()
            self.assertEqual(created, 0)

    async def test_mail_after_baseline_is_answered(self):
        self.add_old_emails()
        await self.poll()
        self.mail.inbox["4"] = raw_email(message_id="<new@client>", body="Новое письмо")
        _, created = await self.poll()
        self.assertEqual((created, "4" in self.mail.seen, "1" in self.mail.seen), (1, True, False))

    async def test_mail_that_arrived_while_bot_was_down_is_processed_after_restart(self):
        self.add_old_emails()
        await self.poll()                                                 # первый запуск: рубеж на письме №3
        self.mail.inbox["4"] = raw_email(message_id="<d1@client>", body="Письмо №4")
        await self.poll()

        service._failures.clear()                                         # «перезапуск»: память процесса пуста, БД та же
        service._limit_notified.clear()
        self.mail.inbox["5"] = raw_email(message_id="<d2@client>", body="Пришло, пока бот был выключен")
        self.mail.inbox["6"] = raw_email(frm="Bob <bob@example.com>", message_id="<d3@client>", body="И это тоже")
        fake = FakeOpenAI([message(parsed=agent("Ответ 1")), message(parsed=agent("Ответ 2"))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            created = await service.poll_once(self.mail)
        self.assertEqual(created, 2)
        self.assertEqual(await r.get_state(service.BASELINE_UID_KEY), "3")        # рубеж не сдвигается
        self.assertEqual(len(self.mail.drafts), 3)

    async def test_conversation_memory_is_untouched_by_baseline(self):
        # Рубеж касается только выборки писем: история диалога и черновики живут в БД и не теряются после сбоя
        self.add_old_emails()
        await self.poll()
        self.mail.inbox["4"] = raw_email(message_id="<h1@client>", body="Сколько стоит карта?")
        await self.poll("Здравствуйте! Карта стоит 500 PLN.")
        await service.send_draft(self.mail, 1)
        service._failures.clear()                                                  # «перезапуск»
        self.mail.inbox["5"] = raw_email(message_id="<h2@client>", body="Спасибо, а сроки?")
        fake, _ = await self.poll("Сроки: 2 месяца.")
        text = " ".join(m["content"] for m in fake.calls[0])
        self.assertIn("Сколько стоит карта?", text)
        self.assertIn("Карта стоит 500 PLN", text)

    async def test_renumbered_mailbox_resets_baseline_and_tells_owner(self):
        self.add_old_emails()
        await self.poll()
        self.mail.validity = 2                                                     # Gmail перенумеровал письма
        self.mail.inbox["4"] = raw_email(message_id="<x@client>")
        _, created = await self.poll()
        self.assertEqual(created, 0)
        self.assertEqual(await r.get_state(service.BASELINE_UID_KEY), "4")
        self.assertEqual(await r.get_state(service.BASELINE_VALIDITY_KEY), "2")
        self.assertIn("error", [n[0] for n in self.notes])
        self.mail.inbox["5"] = raw_email(message_id="<y@client>")
        _, created = await self.poll()
        self.assertEqual(created, 1)                                              # дальше работает как обычно

    async def test_stuck_mail_does_not_block_new_mail(self):
        await r.set_state(service.BASELINE_UID_KEY, "0")
        await r.set_state(service.BASELINE_VALIDITY_KEY, "1")
        for uid in range(1, 22):                                                   # 21 письмо, которые не удаётся обработать
            self.mail.inbox[str(uid)] = raw_email(message_id=f"<s{uid}@client>")
            service._failures[f"inbox:{uid}"] = service.MAX_ATTEMPTS
        self.mail.inbox["22"] = raw_email(frm="Bob <bob@example.com>", message_id="<fresh@client>")
        _, created = await self.poll()
        self.assertEqual(created, 1)
        self.assertIn("22", self.mail.seen)

    async def test_old_mail_gets_a_warning_in_the_owner_card(self):
        # Письмо пролежало 5 дней (бот был выключен), но пришло ПОСЛЕ рубежа: обрабатывается, владельцу показывается предупреждение
        await r.set_state(service.BASELINE_UID_KEY, "0")
        await r.set_state(service.BASELINE_VALIDITY_KEY, "1")
        old_date = format_datetime(now_utc() - timedelta(days=5))
        self.mail.inbox["1"] = raw_email(extra_headers={"Date": old_date}, message_id="<old@client>")
        await self.poll()
        preview = [text for kind, text in self.texts if kind == "email_draft"][0]
        self.assertIn("5 дн. назад", preview)

        self.mail.inbox["2"] = raw_email(frm="Bob <bob@example.com>", message_id="<fresh@client>",
                                         extra_headers={"Date": format_datetime(now_utc())})
        await self.poll()
        self.assertNotIn("дн. назад", [text for kind, text in self.texts if kind == "email_draft"][1])


class SpamFolderTests(EmailTestBase):
    """Gmail часто кладёт письма новых клиентов в «Спам»: бот проверяет и эту папку (отдельный рубеж и суточный предел)."""

    async def poll_n(self, replies):
        fake = FakeOpenAI([message(parsed=agent(reply)) for reply in replies])
        with mock.patch.object(llm_engine, "openai_client", fake):
            return fake, await service.poll_once(self.mail)

    async def test_mail_in_spam_gets_a_draft_marked_as_spam(self):
        self.mail.spam["1"] = raw_email(message_id="<spam1@client>", body="Здравствуйте, нужна карта побыту")
        fake, created = await self.poll_n(["Здравствуйте! Поможем."])
        self.assertEqual(created, 1)
        self.assertIn("1", self.mail.spam_seen)                         # помечено прочитанным именно в папке «Спам»
        self.assertEqual(self.mail.seen, set())
        self.assertTrue((await r.get_email_draft(1)).from_spam)
        preview = [text for kind, text in self.texts if kind == "email_draft"][0]
        self.assertIn("«Спам»", preview)
        self.assertIn("Проверьте отправителя", preview)

    async def test_normal_inbox_mail_is_not_marked_as_spam(self):
        self.mail.inbox["1"] = raw_email()
        await self.poll()
        self.assertFalse((await r.get_email_draft(1)).from_spam)
        self.assertNotIn("«Спам»", [text for kind, text in self.texts if kind == "email_draft"][0])

    async def test_first_spam_scan_sets_its_own_baseline_at_end_of_spam(self):
        # Рубежа спама ещё нет: письма, уже лежащие там, не обрабатываются (их тысячи могут быть настоящим спамом), новые обрабатываются
        async with async_session() as session:
            await session.execute(delete(AppState).where(AppState.key.in_(
                (service.SPAM_BASELINE_UID_KEY, service.SPAM_BASELINE_VALIDITY_KEY))))
            await session.commit()
        self.mail.spam["1"] = raw_email(message_id="<old-spam@x>")
        self.mail.spam["2"] = raw_email(message_id="<old-spam2@x>")
        _, created = await self.poll_n([])
        self.assertEqual(created, 0)
        self.assertEqual(await r.get_state(service.SPAM_BASELINE_UID_KEY), "2")
        info = [text for kind, text in self.texts if kind == "info"]
        self.assertTrue(any("«Спам»" in text and "отправьте тестовое письмо заново" in text for text in info))
        self.mail.spam["3"] = raw_email(message_id="<new-spam@x>")
        _, created = await self.poll_n(["Ответ"])
        self.assertEqual(created, 1)
        self.assertNotIn("1", self.mail.spam_seen)                 # старые письма не тронуты

    async def test_daily_cap_protects_from_real_spam(self):
        with mock.patch.object(settings, "EMAIL_MAX_SPAM_DRAFTS_PER_DAY", 2):
            for n in range(1, 5):
                self.mail.spam[str(n)] = raw_email(frm=f"Sender{n} <s{n}@example.com>", message_id=f"<s{n}@x>")
            _, created = await self.poll_n(["Ответ 1", "Ответ 2"])
        self.assertEqual(created, 2)
        self.assertEqual(self.mail.spam_seen, {"1", "2", "3", "4"})   # лишние помечены, чтобы не блокировать очередь
        self.assertEqual([k for k, _ in self.texts].count("rate_limit"), 1)   # владельцу о пределе сказано один раз

    async def test_spam_with_automatic_headers_is_skipped(self):
        self.mail.spam["1"] = raw_email(message_id="<promo@x>", extra_headers={"List-Unsubscribe": "<mailto:u@x.com>"})
        _, created = await self.poll_n([])
        self.assertEqual((created, self.mail.drafts), (0, {}))

    async def test_spam_failure_does_not_stop_inbox_processing(self):
        self.mail.spam_broken = True
        self.mail.inbox["1"] = raw_email()
        with self.assertLogs("app.channels.email.service", level="ERROR"):
            _, created = await self.poll_n(["Ответ"])
        self.assertEqual(created, 1)

    async def test_spam_check_can_be_turned_off(self):
        self.mail.spam["1"] = raw_email(message_id="<s@x>")
        with mock.patch.object(settings, "EMAIL_CHECK_SPAM", False):
            _, created = await self.poll_n([])
        self.assertEqual((created, self.mail.spam_seen), (0, set()))

    async def test_same_message_in_inbox_and_spam_gets_one_draft(self):
        self.mail.inbox["1"] = raw_email(message_id="<same@x>")
        self.mail.spam["1"] = raw_email(message_id="<same@x>")
        _, created = await self.poll_n(["Ответ"])
        self.assertEqual(created, 1)


class PendingDraftContextTests(EmailTestBase):
    """Письмо клиента попадает в историю только после отправки: пока черновик ждёт, он передаётся модели отдельным контекстом."""

    async def two_emails(self):
        self.mail.inbox["1"] = raw_email(body="Сколько стоит карта?", message_id="<m1@client>")
        await self.poll("Здравствуйте! Карта стоит 500 PLN.")
        self.mail.inbox["2"] = raw_email(body="А какие нужны документы?", message_id="<m2@client>")
        return await self.poll("Здравствуйте! Нужны паспорт и фото.")

    async def test_second_mail_sees_first_mail_and_its_unsent_draft(self):
        fake, created = await self.two_emails()
        self.assertEqual(created, 1)
        sent_to_model = fake.calls[0]
        text = " ".join(m["content"] for m in sent_to_model)
        self.assertIn("Сколько стоит карта?", text)                               # первое письмо клиента
        self.assertIn("[ЧЕРНОВИК, клиенту ещё не отправлен] Здравствуйте! Карта стоит 500 PLN.", text)
        self.assertIn("Клиент их не видел", text)                                  # пояснение для модели
        self.assertIn("ещё НЕ отправленные", text)
        # порядок: контекст идёт перед директивой приветствия и текущим письмом
        roles_tail = [m["role"] for m in sent_to_model[-5:]]
        self.assertEqual(roles_tail, ["user", "assistant", "system", "system", "user"])

    async def test_owner_is_warned_about_other_unsent_drafts(self):
        await self.two_emails()
        previews = [text for kind, text in self.texts if kind == "email_draft"]
        self.assertNotIn("⚠️", previews[0])                                        # первое письмо: других черновиков нет
        self.assertIn("⚠️", previews[1])
        self.assertIn("№1", previews[1])

    async def test_no_extra_context_once_the_first_draft_is_sent_or_deleted(self):
        await self.two_emails()
        await service.send_draft(self.mail, 1)                                     # первый ушёл клиенту: теперь он в истории
        await service.delete_draft(self.mail, 2)
        self.mail.inbox["3"] = raw_email(body="Спасибо!", message_id="<m3@client>")
        fake, _ = await self.poll("Пожалуйста.")
        text = " ".join(m["content"] for m in fake.calls[0])
        self.assertNotIn("ЧЕРНОВИК", text)
        self.assertIn("Сколько стоит карта?", text)                                # но уже как обычная история
        self.assertIn("Карта стоит 500 PLN", text)

    async def test_pending_drafts_are_only_for_the_same_client(self):
        self.mail.inbox["1"] = raw_email(body="Вопрос Анны", message_id="<a1@x>")
        await self.poll("Ответ Анне.")
        self.mail.inbox["2"] = raw_email(frm="Bob <bob@example.com>", body="Вопрос Боба", message_id="<b1@x>")
        fake, _ = await self.poll("Ответ Бобу.")
        self.assertNotIn("Вопрос Анны", " ".join(m["content"] for m in fake.calls[0]))
        self.assertEqual([d.client_email for d in await r.get_pending_drafts("anna@example.com")], ["anna@example.com"])

    async def test_private_pending_drafts_are_hidden_until_identity_is_verified(self):
        context = [{"role": "user", "content": "Сколько я должен?", "private": True},
                   {"role": "assistant", "content": "[ЧЕРНОВИК, клиенту ещё не отправлен] Остаток 900 PLN.", "private": True},
                   {"role": "user", "content": "Обычный вопрос", "private": False}]
        fake = FakeOpenAI([message(parsed=agent("Ок"))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            await llm_engine.generate_agent_response("kovalenko.test@example.com", "email", "Новое письмо", pending_context=context)
        shown = " ".join(m["content"] for m in fake.calls[0][1:])
        self.assertNotIn("900 PLN", shown)
        self.assertIn("Обычный вопрос", shown)

        await r.set_verified_phone("kovalenko.test@example.com", "555100200")
        fake2 = FakeOpenAI([message(parsed=agent("Ок"))])
        with mock.patch.object(llm_engine, "openai_client", fake2):
            await llm_engine.generate_agent_response("kovalenko.test@example.com", "email", "Новое письмо", pending_context=context)
        self.assertIn("900 PLN", " ".join(m["content"] for m in fake2.calls[0][1:]))


class OwnerActionTests(EmailTestBase):
    async def make_draft(self):
        self.mail.inbox["1"] = raw_email()
        await self.poll()
        return await r.get_email_draft(1)

    async def test_send_delivers_mail_removes_draft_and_records_history(self):
        draft = await self.make_draft()
        status = await service.send_draft(self.mail, draft.id)
        self.assertIn("отправлено", status)
        (sent,) = self.mail.sent
        self.assertEqual((sent["To"], sent["In-Reply-To"]), ("anna@example.com", "<m1@client>"))
        self.assertEqual(self.mail.drafts, {})
        history = await r.get_history_for_prompt("anna@example.com")
        self.assertEqual([m["role"] for m in history], ["user", "assistant"])
        self.assertEqual((await r.get_email_draft(draft.id)).status, "sent")

    async def test_double_press_sends_only_one_mail(self):
        draft = await self.make_draft()
        results = await asyncio.gather(service.send_draft(self.mail, draft.id), service.send_draft(self.mail, draft.id))
        self.assertEqual(len(self.mail.sent), 1)
        self.assertEqual(sum("отправлено" in s for s in results), 1)

    async def test_failed_send_keeps_the_draft_for_another_try(self):
        draft = await self.make_draft()
        self.mail.fail_send = True
        with self.assertLogs("app.channels.email.service", level="ERROR"):
            status = await service.send_draft(self.mail, draft.id)
        self.assertIn("Не удалось", status)
        self.assertEqual((await r.get_email_draft(draft.id)).status, "pending")
        self.mail.fail_send = False
        self.assertIn("отправлено", await service.send_draft(self.mail, draft.id))

    async def test_delete_removes_gmail_draft_and_sends_nothing(self):
        draft = await self.make_draft()
        self.assertIn("удалён", await service.delete_draft(self.mail, draft.id))
        self.assertEqual((self.mail.drafts, self.mail.sent), ({}, []))
        self.assertEqual([m["role"] for m in await r.get_history_for_prompt("anna@example.com")], ["user"])
        self.assertIn("уже обработан", await service.send_draft(self.mail, draft.id))  # после удаления отправить нельзя

    async def test_edit_replaces_text_in_db_and_gmail_and_the_sent_mail_uses_it(self):
        draft = await self.make_draft()
        self.assertIn("обновлён", await service.edit_draft(self.mail, draft.id, "Новый текст письма."))
        (gmail_draft,) = self.mail.drafts.values()
        self.assertIn("Новый текст письма.", gmail_draft.get_content())
        self.assertEqual(gmail_draft["Message-ID"], draft.gmail_draft_id)
        await service.send_draft(self.mail, draft.id)
        self.assertIn("Новый текст письма.", self.mail.sent[0].get_content())


class AdminEmailTests(EmailTestBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.addCleanup(setattr, ab.hooks, "mail_backend", None)
        ab.hooks.mail_backend = self.mail
        self.mail.inbox["1"] = raw_email()
        await self.poll()
        self.draft = await r.get_email_draft(1)

    def test_preview_card_has_send_edit_delete_buttons(self):
        keyboard = ab.build_keyboard("email_draft", "anna@example.com", {"draft_id": 5})
        self.assertEqual([b.callback_data for row in keyboard.inline_keyboard for b in row], ["esend:5", "eedit:5", "edel:5"])
        card = ab.format_card("email_draft", "<b>x</b>", None, "anna@example.com")
        self.assertIn("anna@example.com", card)
        self.assertNotIn("tg://user", card)               # у почтового клиента нет чата Telegram
        self.assertIn("&lt;b&gt;", card)

    async def test_send_button_sends_mail_and_closes_card(self):
        callback = FakeCallback(ADMIN, f"esend:{self.draft.id}")
        await ab.on_callback(callback)
        self.assertEqual(len(self.mail.sent), 1)
        self.assertIn("отправлено", callback.edits[-1][0])
        self.assertIsNone(callback.edits[-1][1])

    async def test_failed_send_keeps_buttons(self):
        self.mail.fail_send = True
        callback = FakeCallback(ADMIN, f"esend:{self.draft.id}")
        with self.assertLogs("app.channels.email.service", level="ERROR"):
            await ab.on_callback(callback)
        self.assertIsNotNone(callback.edits[-1][1])

    async def test_delete_button(self):
        await ab.on_callback(FakeCallback(ADMIN, f"edel:{self.draft.id}"))
        self.assertEqual(self.mail.drafts, {})

    async def test_edit_flow_via_reply_to_prompt(self):
        callback = FakeCallback(ADMIN, f"eedit:{self.draft.id}")
        prompts = []

        async def answer(text, **kwargs):
            prompts.append(text)
            return NS(message_id=777)

        callback.message.answer = answer
        await ab.on_callback(callback)
        self.assertIn("ОТВЕТОМ", prompts[0])
        self.assertEqual((await r.get_email_draft(self.draft.id)).edit_prompt_message_id, 777)

        sent_cards = []

        class Bot:
            async def send_message(self, **kwargs):
                sent_cards.append(kwargs)

        class Reply:
            from_user = NS(id=ADMIN)
            text = "  Исправленный ответ  "
            reply_to_message = NS(message_id=777)
            bot = Bot()

            def __init__(self):
                self.answers = []

            async def answer(self, text, **kwargs):
                self.answers.append(text)

        reply = Reply()
        await ab.on_edit_reply(reply)
        self.assertEqual((await r.get_email_draft(self.draft.id)).draft_text, "Исправленный ответ")
        self.assertIn("обновлён", reply.answers[0])
        self.assertIn("Исправленный ответ", sent_cards[0]["text"])      # обновлённая карточка с кнопками

        # сообщения не от владельца и ответы на постороннее сообщение игнорируются
        stranger = Reply()
        stranger.from_user = NS(id=999)
        stranger.text = "взлом"
        await ab.on_edit_reply(stranger)
        other = Reply()
        other.reply_to_message = NS(message_id=1)
        other.text = "не то"
        await ab.on_edit_reply(other)
        self.assertEqual((await r.get_email_draft(self.draft.id)).draft_text, "Исправленный ответ")

    async def test_no_mail_backend_is_reported(self):
        ab.hooks.mail_backend = None
        status, _ = await ab.apply_action("esend", str(self.draft.id))
        self.assertIn("не подключена", status)


class CrmByEmailTests(EmailTestBase):
    async def test_email_client_matches_crm_but_stays_unverified_until_owner_confirms(self):
        self.mail.inbox["1"] = raw_email(frm="Alexander <kovalenko.test@example.com>", message_id="<k@x>",
                                         body="Как мои дела с картой и оплатой?")
        fake, _ = await self.poll("Ваш этап: отпечатки.")
        crm_part = fake.calls[0][0]["content"].split("=== ДАННЫЕ ИЗ CRM")[-1]
        self.assertIn("НЕ привязан", crm_part)      # до подтверждения из карточки в промпт не попадает ничего
        self.assertNotIn("900 PLN", crm_part)
        self.assertNotIn("Текущий этап", crm_part)
        self.assertIn(("verification", "kovalenko.test@example.com", {"phone": "555100200"}), self.notes)

        user = await r.get_user("kovalenko.test@example.com")
        row = find_crm_row(user)
        self.assertEqual(row["client_name"], "Александр Коваленко")
        self.assertEqual(number_to_verify(user, row), "555100200")
        self.assertEqual(client_title(user, row), "Alexander")      # имя из CRM не раскрывается до подтверждения

        # владелец подтвердил -> следующее письмо видит закрытые данные
        await r.set_verified_phone(user.external_id, "555100200")
        self.mail.inbox["2"] = raw_email(frm="Alexander <kovalenko.test@example.com>", message_id="<k2@x>",
                                         body="Сколько я должен?")
        fake2, _ = await self.poll("Остаток 900 PLN.")
        self.assertIn("900 PLN", fake2.calls[0][0]["content"].split("=== ДАННЫЕ ИЗ CRM")[-1])
