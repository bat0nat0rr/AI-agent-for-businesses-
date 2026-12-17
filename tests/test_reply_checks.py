import unittest

from app.core import reply_checks as rc


class LanguageMixTests(unittest.TestCase):
    def test_polish_sentence_inside_russian_reply_is_flagged(self):          # скриншот: голосовое по-русски, ответ наполовину по-польски
        reply = ("W przypadku karty pobytu po biznesie, będziemy musieli złożyć dokumenty w urzędzie. "
                 "Сроки рассмотрения дела составляют 5-8 месяцев. Подскажите, какой у Вас статус?")
        self.assertIsNotNone(rc.language_mix(reply, "ru"))

    def test_ukrainian_words_in_russian_reply_are_flagged(self):
        self.assertIsNotNone(rc.language_mix("Какой у Вас сейчас статус в Польще и до якого числа діють Ваші документи?", "ru"))

    def test_russian_sentence_in_ukrainian_reply_is_flagged(self):
        reply = "Фото получено, специалист его рассмотрит. Який у Вас зараз статус у Польщі?"
        self.assertIsNotNone(rc.language_mix(reply, "uk"))

    def test_cyrillic_in_polish_reply_is_flagged(self):
        self.assertIsNotNone(rc.language_mix("Dzień dobry. Карта побыту kosztuje 1800 PLN.", "pl"))

    def test_clean_replies_pass(self):
        self.assertIsNone(rc.language_mix("Спасибо. От decyzji urzędu зависит срок. Подскажите, пожалуйста, ваш статус?", "ru"))
        self.assertIsNone(rc.language_mix("Замена прав стоит 650 PLN, нужен перевод (tłumacz przysięgły) и meldunek.", "ru"))
        self.assertIsNone(rc.language_mix("Карта побиту за навчанням коштує 1800 PLN. Який у Вас зараз статус у Польщі?", "uk"))
        self.assertIsNone(rc.language_mix("Dzień dobry. Wymiana prawa jazdy kosztuje 650 PLN. Czy ma Pan dokumenty?", "pl"))
        self.assertIsNone(rc.language_mix("Hello! The price is 650 PLN. Do you have a residence card?", "en"))
        self.assertIsNone(rc.language_mix("Вітаю, Вікторіє! Запис підтверджено.", "uk"))

    def test_ukrainian_sentences_without_ukrainian_letters_pass(self):       # живой тест: лишняя генерация, клиент ждал 32 секунды
        samples = ["Чим можу Вам допомогти?",
                   "За цей час супроводжено понад 1200 справ з оформлення karta pobytu.",
                   "Дякую, фото отримано, менеджер його перегляне.",
                   "Ви вже подавали документи на карту побиту?",
                   "Добре, передаю Ваше запитання менеджеру.",
                   "Чекаю на Ваше фото паспорта.",
                   "Дякую за звернення, гарного дня!",
                   "Ваш запис перенесено на четвер, 14:00.",
                   "Зараз уточню у менеджера та повернуся з точною датою.",
                   "Оплата можлива карткою або переказом на рахунок.",
                   "Так, можемо записати Вас на завтра на десяту ранку.",
                   "Документи можна подати особисто або через представника."]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertNotRegex(sample.lower(), "[іїєґ]")                # иначе пример не проверяет нужную ветку
                self.assertGreaterEqual(len([w for w in rc._WORD.findall(sample) if rc._CYR.search(w)]), 3)
                self.assertIsNone(rc.language_mix(sample, "uk"))

    def test_russian_client_name_in_ukrainian_reply_passes(self):
        self.assertIsNone(rc.language_mix("Дякую, Артём, фото отримано.", "uk"))
        self.assertIsNone(rc.language_mix("Вас записано, Семён Рыбаков.", "uk"))

    def test_russian_sentences_in_ukrainian_reply_are_still_flagged(self):
        for reply in ("Дякую! Подскажите, пожалуйста, какой у Вас сейчас статус в Польше?",
                      "Запись на консультацию подтверждена. Чекаємо на Вас.",
                      "Добрий день! Стоимость услуги 1800 PLN, оплата в два этапа.",
                      "Хорошо, передам менеджеру.",
                      "Записываю Вас на 11:00.",
                      "Вікторіє, фото получено, менеджер посмотрит завтра.",    # украинское имя не делает предложение украинским
                      "Оплата после подачи документов."):
            with self.subTest(reply=reply):
                self.assertIn("русское предложение", rc.language_mix(reply, "uk") or "")

    def test_polish_terms_and_address_inside_cyrillic_reply_pass(self):
        self.assertIsNone(rc.language_mix("Ви працюєте за umowa o pracę чи umowa zlecenie?", "uk"))   # живой тест
        self.assertIsNone(rc.language_mix("Потрібні umowa najmu okazjonalnego, meldunek, załącznik nr 1 та tłumacz przysięgły.", "uk"))
        self.assertIsNone(rc.language_mix("Документы подаются в Wielkopolski Urząd Wojewódzki, потом придёт wezwanie na odciski palców.", "ru"))
        self.assertIsNone(rc.language_mix("Встреча пройдёт по видеосвязи (Google Meet).", "ru"))
        self.assertIsNone(rc.language_mix("Наш офис в центре Познани: ul. Przykładowa 12, lokal 3, второй этаж. "
                                          "От остановки Plac Wielkopolski около пяти минут пешком. Принимаем по записи.", "ru"))
        # адрес отдельными строками: в строке нет ни одного кириллического слова
        self.assertIsNone(rc.language_mix("Адрес:\nDemo Pobyt, ul. Przykładowa 12, lokal 3, 61-000 Poznań, Stare Miasto", "ru"))
        self.assertIsNone(rc.language_mix("Наш офіс у центрі Познані:\nul. Przykładowa 12, lokal 3, 61-000 Poznań\n"
                                          "Район Stare Miasto, зупинка Plac Wielkopolski.", "uk"))

    def test_polish_sentences_in_cyrillic_reply_are_still_flagged(self):
        for lang, reply in (("uk", "Дякую. Proszę przesłać zdjęcie paszportu oraz aktualną umowę najmu."),
                            ("ru", "Спасибо. Możemy umówić spotkanie w naszym biurze jutro o godzinie dziesiątej."),
                            ("uk", "Czy ma Pan już wszystkie potrzebne dokumenty do wniosku?"),
                            ("ru", "Понял Вас.\nNiestety nie możemy przyjąć dokumentów bez tłumaczenia przysięgłego.")):
            with self.subTest(reply=reply):
                self.assertIn("на латинице", rc.language_mix(reply, lang) or "")


class BookingClaimTests(unittest.TestCase):
    def claim(self, reply, booked=False, active=None):
        active = active or set()
        return rc.unbacked_booking_claim(reply, booked, active, bool(active))

    def test_claims_without_a_booking_are_caught(self):                      # скриншоты: «подтверждена» и «успешно оформлена» без записи
        self.assertTrue(self.claim("Запись на консультацию во вторник в 11:00 подтверждена. Пожалуйста, укажите номер телефона для связи."))
        self.assertTrue(self.claim("Запись на консультацию успешно оформлена на 13 ноября 2026 года в 10:00."))
        self.assertTrue(self.claim("Я записал Вас на консультацию."))

    def test_real_booking_this_turn_is_fine(self):
        self.assertFalse(self.claim("Запись на консультацию успешно оформлена на 12 ноября в 10:30.", booked=True))

    def test_statement_about_an_existing_booking_is_fine_if_times_match(self):
        self.assertFalse(self.claim("Запись на консультацию на 12 ноября в 10:30 подтверждена.", active={"10:30"}))
        self.assertTrue(self.claim("Запись на консультацию на 13 ноября в 10:00 подтверждена.", active={"10:30"}))

    def test_replies_that_offer_slots_are_not_claims(self):
        self.assertFalse(self.claim("На понедельник свободны 09:00, 09:30 и 10:00. Какой вариант подходит?"))
        self.assertFalse(self.claim("К сожалению, на понедельник в 15:00 свободных мест нет."))

    def test_polish_and_ukrainian_claims(self):
        self.assertTrue(self.claim("Wizyta została potwierdzona na 10:00."))
        self.assertTrue(self.claim("Запис на консультацію підтверджено на 10:00."))

    def test_safe_replies_exist_for_all_languages(self):
        self.assertEqual(set(rc.SAFE_REPLIES), {"ru", "uk", "pl", "en"})


class ChangeClaimTests(unittest.TestCase):
    def test_move_claim_without_the_tool_is_caught(self):
        from app.core import reply_checks as rc
        self.assertTrue(rc.unbacked_booking_claim("Запись перенесена на понедельник, 16 ноября, в 09:00.", False, {"14:30"}, True))
        self.assertFalse(rc.unbacked_booking_claim("Запись перенесена на понедельник, 16 ноября, в 09:00.", True, {"14:30"}, True))

    def test_cancel_claim_needs_the_tool_while_the_booking_is_active(self):
        from app.core import reply_checks as rc
        self.assertTrue(rc.unbacked_cancel_claim("Запись на 12 ноября в 14:30 отменена.", False, True))
        self.assertFalse(rc.unbacked_cancel_claim("Запись на 12 ноября в 14:30 отменена.", True, True))      # инструмент сработал
        self.assertFalse(rc.unbacked_cancel_claim("Запись была отменена менеджером.", False, False))          # записи уже нет
        self.assertFalse(rc.unbacked_cancel_claim("Ваша запись не отменена.", False, True))
        self.assertFalse(rc.unbacked_cancel_claim("Хотите отменить запись?", False, True))
