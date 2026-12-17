import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from telethon.tl import types

from app.channels.telegram.client_router import _attachment_kind, wait_ceiling_sec
from app.config import settings
from app.core.greeting import (
    apply_greeting_policy, client_greeted, greeting_for, needs_greeting, strip_leading_greeting,
)
from app.core.llm_engine import extract_phone_candidate
from app.knowledge.business_data import (
    PUBLIC_CRM_FIELDS, SENSITIVE_CRM_FIELDS, crm_card_view, find_client_in_business_crm,
    load_business_services_markdown, normalize_phone,
)

# 14:00 UTC 31.10.2026 = 15:00 по Варшаве (зимнее время)
NOW = datetime(2026, 10, 31, 14, 0, tzinfo=timezone.utc)


class GreetingTests(unittest.TestCase):
    def test_client_greeting_detected_at_line_start(self):
        for text in ["Добрый день", "Здравствуйте, подскажите", "привет!", "[Голосовое сообщение]: Добрий день",
                     "Dzień dobry", "hi there", "Цена вопроса?\nПривіт", "Witam serdecznie", "Good evening"]:
            self.assertTrue(client_greeted(text), text)

    def test_no_false_positives(self):
        for text in ["hide the file", "Сколько стоит карта?", "передайте привет маме", "Chciałbym zapytać"]:
            self.assertFalse(client_greeted(text), text)

    def test_strip_greeting_with_and_without_name(self):
        self.assertEqual(strip_leading_greeting("Добрый день, Анна! Ваша карта готова."), "Ваша карта готова.")
        self.assertEqual(strip_leading_greeting("Здравствуйте, подскажу по цене."), "Подскажу по цене.")
        self.assertEqual(strip_leading_greeting("Добрый день"), "Добрый день")  # весь ответ — приветствие: не обнуляем

    def test_policy_adds_or_strips(self):
        self.assertEqual(apply_greeting_policy("Цена 100", True, "pl", NOW), "Dzień dobry! Цена 100")
        self.assertEqual(apply_greeting_policy("Dzień dobry! Cena", True, "pl", NOW), "Dzień dobry! Cena")
        self.assertEqual(apply_greeting_policy("Здравствуйте! Цена 100", False, "ru", NOW), "Цена 100")
        self.assertEqual(greeting_for("ru", datetime(2026, 10, 31, 18, 0, tzinfo=timezone.utc)), "Добрый вечер")

    def test_greeting_form_follows_warsaw_time_of_day(self):
        def at(hour_utc):  # зимнее время: Варшава = UTC+1
            return datetime(2026, 11, 1, hour_utc, 0, tzinfo=timezone.utc)

        self.assertEqual(greeting_for("ru", at(23)), "Доброй ночи")     # 00:00 по Варшаве (1 ноября)
        self.assertEqual(greeting_for("ru", at(3)), "Доброй ночи")      # 04:00
        self.assertEqual(greeting_for("ru", at(4)), "Доброе утро")      # 05:00
        self.assertEqual(greeting_for("ru", at(9)), "Доброе утро")      # 10:00: утро длится до 11:00
        self.assertEqual(greeting_for("ru", at(10)), "Добрый день")     # 11:00
        self.assertEqual(greeting_for("ru", at(17)), "Добрый вечер")    # 18:00
        self.assertEqual(greeting_for("uk", at(23)), "Доброї ночі")
        self.assertEqual(greeting_for("pl", at(23)), "Dobry wieczór")
        self.assertEqual(greeting_for("en", at(23)), "Good evening")

    def test_models_wrong_time_of_day_greeting_is_corrected_by_code(self):
        night = datetime(2026, 10, 31, 23, 57, tzinfo=timezone.utc)      # 00:57 по Варшаве
        self.assertEqual(apply_greeting_policy("Добрый день! Стоимость 500 PLN.", True, "ru", night),
                         "Доброй ночи! Стоимость 500 PLN.")
        self.assertEqual(apply_greeting_policy("Добрый день, Анна! Чем помочь?", True, "ru", night),
                         "Доброй ночи, Анна! Чем помочь?")                # имя сохраняется
        self.assertEqual(apply_greeting_policy("Dzień dobry! Cena 500 PLN.", True, "pl", night),
                         "Dobry wieczór! Cena 500 PLN.")
        self.assertEqual(apply_greeting_policy("Good afternoon! Price 500 PLN.", True, "en", night),
                         "Good evening! Price 500 PLN.")
        # нейтральные приветствия от времени суток не зависят и не трогаются
        self.assertEqual(apply_greeting_policy("Здравствуйте! Стоимость 500 PLN.", True, "ru", night),
                         "Здравствуйте! Стоимость 500 PLN.")

    def test_three_greeting_cases(self):
        same_day = datetime(2026, 10, 31, 8, 0, tzinfo=timezone.utc)
        self.assertTrue(needs_greeting(0, None, "x", NOW))                      # самое первое сообщение
        self.assertFalse(needs_greeting(4, same_day, "Сколько стоит?", NOW))    # продолжение в тот же день
        self.assertTrue(needs_greeting(4, same_day, "Привет, ещё вопрос", NOW)) # клиент поздоровался сам

    def test_new_day_is_counted_in_warsaw_time(self):
        # 23:30 UTC = 00:30 Варшава (уже 31.10) -> тот же день, что и NOW
        self.assertFalse(needs_greeting(4, datetime(2026, 10, 30, 23, 30, tzinfo=timezone.utc), "вопрос", NOW))
        # 21:30 UTC = 22:30 Варшава (ещё 30.10) -> другой день
        self.assertTrue(needs_greeting(4, datetime(2026, 10, 30, 21, 30, tzinfo=timezone.utc), "вопрос", NOW))
        # SQLite отдаёт "наивное" время, оно считается UTC
        self.assertTrue(needs_greeting(4, datetime(2026, 10, 30, 21, 30), "вопрос", NOW))


class PhoneAndCrmTests(unittest.TestCase):
    def test_phone_regex_ignores_pesel_and_cards(self):
        self.assertEqual(extract_phone_candidate("мой +48 555 100 200 вот"), "+48 555 100 200")
        self.assertIsNone(extract_phone_candidate("PESEL 44051401458"))
        self.assertIsNone(extract_phone_candidate("карта 4111 1111 1111 1111"))

    def test_normalize_phone(self):
        self.assertEqual(normalize_phone("+48 555-100-200"), "555100200")
        self.assertEqual(normalize_phone("1234"), "")
        self.assertEqual(normalize_phone(None), "")

    def test_crm_card_tiers(self):
        # Тесты опираются на тестовую запись Александра Коваленко (+48555100200) в data/business_crm_clients.csv
        card = find_client_in_business_crm("555 100 200")
        self.assertIsNotNone(card)
        self.assertIsNone(find_client_in_business_crm("123"))
        # Без подтверждения личности модель не получает из карточки ничего, даже этап дела
        self.assertIsNone(crm_card_view(card, verified=False))
        self.assertEqual(set(crm_card_view(card, verified=True)), set(PUBLIC_CRM_FIELDS + SENSITIVE_CRM_FIELDS))

    def test_services_markdown_loads(self):
        self.assertIn("ПРАЙС-ЛИСТ", load_business_services_markdown())


class WaitCeilingTests(unittest.TestCase):
    def test_long_ceiling_needs_four_messages_and_all_gaps_over_a_minute(self):
        self.assertEqual(wait_ceiling_sec([0, 70, 140, 210]), settings.WAIT_CEILING_LONG_SEC)
        self.assertEqual(wait_ceiling_sec([0, 60, 120, 180, 240]), settings.WAIT_CEILING_LONG_SEC)

    def test_short_ceiling_otherwise(self):
        self.assertEqual(wait_ceiling_sec([0, 70, 140]), settings.WAIT_CEILING_SHORT_SEC)        # всего 3
        self.assertEqual(wait_ceiling_sec([0, 70, 80, 210]), settings.WAIT_CEILING_SHORT_SEC)    # один интервал < 60 с
        self.assertEqual(wait_ceiling_sec([0]), settings.WAIT_CEILING_SHORT_SEC)


class AttachmentKindTests(unittest.TestCase):
    BASE = dict(sticker=None, gif=None, photo=None, video=None, video_note=None, audio=None, document=None)

    def test_link_preview_is_not_an_attachment(self):
        media = types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1))
        # Telethon подставляет картинку превью в message.photo/document — это не файл клиента
        message = NS(media=media, **{**self.BASE, "photo": object(), "document": object()})
        self.assertIsNone(_attachment_kind(message))

    def test_real_attachments_and_ignored_media(self):
        self.assertEqual(_attachment_kind(NS(media=object(), **{**self.BASE, "photo": object()})), "фото")
        self.assertEqual(_attachment_kind(NS(media=object(), **{**self.BASE, "document": object()})), "документ")
        self.assertIsNone(_attachment_kind(NS(media=None, **self.BASE)))
        self.assertIsNone(_attachment_kind(NS(media=object(), **{**self.BASE, "sticker": object(), "document": object()})))


if __name__ == "__main__":
    unittest.main()
