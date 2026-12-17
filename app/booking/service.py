import asyncio
import logging
import time
from datetime import date, datetime, timedelta
from typing import Protocol

from app.booking.hours import BusinessHours
from app.core.timeutils import BUSINESS_TZ, as_utc, now_utc, to_business_tz
from app.db import repository as repo

log = logging.getLogger(__name__)

BUSY_CACHE_SEC = 90


class CalendarStore(Protocol):
    """Внешний календарь. Другой инструмент клиента (Excel, CRM) подключается реализацией этого интерфейса."""

    async def busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]: ...

    async def create_event(self, summary: str, start: datetime, end: datetime, description: str) -> str | None: ...

    async def delete_event(self, event_id: str) -> None: ...


class NullStore:
    """Без внешнего календаря: занятость берётся только из нашей базы."""

    async def busy(self, start, end):
        return []

    async def create_event(self, summary, start, end, description):
        return None

    async def delete_event(self, event_id):
        return None


# Пометка удержанного времени, которое освободилось без записи (ответ не ушёл клиенту). С неё же начинается пометка суточной очистки
RELEASED_NOTE = "Ответ не был отправлен клиенту"


def _cut_out(busy, start: datetime, end: datetime):
    """Занятые интервалы без куска [start, end): так календарь не считает занятым время собственной записи клиента."""
    result = []
    for a, b in busy:
        a, b = as_utc(a), as_utc(b)
        if b <= start or a >= end:
            result.append((a, b))
            continue
        if a < start:
            result.append((a, start))
        if end < b:
            result.append((end, b))
    return result


# Формат встречи: код в базе и в инструменте модели -> как писать людям
MEETING_FORMATS = {"office": "в офисе", "online": "онлайн (видеосвязь)", "phone": "по телефону"}


def format_title(code: str | None) -> str:
    """«в офисе», «онлайн (видеосвязь)», «по телефону»; пустая строка, если формат не выбран (старые записи)."""
    return MEETING_FORMATS.get((code or "").strip(), "")


def event_description(client_name: str, contact: str, meeting_format: str | None = "") -> str:
    """Описание события в календаре владельца."""
    lines = [f"Клиент: {client_name}", f"Контакт: {contact}"]
    if format_title(meeting_format):
        lines.append(f"Формат: {format_title(meeting_format)}")
    lines.append("Источник: ИИ-менеджер")
    return "\n".join(lines)


class BookingError(Exception):
    """Понятная причина отказа: её можно показать модели или владельцу."""


class BookingService:
    def __init__(self, store: CalendarStore, hours: BusinessHours):
        self.store = store
        self.hours = hours
        self._lock = asyncio.Lock()      # проверка слота и запись в календарь идут одним куском: двух клиентов на одно время не будет
        self._busy_cache: dict[tuple, tuple[float, list]] = {}      # ответ календаря для таблицы свободного времени, живёт BUSY_CACHE_SEC

    async def _store_busy(self, start: datetime, end: datetime, fresh: bool) -> list:
        """fresh=True: настоящий запрос к календарю (так проверяется запись и перенос). Иначе допустим ответ не старше BUSY_CACHE_SEC."""
        key = (start, end)
        now = time.monotonic()
        cached = self._busy_cache.get(key)
        if not fresh and cached and now - cached[0] < BUSY_CACHE_SEC:
            return list(cached[1])
        busy = list(await self.store.busy(start, end))
        self._busy_cache[key] = (now, busy)
        if len(self._busy_cache) > 64:
            self._busy_cache = {k: v for k, v in self._busy_cache.items() if now - v[0] < BUSY_CACHE_SEC}
        return list(busy)

    async def _busy(self, start: datetime, end: datetime, ignore_booking_id: int | None = None, fresh: bool = True):
        busy = await self._store_busy(start, end, fresh)
        if ignore_booking_id is not None:
            # Календарь отдаёт и событие самой переносимой записи: без вычитания перенос на 10:30 при записи 10:00-11:00 считался бы занятым
            own = await repo.get_booking(ignore_booking_id)
            if own and own.event_id:
                busy = _cut_out(busy, as_utc(own.start_at), as_utc(own.end_at))
        for booking in await repo.get_active_bookings_between(start, end):
            if booking.id == ignore_booking_id:
                continue
            busy.append((as_utc(booking.start_at), as_utc(booking.end_at)))
            if booking.status == "awaiting" and booking.proposed_start:      # ждём ответа клиента: новое время тоже придержано
                length = as_utc(booking.end_at) - as_utc(booking.start_at)
                busy.append((as_utc(booking.proposed_start), as_utc(booking.proposed_start) + length))
        return busy

    def _fits(self, start: datetime, end: datetime, busy) -> bool:
        local_start, local_end = to_business_tz(start), to_business_tz(end)
        if local_start.date() != local_end.date():
            return False
        window = self.hours.window(local_start.date())
        if not window or start < as_utc(window[0]) or end > as_utc(window[1]):
            return False
        if any(start < as_utc(b) and end > as_utc(a) for a, b in self.hours.break_intervals(local_start.date())):
            return False
        return not any(start < as_utc(b_end) and end > as_utc(b_start) for b_start, b_end in busy)

    def _check_horizon(self, start: datetime) -> None:
        now = now_utc()
        if start < now + timedelta(hours=self.hours.min_notice_hours):
            raise BookingError(f"Слишком близко по времени: записываем не раньше чем через {self.hours.min_notice_hours:g} ч")
        if start > now + timedelta(days=self.hours.horizon_days):
            raise BookingError(f"Слишком далеко: записываем не дальше чем на {self.hours.horizon_days} дн. вперёд")

    async def movable_booking(self, uid: str):
        """Действующая подтверждённая запись клиента, которую он может перенести (или None)."""
        for booking in await repo.list_user_bookings(uid):
            if booking.status == "confirmed" and as_utc(booking.start_at) >= now_utc():
                return booking
        return None

    async def free_slots(self, day_from: date, days: int = 7, duration: int | None = None,
                         limit_per_day: int = 6, for_booking: int | None = None) -> dict[str, list[str]]:
        """{'2026-11-10': ['09:00', '09:30', ...]} — только дни со свободным временем.
        for_booking: id записи, которую переносят. Её собственное время считается свободным, кроме точного совпадения с её началом."""
        duration = duration or self.hours.default_duration
        first = datetime.combine(day_from, datetime.min.time(), tzinfo=BUSINESS_TZ)
        busy = await self._busy(as_utc(first), as_utc(first + timedelta(days=days)), ignore_booking_id=for_booking, fresh=False)
        own_start = None
        if for_booking is not None:
            own = await repo.get_booking(for_booking)
            own_start = as_utc(own.start_at) if own else None
        earliest = now_utc() + timedelta(hours=self.hours.min_notice_hours)
        latest = now_utc() + timedelta(days=self.hours.horizon_days)
        result: dict[str, list[str]] = {}
        for offset in range(days):
            day = day_from + timedelta(days=offset)
            window = self.hours.window(day)
            if not window:
                continue
            slots = []
            cursor = window[0]
            while cursor + timedelta(minutes=duration) <= window[1]:
                end = cursor + timedelta(minutes=duration)
                if (as_utc(cursor) >= earliest and as_utc(cursor) <= latest and as_utc(cursor) != own_start
                        and self._fits(as_utc(cursor), as_utc(end), busy)):
                    slots.append(cursor.strftime("%H:%M"))
                cursor += timedelta(minutes=self.hours.slot_minutes)
            if slots:
                result[day.isoformat()] = slots[:limit_per_day] if limit_per_day else slots
        return result

    async def book(self, user_external_id: str, client_name: str, contact: str, service: str, start: datetime,
                   duration: int | None = None, hold: bool = False, meeting_format: str = ""):
        """hold=True: режим «Черновики». Время занято, но события в календаре нет, пока владелец не отправит ответ клиенту."""
        start = as_utc(start)
        end = start + timedelta(minutes=duration or self.hours.default_duration)
        self._check_horizon(start)
        async with self._lock:
            if not self._fits(start, end, await self._busy(start, end)):
                raise BookingError("Это время недоступно: занято или вне рабочих часов")
            if hold:
                return await repo.create_booking(user_external_id, client_name, contact, service, start, end, status="held",
                                                 meeting_format=meeting_format)
            summary = f"{service or 'Встреча'}: {client_name or 'клиент'}"
            description = event_description(client_name, contact, meeting_format)
            try:
                event_id = await self.store.create_event(summary, start, end, description)
            except Exception as exc:
                # Календарь недоступен: запись сохраняем как failed, владелец увидит её в «Записях» и решит вручную
                log.exception("Не удалось создать событие в календаре")
                booking = await repo.create_booking(user_external_id, client_name, contact, service, start, end,
                                                    status="failed", note=f"Календарь недоступен: {exc}", meeting_format=meeting_format)
                return booking
            return await repo.create_booking(user_external_id, client_name, contact, service, start, end,
                                             status="confirmed", event_id=event_id, meeting_format=meeting_format)

    async def move(self, booking_id: int, new_start: datetime):
        """Клиент сам переносит подтверждённую запись. Новое событие создаётся раньше, чем удаляется старое: при сбое запись остаётся на прежнем времени."""
        new_start = as_utc(new_start)
        booking = await repo.get_booking(booking_id)
        if not booking or booking.status != "confirmed":
            raise BookingError("Запись нельзя переносить")
        new_end = new_start + (as_utc(booking.end_at) - as_utc(booking.start_at))
        self._check_horizon(new_start)
        async with self._lock:
            if not self._fits(new_start, new_end, await self._busy(new_start, new_end, ignore_booking_id=booking_id)):
                raise BookingError("Это время недоступно: занято или вне рабочих часов")
            new_event = None
            try:
                new_event = await self.store.create_event(
                    f"{booking.service or 'Встреча'}: {booking.client_name or 'клиент'}", new_start, new_end,
                    event_description(booking.client_name, booking.contact, booking.meeting_format))
                if booking.event_id:
                    await self.store.delete_event(booking.event_id)
            except Exception:
                log.exception("Не удалось перенести событие в календаре")
                if new_event:
                    try:
                        await self.store.delete_event(new_event)
                    except Exception:
                        log.exception("Не удалось убрать лишнее событие %s", new_event)
                raise BookingError("Календарь не отвечает: запись осталась на прежнем времени")
            await repo.update_booking(booking_id, start_at=new_start, end_at=new_end, event_id=new_event,
                                      note="Перенесено клиентом через бота")
        return await repo.get_booking(booking_id)

    async def confirm_hold(self, booking_id: int):
        """Владелец отправил клиенту ответ с записью: создаём событие в календаре. None, если запись уже не удержана."""
        booking = await repo.get_booking(booking_id)
        if not booking or booking.status != "held":
            return None
        try:
            event_id = await self.store.create_event(
                f"{booking.service or 'Встреча'}: {booking.client_name or 'клиент'}", as_utc(booking.start_at), as_utc(booking.end_at),
                event_description(booking.client_name, booking.contact, booking.meeting_format))
        except Exception as exc:
            log.exception("Не удалось создать событие в календаре для удержанной записи")
            await repo.update_booking(booking_id, status="failed", note=f"Календарь недоступен: {exc}")
        else:
            await repo.update_booking(booking_id, status="confirmed", event_id=event_id)
        return await repo.get_booking(booking_id)

    async def release_hold(self, booking_id: int, note: str = RELEASED_NOTE) -> None:
        booking = await repo.get_booking(booking_id)
        if booking and booking.status == "held":
            await repo.update_booking(booking_id, status="cancelled", note=note)

    async def cancel(self, booking_id: int):
        booking = await repo.get_booking(booking_id)
        if not booking or booking.status == "cancelled":
            raise BookingError("Запись не найдена или уже отменена")
        if booking.event_id:
            try:
                await self.store.delete_event(booking.event_id)
            except Exception:
                log.exception("Не удалось удалить событие %s из календаря", booking.event_id)
                raise BookingError("Календарь не отвечает: запись не отменена, попробуйте позже")
        await repo.update_booking(booking_id, status="cancelled", proposed_start=None)
        return await repo.get_booking(booking_id)

    async def propose_reschedule(self, booking_id: int, new_start: datetime):
        """Владелец выбрал новое время: придерживаем его и ждём ответа клиента. Старое время пока остаётся за клиентом."""
        new_start = as_utc(new_start)
        booking = await repo.get_booking(booking_id)
        if not booking or booking.status not in ("confirmed", "awaiting"):
            raise BookingError("Запись нельзя переносить")
        length = as_utc(booking.end_at) - as_utc(booking.start_at)
        self._check_horizon(new_start)
        async with self._lock:
            busy = await self._busy(new_start, new_start + length, ignore_booking_id=booking_id)
            if not self._fits(new_start, new_start + length, busy):
                raise BookingError("Это время недоступно: занято или вне рабочих часов")
            await repo.update_booking(booking_id, status="awaiting", proposed_start=new_start)
        return await repo.get_booking(booking_id)

    async def confirm_reschedule(self, booking_id: int):
        booking = await repo.get_booking(booking_id)
        if not booking or booking.status != "awaiting" or not booking.proposed_start:
            raise BookingError("Нет предложенного переноса")
        new_start = as_utc(booking.proposed_start)
        new_end = new_start + (as_utc(booking.end_at) - as_utc(booking.start_at))
        async with self._lock:
            # Это одна и та же запись клиента: в базе меняется время, второй записи не появляется. В календаре новое событие создаётся
            # раньше, чем удаляется старое: при сбое календаря старое событие остаётся на месте, а не пропадает
            summary = f"{booking.service or 'Встреча'}: {booking.client_name or 'клиент'}"
            try:
                new_event = await self.store.create_event(
                    summary, new_start, new_end, event_description(booking.client_name, booking.contact, booking.meeting_format))
            except Exception as exc:
                log.exception("Не удалось перенести событие в календаре")
                await repo.update_booking(booking_id, status="failed", note=f"Календарь недоступен при переносе: {exc}")
                raise BookingError("Календарь не отвечает: перенос нужно сделать вручную")
            await repo.update_booking(booking_id, status="confirmed", start_at=new_start, end_at=new_end,
                                      event_id=new_event, proposed_start=None)
            if booking.event_id:
                try:
                    await self.store.delete_event(booking.event_id)
                except Exception:
                    # Запись уже на новом времени; в календаре осталось лишнее старое событие, владелец уберёт его сам
                    log.exception("Не удалось удалить старое событие %s после переноса", booking.event_id)
                    await repo.update_booking(booking_id, note="Перенесено. Старое событие в календаре не удалилось: уберите его вручную")
        return await repo.get_booking(booking_id)

    async def decline_reschedule(self, booking_id: int, note: str = ""):
        """Клиент отказался от нового времени: запись остаётся на прежнем, владелец увидит отметку."""
        booking = await repo.get_booking(booking_id)
        if not booking or booking.status != "awaiting":
            raise BookingError("Нет предложенного переноса")
        await repo.update_booking(booking_id, status="confirmed", proposed_start=None, note=note or "Клиента не устроило новое время")
        return await repo.get_booking(booking_id)
