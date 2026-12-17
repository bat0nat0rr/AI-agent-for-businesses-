import asyncio
import importlib.util
import os
import re
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from app.channels.telegram import maintenance
from app.config import Settings, settings
from app.core import heartbeat
from app.tools import backup_db

ROOT = Path(__file__).resolve().parent.parent

# Docker на машине разработки не установлен, поэтому файлы развёртывания нельзя собрать. Эти тесты ловят то, что ловится без Docker:
# опечатки в именах настроек, расхождение путей между compose и кодом, секреты в образе.


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


class ComposeFileTests(unittest.TestCase):
    def setUp(self):
        self.compose = read("docker-compose.yml")

    def environment(self) -> dict[str, str]:
        block = self.compose.split("environment:", 1)[1].split("volumes:", 1)[0]
        return dict(re.findall(r"^\s{6}([A-Z_]+):\s*(\S+)", block, re.MULTILINE))

    def test_every_environment_variable_is_a_real_setting(self):
        env = self.environment()
        self.assertEqual(set(env) - {"TZ"}, {"DATABASE_URL", "TELEGRAM_SESSION", "HEARTBEAT_FILE"})
        for name in set(env) - {"TZ"}:
            self.assertIn(name, Settings.model_fields, f"{name} нет в app/config.py: опечатка в docker-compose.yml?")

    def test_state_paths_are_inside_the_persistent_volume(self):
        env = self.environment()
        self.assertTrue(env["DATABASE_URL"].startswith("sqlite+aiosqlite:////state/"))   # 4 слэша: абсолютный путь
        self.assertTrue(env["TELEGRAM_SESSION"].startswith("/state/"))
        self.assertTrue(env["HEARTBEAT_FILE"].startswith("/state/"))
        self.assertIn("agency_state:/state", self.compose)
        self.assertRegex(self.compose, r"(?m)^volumes:\s*\n\s+agency_state:")

    def test_database_url_matches_the_backup_tool(self):
        path = backup_db.database_path(self.environment()["DATABASE_URL"])
        self.assertEqual(path.as_posix(), "/state/agency_bot.db")

    def test_service_is_safe_and_self_healing(self):
        self.assertIn("restart: unless-stopped", self.compose)
        self.assertIn("env_file: .env", self.compose)
        self.assertNotIn("ports:", self.compose)                       # наружу ничего не публикуется
        self.assertIn("./data:/app/data", self.compose)
        self.assertIn("healthcheck:", self.compose)
        self.assertIn("max-size", self.compose)                        # логи ограничены

    def test_healthcheck_reads_the_same_file_the_bot_writes(self):
        self.assertIn(f"is_alive('{self.environment()['HEARTBEAT_FILE']}')", self.compose)


class DockerfileTests(unittest.TestCase):
    def setUp(self):
        self.dockerfile = read("Dockerfile")
        self.ignore = read(".dockerignore").splitlines()

    def test_runs_as_non_root_and_starts_the_bot(self):
        lines = [line.strip() for line in self.dockerfile.splitlines()]
        self.assertIn("USER app", lines)
        self.assertLess(lines.index("RUN pip install -r requirements.txt"), lines.index("USER app"))
        self.assertIn('CMD ["python", "main.py"]', lines)

    def test_secrets_are_never_copied_into_the_image(self):
        self.assertNotRegex(self.dockerfile, r"COPY\s+.*\.env")
        self.assertNotIn("COPY . ", self.dockerfile)                     # копируем только нужное, а не всю папку
        for pattern in (".env", "*.session", "*.db", "*.db-wal", ".git/", ".venv/"):
            self.assertIn(pattern, self.ignore, f"{pattern} должен быть в .dockerignore")

    def test_dependencies_are_installed_before_the_code_for_layer_caching(self):
        self.assertLess(self.dockerfile.index("COPY requirements.txt"), self.dockerfile.index("COPY --chown=app:app app"))

    def test_python_version_matches_development(self):
        self.assertIn("python:3.13", self.dockerfile)

    def test_gitignore_keeps_backups_out_of_git(self):
        self.assertIn("backups/", read(".gitignore"))


class DocumentationTests(unittest.TestCase):
    def test_deploy_guide_commands_point_to_existing_modules(self):
        guide = read("DEPLOY.md")
        for module in re.findall(r"python -m (app\.tools\.\w+)", guide):
            self.assertIsNotNone(importlib.util.find_spec(module), f"в DEPLOY.md упомянут несуществующий модуль {module}")
        self.assertIn("не собирались и не запускались", guide)           # прямо сказано, что сборка не проверена


class HeartbeatTests(unittest.TestCase):
    def test_beat_creates_and_refreshes_the_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "heartbeat")
            self.assertFalse(heartbeat.is_alive(path))
            heartbeat.beat(path)
            self.assertTrue(heartbeat.is_alive(path))
            os.utime(path, (time.time() - 1000, time.time() - 1000))
            self.assertFalse(heartbeat.is_alive(path, max_age_sec=300))      # давно не обновлялся: бот считается зависшим
            heartbeat.beat(path)
            self.assertTrue(heartbeat.is_alive(path, max_age_sec=300))

    def test_disabled_without_a_configured_file(self):
        with mock.patch.object(settings, "HEARTBEAT_FILE", ""):
            heartbeat.beat()  # локальный запуск: ничего не создаётся и не падает

    def test_unwritable_path_does_not_crash_the_bot(self):
        with self.assertLogs("app.core.heartbeat", level="WARNING"):
            heartbeat.beat("/nonexistent-folder/heartbeat")


class MaintenanceHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_round_of_the_background_loop_gives_a_pulse(self):
        beats = []

        async def fake_tick(client):
            pass

        async def stop_after_first_round(seconds):
            raise asyncio.CancelledError

        with mock.patch.object(maintenance, "maintenance_tick", fake_tick), \
                mock.patch.object(maintenance, "beat", lambda: beats.append(1)), \
                mock.patch.object(maintenance.asyncio, "sleep", stop_after_first_round):
            with self.assertRaises(asyncio.CancelledError):
                await maintenance.maintenance_loop(object())
        self.assertEqual(beats, [1])

    async def test_a_failing_round_still_gives_a_pulse(self):
        beats = []

        async def broken_tick(client):
            raise RuntimeError("сбой круга")

        async def stop(seconds):
            raise asyncio.CancelledError

        with mock.patch.object(maintenance, "maintenance_tick", broken_tick), \
                mock.patch.object(maintenance, "beat", lambda: beats.append(1)), \
                mock.patch.object(maintenance.asyncio, "sleep", stop), \
                self.assertLogs("app.channels.telegram.maintenance", level="ERROR"):
            with self.assertRaises(asyncio.CancelledError):
                await maintenance.maintenance_loop(object())
        self.assertEqual(beats, [1])   # ошибка в круге не должна давать ложный «бот завис»: цикл-то работает


class BackupTests(unittest.TestCase):
    def make_database(self, folder: str) -> Path:
        source = Path(folder) / "agency_bot.db"
        with closing(sqlite3.connect(source)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
            db.executemany("INSERT INTO users (name) VALUES (?)", [(f"клиент {n}",) for n in range(50)])
            db.commit()
        return source

    def test_backup_is_a_complete_standalone_copy(self):
        with tempfile.TemporaryDirectory() as folder:
            source = self.make_database(folder)
            # Бот пишет в базу, пока копия делается: открытое соединение с несохранённым в основной файл содержимым (WAL)
            live = sqlite3.connect(source)
            live.execute("INSERT INTO users (name) VALUES ('написан во время копирования')")
            live.commit()
            try:
                copy = backup_db.backup_database(Path(folder) / "out" / "copy.db", source=source)
            finally:
                live.close()
            with closing(sqlite3.connect(copy)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM users").fetchone()[0], 51)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_default_destination_is_in_the_backups_folder_with_a_timestamp(self):
        with tempfile.TemporaryDirectory() as folder:
            source = self.make_database(folder)
            previous = os.getcwd()
            os.chdir(folder)
            try:
                copy = backup_db.backup_database(source=source)
            finally:
                os.chdir(previous)
            self.assertEqual(copy.parent.name, "backups")
            self.assertRegex(copy.name, r"^agency_bot-\d{8}-\d{6}\.db$")
            self.assertTrue((Path(folder) / copy).exists())

    def test_database_url_parsing(self):
        self.assertEqual(backup_db.database_path("sqlite+aiosqlite:///./agency_bot.db"), Path("./agency_bot.db"))
        self.assertEqual(backup_db.database_path("sqlite+aiosqlite:////state/agency_bot.db").as_posix(), "/state/agency_bot.db")
        with self.assertRaises(ValueError):
            backup_db.database_path("postgresql+asyncpg://user:pass@host/db")

    def test_missing_database_is_reported(self):
        with self.assertRaises(FileNotFoundError):
            backup_db.backup_database(Path(tempfile.gettempdir()) / "x.db", source=Path(tempfile.gettempdir()) / "no-such.db")


class LoginToolTests(unittest.TestCase):
    def test_login_tool_uses_the_configured_session_path(self):
        source = (ROOT / "app" / "tools" / "telegram_login.py").read_text(encoding="utf-8")
        self.assertIn("settings.TELEGRAM_SESSION", source)
        self.assertIn("settings.TELEGRAM_SESSION", read("main.py"))      # бот и инструмент входа используют один файл сессии
