import csv
import re
from pathlib import Path
from typing import Optional

# Определяем точный путь к папке data/ в корне нашего проекта
BASE_DIR = Path(__file__).resolve().parent.parent.parent
SERVICES_FILE = BASE_DIR / "data" / "business_services.csv"
CRM_CLIENTS_FILE = BASE_DIR / "data" / "business_crm_clients.csv"
# Сведения об агентстве (адрес, контакты, консультация, процесс, гарантии, тон): свободный текст, попадает в подсказку модели после прайса
PROFILE_FILE = BASE_DIR / "data" / "business_profile.md"
_PROFILE_COMMENT = re.compile(r"<!--.*?-->[ \t]*\n?", re.DOTALL)   # пометки для людей (например, «демо, данные вымышлены») модели не нужны
_DAY_TITLES = {"mon": "пн", "tue": "вт", "wed": "ср", "thu": "чт", "fri": "пт", "sat": "сб", "sun": "вс"}

# Кэш в оперативной памяти, чтобы не читать диск при каждом сообщении
_CACHED_SERVICES_MARKDOWN: str = ""
_CRM_CACHE: dict = {"mtime": None, "rows": []}

# Поля карточки CRM. Модель получает их ТОЛЬКО после подтверждения личности: до него не передаётся ничего, даже этап дела
# (иначе по чужому номеру телефона можно узнать чужой статус и сам факт, что человек клиент агентства)
PUBLIC_CRM_FIELDS = ("service_name", "current_stage", "next_action_date")
SENSITIVE_CRM_FIELDS = ("client_name", "case_number", "unpaid_balance_pln", "manager_notes")
_TRUE_WORDS = {"да", "yes", "true", "1", "так", "tak", "+", "y", "д"}


# 1. Функция чтения прайс-листа бизнеса и сборки Markdown для промпта ИИ
def load_business_services_markdown(force_reload: bool = False) -> str:
    global _CACHED_SERVICES_MARKDOWN

    # Если база уже загружена в оперативную память и не требуется обновление — отдаём мгновенно
    if _CACHED_SERVICES_MARKDOWN and not force_reload:
        return _CACHED_SERVICES_MARKDOWN

    if not SERVICES_FILE.exists():
        return "База услуг временно недоступна."

    md_lines = ["# ОФИЦИАЛЬНЫЙ ПРАЙС-ЛИСТ И БАЗА ЗНАНИЙ АГЕНТСТВА\n"]

    # utf-8-sig: CSV, сохранённый из Excel, начинается со служебного символа BOM, который иначе ломает имя первой колонки
    with open(SERVICES_FILE, mode="r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        for row in reader:
            md_lines.append(f"## [{row['category']}] {row['service_name']}")
            md_lines.append(f"- **Стоимость:** {row['price_pln']}")
            md_lines.append(f"- **Условия рассрочки:** {row['installments']}")
            md_lines.append(f"- **Сроки выполнения:** {row['timeline']}")
            md_lines.append(f"- **Необходимые документы:** {row['required_documents']}")
            md_lines.append(f"- **Важные нюансы:** {row['important_notes']}\n")

    # Сведения об агентстве идут в том же блоке, что и прайс: так они попадают и в подсказку модели, и в список того, что
    # выходной фильтр разрешает называть (телефон и почта самого агентства не должны вырезаться из ответа)
    profile = load_business_profile()
    if profile:
        md_lines.append(profile)

    _CACHED_SERVICES_MARKDOWN = "\n".join(md_lines)
    return _CACHED_SERVICES_MARKDOWN


def _working_hours_lines() -> list[str]:
    """Рабочие часы строками для подсказки. Берутся из файла часов записи, чтобы в профиле их не дублировать (иначе разойдутся)."""
    from app.booking.hours import load_hours
    from app.config import settings

    hours = load_hours(settings.BOOKING_HOURS_FILE)
    work = [f"{_DAY_TITLES[day]} {span[0]:%H:%M}–{span[1]:%H:%M}" for day, span in hours.weekly.items() if span]
    closed = [_DAY_TITLES[day] for day, span in hours.weekly.items() if not span]
    if hours.public_holidays == "PL":
        closed.append("государственные праздники Польши")
    lines = ["## РАБОЧИЕ ЧАСЫ", f"- Рабочие дни и часы: {', '.join(work) or 'не заданы'}."]
    if hours.breaks:
        lines.append("- Перерыв: " + ", ".join(f"{a:%H:%M}–{b:%H:%M}" for a, b in hours.breaks) + ".")
    if closed:
        lines.append(f"- Выходные: {', '.join(closed)}.")
    lines.append("- Свободное время для записи бери только из блока «СВОБОДНОЕ ВРЕМЯ ДЛЯ ЗАПИСИ», а не из этих часов.")
    return lines


# 1a. Сведения об агентстве: файл data/business_profile.md плюс рабочие часы. Файла нет: блока нет, бот работает по одному прайсу
def load_business_profile() -> str:
    if not PROFILE_FILE.exists():
        return ""
    text = _PROFILE_COMMENT.sub("", PROFILE_FILE.read_text(encoding="utf-8-sig")).strip()
    if not text:
        return ""
    lines = ["# СВЕДЕНИЯ ОБ АГЕНТСТВЕ (адрес, контакты, консультация, как проходит работа, оплата, гарантии, тон)\n", text, ""]
    try:
        lines.extend(_working_hours_lines())
    except Exception:
        pass      # часы не прочитались: блок остаётся без них, время для записи модель всё равно берёт из календаря
    return "\n".join(lines) + "\n"


# 2. Вспомогательная функция очистки номера телефона от пробелов, скобок и тире
# Возвращает последние 9 цифр (стандарт польского номера без кода +48) или "", если цифр меньше 9
def normalize_phone(phone: str | None) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return digits[-9:] if len(digits) >= 9 else ""


# 3. Таблица CRM читается с диска только когда файл изменился (проверка по времени изменения)
def _load_crm_rows() -> list[dict]:
    if not CRM_CLIENTS_FILE.exists():
        return []

    mtime = CRM_CLIENTS_FILE.stat().st_mtime
    if _CRM_CACHE["mtime"] != mtime:
        with open(CRM_CLIENTS_FILE, mode="r", encoding="utf-8-sig", newline="") as file:
            _CRM_CACHE["rows"] = list(csv.DictReader(file))
        _CRM_CACHE["mtime"] = mtime
    return _CRM_CACHE["rows"]


# 3a. Все строки CRM (копия списка): нужны фильтру утечек, который проверяет ответ на данные ЛЮБОГО клиента
def load_crm_rows() -> list[dict]:
    return list(_load_crm_rows())


# 4. Поиск действующего клиента в CRM-таблице бизнеса по номеру телефона
def find_client_in_business_crm(phone: str | None) -> Optional[dict]:
    target_digits = normalize_phone(phone)
    if not target_digits:
        return None

    for row in _load_crm_rows():
        if normalize_phone(row.get("phone")) == target_digits:
            return row
    return None


# 4a. Поиск клиента в CRM по адресу электронной почты (для писем). Совпадение адреса само по себе личность не подтверждает:
# поле «От» легко подделать, поэтому закрытые поля открываются так же, как для Telegram, только после подтверждения владельцем
def find_client_by_email(email: str | None) -> Optional[dict]:
    target = (email or "").strip().lower()
    if not target:
        return None
    for row in _load_crm_rows():
        if (row.get("email") or "").strip().lower() == target:
            return row
    return None


# 4b. Поиск клиента по id его Telegram-аккаунта (необязательная колонка telegram_id в таблице CRM). Владелец вписывает id сам,
# поэтому совпадение сразу подтверждает личность: клиенту не нужно ничего называть
def find_client_by_telegram_id(telegram_id: str | None) -> Optional[dict]:
    target = (telegram_id or "").strip()
    if not target or not target.lstrip("-").isdigit():
        return None
    for row in _load_crm_rows():
        if (row.get("telegram_id") or "").strip() == target:
            return row
    return None


# 4c. Клиент был у агентства ещё до подключения ассистента (необязательная колонка old_client: «да»)
def is_old_client(row: Optional[dict]) -> bool:
    return bool(row) and (row.get("old_client") or "").strip().lower() in _TRUE_WORDS


# 5. Какие поля карточки можно показывать модели.
# Защита на уровне кода: пока личность не подтверждена, в промпт не попадает ни одно поле карточки.
def crm_card_view(card: Optional[dict], verified: bool) -> Optional[dict]:
    if not card or not verified:
        return None
    return {key: card.get(key, "") for key in PUBLIC_CRM_FIELDS + SENSITIVE_CRM_FIELDS}
