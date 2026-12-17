import logging
import os
import time

from app.config import settings

log = logging.getLogger(__name__)


def beat(path: str | None = None) -> None:
    """Обновляет время изменения файла «пульса». Пока HEARTBEAT_FILE не задан (локальный запуск), ничего не делает."""
    path = path if path is not None else settings.HEARTBEAT_FILE
    if not path:
        return
    try:
        with open(path, "a"):
            pass
        os.utime(path, None)
    except OSError:
        log.warning("Не удалось обновить файл пульса %s", path)


def is_alive(path: str, max_age_sec: float = 600.0) -> bool:
    """Жив ли бот: файл пульса существует и обновлялся недавно. Используется в healthcheck контейнера."""
    try:
        return time.time() - os.path.getmtime(path) < max_age_sec
    except OSError:
        return False


def ping_external(url: str | None = None, timeout: float = 10.0) -> bool:
    """Шлёт «я жив» во внешний сервис (Healthchecks.io и подобные). Без HEALTHCHECK_PING_URL ничего не делает.
    Если сервер или бот упали, пинги прекращаются, и сервис пишет владельцу сам. Сбой отправки только логируется."""
    url = url if url is not None else settings.HEALTHCHECK_PING_URL
    if not url:
        return False
    try:
        import requests

        requests.get(url, timeout=timeout).raise_for_status()
        return True
    except Exception as exc:
        # Адрес содержит секретный ключ проверки: в лог пишем только тип ошибки
        log.warning("Не удалось отправить внешний пинг: %s", type(exc).__name__)
        return False
