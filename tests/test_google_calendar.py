import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest import mock

from app.booking import factory
from app.booking.google_calendar import GoogleCalendarStore
from app.booking.service import BookingService, NullStore
from app.config import settings


class FakeResponse:
    def __init__(self, data=None, status=200):
        self._data, self.status_code = data or {}, status

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self):
        self.calls = []
        self.responses = []

    def _next(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.responses.pop(0)

    def post(self, url, **kw):
        return self._next("POST", url, **kw)

    def delete(self, url, **kw):
        return self._next("DELETE", url, **kw)


T1 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)


class GoogleCalendarStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = FakeSession()
        self.store = GoogleCalendarStore("owner@gmail.com", "unused.json", session=self.session)

    async def test_busy_parses_intervals(self):
        self.session.responses = [FakeResponse({"calendars": {"owner@gmail.com": {"busy": [
            {"start": "2026-11-10T09:30:00Z", "end": "2026-11-10T10:30:00+00:00"}]}}})]
        busy = await self.store.busy(T1, T2)
        self.assertEqual(busy, [(datetime(2026, 11, 10, 9, 30, tzinfo=timezone.utc), datetime(2026, 11, 10, 10, 30, tzinfo=timezone.utc))])
        self.assertTrue(self.session.calls[0][1].endswith("/freeBusy"))

    async def test_busy_fails_loudly_when_calendar_is_not_shared(self):
        self.session.responses = [FakeResponse({"calendars": {"owner@gmail.com": {"errors": [{"reason": "notFound"}]}}})]
        with self.assertRaises(RuntimeError):
            await self.store.busy(T1, T2)       # лучше ошибка, чем «весь день свободен» и двойные записи

    async def test_create_event_returns_id_and_quotes_calendar_id(self):
        self.session.responses = [FakeResponse({"id": "abc123"})]
        self.assertEqual(await self.store.create_event("Консультация: Анна", T1, T2, "d"), "abc123")
        method, url, kw = self.session.calls[0]
        self.assertIn("owner%40gmail.com", url)
        self.assertEqual(kw["json"]["summary"], "Консультация: Анна")

    async def test_delete_ignores_already_gone_event_but_raises_on_server_error(self):
        self.session.responses = [FakeResponse(status=410)]
        await self.store.delete_event("gone")
        self.session.responses = [FakeResponse(status=500)]
        with self.assertRaises(RuntimeError):
            await self.store.delete_event("x")


class FactoryTests(unittest.TestCase):
    def test_backends(self):
        with mock.patch.object(settings, "BOOKING_BACKEND", "none"):
            self.assertIsNone(factory.build_booking_service())
        with mock.patch.object(settings, "BOOKING_BACKEND", "local"):
            service = factory.build_booking_service()
            self.assertIsInstance(service, BookingService)
            self.assertIsInstance(service.store, NullStore)
        with mock.patch.object(settings, "BOOKING_BACKEND", "google_calendar"), \
                mock.patch.object(settings, "GOOGLE_CALENDAR_ID", None):
            with self.assertRaises(SystemExit):
                factory.build_booking_service()
        with mock.patch.object(settings, "BOOKING_BACKEND", "excel"):
            with self.assertRaises(SystemExit):
                factory.build_booking_service()
