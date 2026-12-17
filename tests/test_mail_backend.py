import unittest
from types import SimpleNamespace as NS
from unittest import mock

from pydantic import SecretStr

from app.channels.email import backend as be
from app.channels.email.parsing import build_reply_message
from app.config import settings

BS = chr(92)  # обратная косая черта: флаги IMAP пишутся как \Seen, \Draft, \Deleted

RAW = b"From: a@b.com" + b"\r\n" + b"Subject: test" + b"\r\n\r\n" + b"hello"


def response(*lines, result="OK"):
    return NS(result=result, lines=list(lines))


class FakeImap:
    """Записывает все команды и отвечает заготовленными ответами в формате aioimaplib (проверено по исходникам библиотеки)."""

    last = None

    def __init__(self, host=None, port=None):
        self.calls = []
        self.drafts_listing = [
            b'(' + BS.encode() + b'HasNoChildren) "/" "INBOX"',
            b'(' + BS.encode() + b'HasNoChildren ' + BS.encode() + b'Drafts) "/" "[Gmail]/&BCcENQRABD0ENQQ7BDsEOA-"',
            b'(' + BS.encode() + b'HasNoChildren ' + BS.encode() + b'Sent) "/" "[Gmail]/Sent Mail"',
            b'(' + BS.encode() + b'HasNoChildren ' + BS.encode() + b'Junk) "/" "[Gmail]/&BCEEPwQwBDw-"',
        ]
        self.search_lines = [b"5 9", b"Search completed (Success)"]
        self.fail_command = None
        FakeImap.last = self
        FakeImap.instances.append(self)

    instances: list = []

    def _answer(self, name, *lines):
        self.calls.append(name)
        return response(*lines, result="NO" if name == self.fail_command else "OK")

    async def wait_hello_from_server(self): self.calls.append(("hello",))
    async def login(self, user, password): self.calls.append(("login", user)); return response()
    async def logout(self): self.calls.append(("logout",)); return response()

    async def select(self, mailbox="INBOX"):
        self.calls.append(("select", mailbox))
        return response(b"[UIDVALIDITY 1234] UIDs valid", b"12 EXISTS")

    async def list(self, reference, pattern):
        self.calls.append(("list", reference, pattern)); return response(*self.drafts_listing)

    async def uid_search(self, *criteria, charset="utf-8"):
        self.calls.append(("uid_search",) + criteria); return response(*self.search_lines)

    async def uid(self, command, *args):
        self.calls.append(("uid", command) + args)
        if command.lower() == "fetch":
            return response(b"1 FETCH (UID " + args[0].encode() + b" BODY[] {%d}" % len(RAW), bytearray(RAW), b")",
                            b"Fetch completed (Success)")
        return response()

    async def append(self, message_bytes, mailbox="INBOX", flags=None, date=None):
        self.calls.append(("append", mailbox, flags, message_bytes)); return response()

    async def expunge(self):
        self.calls.append(("expunge",)); return response()


class MailBackendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeImap.instances = []
        for patcher in (mock.patch.object(be.aioimaplib, "IMAP4_SSL", FakeImap),
                        mock.patch.object(settings, "GMAIL_ADDRESS", "agency@example.com"),
                        mock.patch.object(settings, "GMAIL_APP_PASSWORD", SecretStr("app-password"))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.backend = be.ImapSmtpBackend()

    def calls(self, name):
        return [c for imap in FakeImap.instances for c in imap.calls if c[0] == name]

    def test_backend_requires_credentials(self):
        with mock.patch.object(settings, "GMAIL_APP_PASSWORD", None):
            with self.assertRaises(be.MailError):
                be.ImapSmtpBackend()

    def test_uids_are_parsed_defensively(self):
        self.assertEqual(be._uids(response(b"SEARCH 5 9", b"Search completed (Success)")), ["5", "9"])
        self.assertEqual(be._uids(response(b"5 9")), ["5", "9"])
        self.assertEqual(be._uids(response()), [])

    async def test_fetch_unseen_uses_uid_search_and_peeks_without_marking_read(self):
        messages = await self.backend.fetch_unseen(limit=10)
        self.assertEqual([uid for uid, _ in messages], ["5", "9"])
        self.assertEqual(messages[0][1], RAW)                                   # тело письма (литерал) извлечено целиком
        # search через uid_search (uid("search") библиотека не поддерживает), диапазон от рубежа и только непрочитанные
        self.assertEqual(self.calls("uid_search"), [("uid_search", "UID", "1:*", "UNSEEN")])
        fetches = self.calls("uid")
        self.assertTrue(all(c[1] == "fetch" and c[3] == "(BODY.PEEK[])" for c in fetches))
        self.assertEqual(self.calls("login"), [("login", "agency@example.com")])
        self.assertEqual(len(self.calls("logout")), 1)                          # соединение закрыто

    async def test_fetch_respects_limit(self):
        self.assertEqual(len(await self.backend.fetch_unseen(limit=1)), 1)

    async def test_fetch_asks_only_for_mail_newer_than_baseline_and_filters_the_imap_quirk(self):
        # IMAP-диапазон «N:*» всегда включает последнее письмо, даже если его номер меньше N: код отбрасывает такие номера
        messages = await self.backend.fetch_unseen(limit=10, after_uid=5)
        self.assertEqual(self.calls("uid_search"), [("uid_search", "UID", "6:*", "UNSEEN")])
        self.assertEqual([uid for uid, _ in messages], ["9"])                   # письмо №5 (старее рубежа) отброшено
        self.assertEqual(await self.backend.fetch_unseen(limit=10, after_uid=9), [])

    async def test_position_returns_last_uid_and_uidvalidity(self):
        position = await self.backend.position()
        self.assertEqual((position.uidvalidity, position.last_uid), (1234, 9))
        self.assertEqual(self.calls("uid_search")[-1], ("uid_search", "ALL"))

    async def test_renumbered_mailbox_is_detected(self):
        with self.assertRaises(be.MailboxChanged):
            await self.backend.fetch_unseen(limit=10, after_uid=5, expect_validity=999)
        await self.backend.fetch_unseen(limit=10, after_uid=5, expect_validity=1234)  # совпадает: всё в порядке

    async def test_spam_folder_is_found_by_junk_flag_and_scanned_separately(self):
        messages = await self.backend.fetch_unseen(limit=10, after_uid=5, mailbox="spam")
        self.assertIn(("select", '"[Gmail]/&BCEEPwQwBDw-"'), self.calls("select"))      # локализованное имя «Спам» с сервера
        self.assertNotIn(("select", "INBOX"), self.calls("select"))
        self.assertEqual([uid for uid, _ in messages], ["9"])

        position = await self.backend.position("spam")
        self.assertEqual(position.last_uid, 9)

        await self.backend.mark_seen("9", "spam")
        selects = [c for c in self.calls("select")]
        self.assertTrue(all(c[1] == '"[Gmail]/&BCEEPwQwBDw-"' for c in selects))         # везде именно папка «Спам»
        self.assertIn(("uid", "store", "9", "+FLAGS", "(" + BS + "Seen)"), self.calls("uid"))

    async def test_inbox_is_the_default_mailbox(self):
        await self.backend.fetch_unseen(limit=10)
        self.assertIn(("select", "INBOX"), self.calls("select"))

    async def test_spam_folder_falls_back_to_configured_name(self):
        original = FakeImap.__init__

        def without_junk(self_, host=None, port=None):
            original(self_, host, port)
            self_.drafts_listing = [b'(' + BS.encode() + b'HasNoChildren) "/" "INBOX"']

        with mock.patch.object(FakeImap, "__init__", without_junk):
            await self.backend.fetch_unseen(limit=10, mailbox="spam")
        self.assertIn(("select", '"[Gmail]/Spam"'), self.calls("select"))

    def test_folder_flag_can_be_the_first_flag(self):
        listing = response(b'(' + BS.encode() + b'Junk ' + BS.encode() + b'HasNoChildren) "/" "[Gmail]/Spam"')
        self.assertEqual(be._folder_from_list(listing, "Junk"), '"[Gmail]/Spam"')
        self.assertIsNone(be._folder_from_list(listing, "Drafts"))

    def test_uidvalidity_parsing(self):
        self.assertEqual(be._uidvalidity(response(b"[UIDVALIDITY 42] UIDs valid")), 42)
        self.assertEqual(be._uidvalidity(response(b"3 EXISTS")), 0)                   # не нашли: проверку не делаем

    async def test_mark_seen_sets_the_seen_flag(self):
        await self.backend.mark_seen("5")
        self.assertIn(("uid", "store", "5", "+FLAGS", "(" + BS + "Seen)"), self.calls("uid"))

    async def test_draft_goes_to_the_localized_drafts_folder_found_by_flag(self):
        message = build_reply_message(from_addr="agency@example.com", to_addr="a@b.com", subject="Тема", body="Текст",
                                      in_reply_to="<m1@x>", references="")
        await self.backend.save_draft(message)
        (_, mailbox, flags, payload), = self.calls("append")
        self.assertEqual(mailbox, '"[Gmail]/&BCcENQRABD0ENQQ7BDsEOA-"')       # имя ровно как прислал сервер, в кавычках
        self.assertEqual(flags, BS + "Draft")
        self.assertIn(message["Message-ID"].encode(), payload)
        await self.backend.save_draft(message)
        self.assertEqual(len(self.calls("list")), 2 - 1)                        # папку ищем один раз (результат запомнен)

    async def test_falls_back_to_configured_drafts_folder(self):
        original = FakeImap.__init__

        def without_drafts(self_, host=None, port=None):
            original(self_, host, port)
            self_.drafts_listing = [b'(' + BS.encode() + b'HasNoChildren) "/" "INBOX"']

        with mock.patch.object(FakeImap, "__init__", without_drafts):
            message = build_reply_message(from_addr="a@x.com", to_addr="b@x.com", subject="s", body="t",
                                          in_reply_to="", references="")
            await self.backend.save_draft(message)
        self.assertEqual(self.calls("append")[0][1], '"[Gmail]/Drafts"')

    async def test_delete_draft_finds_it_by_message_id_flags_deleted_and_expunges(self):
        await self.backend.delete_draft("<d1@x>")
        self.assertIn(("uid_search", "HEADER", "Message-ID", '"<d1@x>"'), self.calls("uid_search"))
        stores = [c for c in self.calls("uid") if c[1] == "store"]
        self.assertEqual([c[2] for c in stores], ["5", "9"])
        self.assertTrue(all(c[3:] == ("+FLAGS", "(" + BS + "Deleted)") for c in stores))
        self.assertEqual(len(self.calls("expunge")), 1)
        self.assertIn(("select", '"[Gmail]/&BCcENQRABD0ENQQ7BDsEOA-"'), self.calls("select"))

    async def test_failed_imap_command_raises_mail_error(self):
        original = FakeImap.select

        async def refusing_select(self_, mailbox="INBOX"):
            return response(result="NO")

        with mock.patch.object(FakeImap, "select", refusing_select):
            with self.assertRaises(be.MailError):
                await self.backend.fetch_unseen(limit=5)
        self.assertEqual(len(self.calls("logout")), 1)                          # даже при ошибке соединение закрывается

    async def test_send_uses_smtp_over_tls_with_app_password(self):
        sent = []

        async def fake_send(message, **kwargs):
            sent.append((message, kwargs))

        with mock.patch.object(be.aiosmtplib, "send", fake_send):
            message = build_reply_message(from_addr="agency@example.com", to_addr="a@b.com", subject="s", body="t",
                                          in_reply_to="", references="")
            await self.backend.send(message)
        _, kwargs = sent[0]
        self.assertEqual((kwargs["hostname"], kwargs["port"], kwargs["use_tls"]), ("smtp.gmail.com", 465, True))
        self.assertEqual((kwargs["username"], kwargs["password"]), ("agency@example.com", "app-password"))

    def test_quoting_escapes_quotes_and_backslashes(self):
        self.assertEqual(be._quote('a"b'), '"a' + BS + '"b"')
        self.assertEqual(be._quote("a" + BS + "b"), '"a' + BS + BS + 'b"')
