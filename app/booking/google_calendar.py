import asyncio
import logging
from datetime import datetime
from urllib.parse import quote

from app.core.timeutils import as_utc

log = logging.getLogger(__name__)

API = "https://www.googleapis.com/calendar/v3"
SCOPE = "https://www.googleapis.com/auth/calendar"
TIMEOUT = 15


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class GoogleCalendarStore:
    """Google Календарь через REST и сервисный аккаунт. Календарь владелец открывает для email сервисного аккаунта
    с правом «вносить изменения в мероприятия». Сетевые вызовы синхронные, поэтому идут в потоке: цикл событий не блокируется."""

    def __init__(self, calendar_id: str, service_account_file: str, session=None):
        self.calendar_id = calendar_id
        if session is None:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2 import service_account
            creds = service_account.Credentials.from_service_account_file(service_account_file, scopes=[SCOPE])
            session = AuthorizedSession(creds)
        self.session = session

    def _events_url(self) -> str:
        return f"{API}/calendars/{quote(self.calendar_id, safe='')}/events"

    def _busy_sync(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        body = {"timeMin": as_utc(start).isoformat(), "timeMax": as_utc(end).isoformat(), "items": [{"id": self.calendar_id}]}
        response = self.session.post(f"{API}/freeBusy", json=body, timeout=TIMEOUT)
        response.raise_for_status()
        calendar = response.json().get("calendars", {}).get(self.calendar_id, {})
        if calendar.get("errors"):
            raise RuntimeError(f"Google Calendar: нет доступа к календарю: {calendar['errors']}")
        return [(_parse(item["start"]), _parse(item["end"])) for item in calendar.get("busy", [])]

    def _create_sync(self, summary: str, start: datetime, end: datetime, description: str) -> str:
        body = {"summary": summary, "description": description,
                "start": {"dateTime": as_utc(start).isoformat()}, "end": {"dateTime": as_utc(end).isoformat()}}
        response = self.session.post(self._events_url(), json=body, timeout=TIMEOUT)
        response.raise_for_status()
        return response.json()["id"]

    def _delete_sync(self, event_id: str) -> None:
        response = self.session.delete(f"{self._events_url()}/{quote(event_id, safe='')}", timeout=TIMEOUT)
        if response.status_code in (404, 410):      # события уже нет (владелец удалил сам): для нас это то же самое, что удалено
            return
        response.raise_for_status()

    async def busy(self, start, end):
        return await asyncio.to_thread(self._busy_sync, start, end)

    async def create_event(self, summary, start, end, description):
        return await asyncio.to_thread(self._create_sync, summary, start, end, description)

    async def delete_event(self, event_id):
        await asyncio.to_thread(self._delete_sync, event_id)
