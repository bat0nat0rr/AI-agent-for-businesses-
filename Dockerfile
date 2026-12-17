# Образ ИИ-менеджера. Не проверялся сборкой на этой машине (Docker на ней не установлен): первую сборку делайте на сервере.
FROM python:3.13-slim

# PYTHONUNBUFFERED: логи сразу попадают в `docker logs`, а не копятся в буфере.
# TZ: время в логах по Варшаве (бизнес-логика всё равно использует BUSINESS_TIMEZONE, это только для читаемости логов).
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Warsaw

# Бот работает НЕ от root: если в коде найдут уязвимость, у процесса не будет прав на весь контейнер.
# /state: сюда пишутся база, сессия Telegram и файл «пульса» (монтируется томом, переживает пересборку образа).
RUN useradd --create-home --uid 10001 app \
    && mkdir /state \
    && chown app:app /state

WORKDIR /app

# Сначала только список зависимостей: пока он не менялся, слой с установкой берётся из кэша и сборка идёт быстро
COPY requirements.txt .
RUN pip install -r requirements.txt

# Код и данные бизнеса. Секреты (.env, сессия, базы) сюда не попадают: см. .dockerignore
COPY --chown=app:app app ./app
COPY --chown=app:app data ./data
COPY --chown=app:app main.py ./

USER app
VOLUME ["/state"]

CMD ["python", "main.py"]
