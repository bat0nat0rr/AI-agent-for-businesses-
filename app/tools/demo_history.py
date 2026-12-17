"""Выдуманные клиенты с прежней перепиской: проверить, как выглядят темы клиентов, и убедиться, что перенос истории работает.
Все данные вымышленные (номера +48 555 000 1xx, id 9000000001 и выше: таких аккаунтов в Telegram нет), строки в таблице CRM помечены
меткой [ТЕСТ-ИМПОРТ]. Убрать всё одной командой: python -m app.tools.topics_tool seed-demo --remove"""
from datetime import timedelta

from app.core.history_import import TEST_TAG
from app.core.timeutils import now_utc

# (дней назад, часов от начала дня, роль, текст). Роль assistant: ответ бота или менеджера агентства
DEMO_CLIENTS = [
    {
        "uid": "9000000001", "name": "Андрій Коваль", "language": "uk", "phone": "+48555000101",
        "crm": {"service_name": "Карта побыту по работе", "case_number": "SO-V.6151.2201.2026",
                "current_stage": "Документы поданы, ждём вызова на отпечатки пальцев", "next_action_date": "Ориентировочно до 2026-12-05",
                "unpaid_balance_pln": "600 PLN", "manager_notes": "Работодатель: Budimex sp. z o.o.; договор до 31.08.2027"},
        "dialog": [
            (14, 10, "user", "Добрий день! Хочу оформити карту побуту по роботі. Скільки це коштує?"),
            (14, 10, "assistant", "Добрий день! Оформлення карти побуту по роботі коштує 1800 PLN, можна розбити на дві частини. "
                                  "Скажіть, будь ласка, хто ваш роботодавець і до якого числа діє ваша віза?"),
            (14, 11, "user", "Працюю в Budimex, віза до кінця листопада."),
            (14, 11, "assistant", "Дякую. Часу достатньо, але подаватися краще не пізніше ніж за 3 тижні до закінчення візи. "
                                  "Можу записати вас на консультацію зі спеціалістом: четвер, 10:00 або 12:30?"),
            (13, 9, "user", "Четвер 12:30 підійде. Мене звати Андрій."),
            (13, 9, "assistant", "Андрію, записано на четвер, 12:30. Візьміть паспорт, договір з роботодавцем і довідку про зарплату."),
            (8, 15, "user", "Документи подали, дякую. Коли відбитки пальців?"),
            (8, 15, "assistant", "Зазвичай виклик приходить за 2-4 тижні. Як тільки з'явиться дата, ми одразу повідомимо."),
            (4, 12, "user", "А якщо я поїду на тиждень до Львова, це проблема?"),
            (4, 12, "assistant", "Подорож під час розгляду можлива, але краще завчасно домовитися зі спеціалістом: він підкаже, "
                                 "що врахувати. Передаю питання агентству."),
        ],
    },
    {
        "uid": "9000000002", "name": "Katarzyna Nowak", "language": "pl", "phone": "+48555000102",
        "crm": {"service_name": "Подбор квартиры в аренду", "case_number": "—",
                "current_stage": "В поиске: Jeżyce или Łazarz, бюджет до 2800 PLN", "next_action_date": "Показ в пятницу в 16:00",
                "unpaid_balance_pln": "1200 PLN", "manager_notes": "Двое взрослых, кот; нужен договор на год"},
        "dialog": [
            (10, 18, "user", "Dzień dobry, szukam mieszkania do wynajmu w Poznaniu, 2 pokoje, do 2800 zł. Czy mogą Państwo pomóc?"),
            (10, 18, "assistant", "Dzień dobry! Tak, pomagamy w wyszukiwaniu mieszkań. Usługa kosztuje 1200 PLN. "
                                  "Proszę napisać, która dzielnica Panią interesuje i od kiedy potrzebuje Pani mieszkania?"),
            (10, 19, "user", "Jeżyce albo Łazarz, od 1 grudnia. Mamy kota."),
            (10, 19, "assistant", "Dziękuję, uwzględnimy kota przy wyborze ofert. Mogę zapisać Panią na konsultację ze specjalistą: "
                                  "jutro 11:00 lub 13:30?"),
            (9, 8, "user", "Jutro 13:30. Nazywam się Katarzyna."),
            (9, 8, "assistant", "Pani Katarzyno, zapisałam konsultację na jutro, 13:30."),
            (5, 16, "user", "Czy te dwie oferty, które Pani przysłała wcześniej, są jeszcze aktualne? Ta na Jeżycach i ta na Łazarzu."),
            (5, 16, "assistant", "Sprawdzę to u specjalisty i wrócę z odpowiedzią. Pokaz dwóch mieszkań jest zaplanowany na piątek o 16:00."),
        ],
    },
    {
        "uid": "9000000003", "name": "Ольга Смирнова", "language": "ru", "phone": "+48555000103",
        "crm": {"service_name": "Замена водительского удостоверения", "case_number": "KT-II.5430.3310.2026",
                "current_stage": "Запрос в консульство отправлен", "next_action_date": "Ожидание ответа до 2026-11-30",
                "unpaid_balance_pln": "0 PLN (оплачено полностью)", "manager_notes": "Права украинского образца, срок действия до 2027"},
        "dialog": [
            (20, 12, "user", "Здравствуйте, нужно заменить украинские права на польские. Сколько стоит и сколько ждать?"),
            (20, 12, "assistant", "Здравствуйте! Замена водительского удостоверения стоит 900 PLN, срок обычно 2-3 месяца. "
                                  "Скажите, пожалуйста, на каком основании вы сейчас находитесь в Польше?"),
            (20, 13, "user", "Карта побыту по работе, действует до 2027 года."),
            (20, 13, "assistant", "Спасибо, этого достаточно для подачи. Могу записать вас на консультацию: завтра в 10:00 или в 14:30?"),
            (19, 9, "user", "На 14:30. Меня зовут Ольга."),
            (19, 9, "assistant", "Ольга, записала вас на завтра, 14:30. Возьмите паспорт, карту побыту и права."),
            (11, 10, "user", "Документы сдала. Что дальше?"),
            (11, 10, "assistant", "Ужонд отправил запрос в консульство, ответ ожидается до 30 ноября. Как только придёт СМС о готовности, мы вам сообщим."),
            (2, 17, "user", "Как мы договорились по сроку, жду до конца месяца? Или можно быстрее?"),
        ],
    },
]


def demo_rows(client: dict) -> list[dict]:
    """Строки диалога с датами: от now_utc() назад на указанное число дней, в указанный час по UTC."""
    base = now_utc().replace(minute=0, second=0, microsecond=0)
    rows = []
    for index, (days, hour, role, text) in enumerate(client["dialog"]):
        moment = (base - timedelta(days=days)).replace(hour=hour) + timedelta(minutes=2 * index)
        rows.append({"role": role, "content": text, "created_at": moment})
    return rows


def demo_crm_rows() -> list[dict]:
    rows = []
    for client in DEMO_CLIENTS:
        row = {"phone": client["phone"], "client_name": client["name"], "client_type": "физлицо", "old_client": "да",
               "telegram_id": client["uid"], **client["crm"]}
        row["manager_notes"] = f"{TEST_TAG} {row['manager_notes']}"
        rows.append(row)
    return rows
