import io
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from pydantic import SecretStr

from app.channels.telegram import admin_bot as ab
from app.config import settings
from app.core import backup
from app.core.timeutils import BUSINESS_TZ
from app.db import repository as repo
from app.tools import backup_key
from tests.support import DBTestCase
from tests.test_admin_menu import Msg

KEY = backup.new_key()


class CryptoTests(DBTestCase):
    def test_round_trip_and_unique_keys(self):
        blob = backup.encrypt(b"secret data", KEY)
        self.assertNotIn(b"secret", blob)
        self.assertEqual(backup.decrypt(blob, KEY), b"secret data")
        self.assertNotEqual(backup.new_key(), backup.new_key())

    def test_wrong_key_tampering_and_foreign_files_are_refused_with_a_clear_error(self):
        blob = backup.encrypt(b"data", KEY)
        with self.assertRaises(backup.BackupError):
            backup.decrypt(blob, backup.new_key())
        with self.assertRaises(backup.BackupError):
            backup.decrypt(blob[:-1] + bytes([blob[-1] ^ 1]), KEY)                   # один изменённый байт
        with self.assertRaises(backup.BackupError):
            backup.decrypt(b"not a backup at all, just some bytes", KEY)
        with self.assertRaises(backup.BackupError):
            backup.encrypt(b"x", "слишком-короткий-ключ")


class ArchiveTests(DBTestCase):
    async def test_backup_contains_the_database_and_business_files_and_restores_cleanly(self):
        await repo.get_or_create_user("u-backup", "telegram")
        await repo.add_message("u-backup", "user", "привет из копии")
        blob, filename = await __import__("asyncio").to_thread(backup.make_encrypted_backup, KEY)
        self.assertTrue(filename.endswith(".bak"))
        with tempfile.TemporaryDirectory() as out:
            names = backup.restore(blob, KEY, out)
            self.assertIn("agency_bot.db", names)
            self.assertTrue(any(n.startswith("data/") for n in names))
            with closing(sqlite3.connect(Path(out) / "agency_bot.db")) as db:
                self.assertEqual(db.execute("select count(*) from users where external_id='u-backup'").fetchone()[0], 1)
                self.assertEqual(db.execute("select content from messages").fetchone()[0], "привет из копии")
            with self.assertRaises(backup.BackupError):                               # повторное восстановление в ту же папку ничего не затирает
                backup.restore(blob, KEY, out)

    def test_foreign_paths_inside_the_archive_are_ignored(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("../evil.txt", "x")
            archive.writestr("data/../../evil2.txt", "x")
        with self.assertRaises(backup.BackupError):
            with tempfile.TemporaryDirectory() as out:
                backup.restore(backup.encrypt(buffer.getvalue(), KEY), KEY, out)      # базы нет: восстановление отказывает, лишнего не пишет


class FakeBot:
    def __init__(self):
        self.documents = []

    async def send_document(self, chat_id, document, caption=None):
        self.documents.append((chat_id, document.filename, len(document.data), caption))


class SendingTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot = FakeBot()
        ab._bot_holder["bot"] = self.bot
        self.addCleanup(ab._bot_holder.clear)
        patcher = mock.patch.object(settings, "BACKUP_ENCRYPTION_KEY", SecretStr(KEY))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_manual_backup_sends_an_encrypted_file_to_the_admin(self):
        status = await ab.send_backup_to_owner()
        self.assertTrue(status.startswith("✅"))
        chat_id, filename, size, caption = self.bot.documents[0]
        self.assertEqual(chat_id, settings.ADMIN_TELEGRAM_ID)
        self.assertTrue(filename.endswith(".bak"))
        self.assertGreater(size, 100)
        self.assertIn("зашифрован", caption)

    async def test_without_a_key_nothing_is_sent_and_the_owner_is_told_how_to_fix_it(self):
        with mock.patch.object(settings, "BACKUP_ENCRYPTION_KEY", None):
            status = await ab.send_backup_to_owner()
        self.assertIn("backup_key", status)
        self.assertEqual(self.bot.documents, [])

    async def test_too_big_files_are_not_sent(self):
        with mock.patch.object(backup, "MAX_TELEGRAM_BYTES", 10):
            status = await ab.send_backup_to_owner()
        self.assertIn("лимита Telegram", status)
        self.assertEqual(self.bot.documents, [])

    async def test_no_bot_means_silence(self):
        ab._bot_holder.clear()
        self.assertEqual(await ab.send_backup_to_owner(), "")

    async def test_default_interval_is_three_days(self):
        from datetime import datetime
        self.assertEqual(type(settings).model_fields["BACKUP_EVERY_DAYS"].default, 3)
        first = datetime(2026, 11, 10, 4, 0, tzinfo=BUSINESS_TZ)
        await ab.send_backup_if_due(first)
        await ab.send_backup_if_due(datetime(2026, 11, 11, 4, 0, tzinfo=BUSINESS_TZ))
        await ab.send_backup_if_due(datetime(2026, 11, 12, 4, 0, tzinfo=BUSINESS_TZ))
        self.assertEqual(len(self.bot.documents), 1)                                 # через 1 и 2 дня копии нет
        await ab.send_backup_if_due(datetime(2026, 11, 13, 4, 0, tzinfo=BUSINESS_TZ))
        self.assertEqual(len(self.bot.documents), 2)                                 # через 3 дня есть

    async def test_scheduled_backup_waits_for_the_hour_and_goes_once_a_day(self):
        from datetime import datetime
        early = datetime(2026, 11, 10, 1, 30, tzinfo=BUSINESS_TZ)
        late = datetime(2026, 11, 10, 4, 0, tzinfo=BUSINESS_TZ)
        patcher = mock.patch.object(settings, "BACKUP_EVERY_DAYS", 1)
        patcher.start()
        self.addCleanup(patcher.stop)
        await ab.send_backup_if_due(early)
        self.assertEqual(len(self.bot.documents), 0)                                 # ещё рано
        await ab.send_backup_if_due(late)
        await ab.send_backup_if_due(late.replace(hour=9))
        self.assertEqual(len(self.bot.documents), 1)                                 # в тот же день второй раз не шлём
        await ab.send_backup_if_due(datetime(2026, 11, 11, 3, 5, tzinfo=BUSINESS_TZ))
        self.assertEqual(len(self.bot.documents), 2)                                 # на следующие сутки снова

    async def test_failure_alarms_the_owner_once_per_day_not_every_check(self):
        from datetime import datetime
        notes = []

        async def fake_notify(text, **kwargs):
            notes.append(kwargs.get("kind"))
            return True

        late = datetime(2026, 11, 10, 4, 0, tzinfo=BUSINESS_TZ)
        with mock.patch.object(settings, "BACKUP_ENCRYPTION_KEY", None), mock.patch.object(ab, "notify_owner", fake_notify):
            for _ in range(5):
                await ab.send_backup_if_due(late)
        self.assertEqual(notes, ["error"])

    async def test_backup_command_is_for_the_admin_only(self):
        message = Msg()
        await ab.cmd_backup(message)
        self.assertIn("Копия отправлена", message.replies[0][0])
        stranger = Msg(user_id=999)
        await ab.cmd_backup(stranger)
        self.assertEqual(stranger.replies, [])
        self.assertEqual(len(self.bot.documents), 1)


class KeyToolTests(DBTestCase):
    def test_key_is_written_once_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("A=1\n", encoding="utf-8")
            key = backup_key.main(True, env)
            self.assertIn(f"BACKUP_ENCRYPTION_KEY={key}", env.read_text(encoding="utf-8"))
            with self.assertRaises(SystemExit):
                backup_key.main(True, env)                                           # второй ключ затёр бы возможность открыть старые копии
            self.assertEqual(env.read_text(encoding="utf-8").count("BACKUP_ENCRYPTION_KEY="), 1)
