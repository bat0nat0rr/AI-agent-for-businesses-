"""Сведения об агентстве (data/business_profile.md): попадают в подсказку модели вместе с прайсом и не вырезаются выходным фильтром."""
import csv
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.core.output_guard import screen_reply
from app.core.prompts import STATIC_SYSTEM_INSTRUCTIONS, build_system_prompt
from app.knowledge import business_data
from app.knowledge.business_data import SERVICES_FILE, load_business_profile, load_business_services_markdown


class BusinessProfileTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(load_business_services_markdown, True)     # после подмен вернуть в кэш настоящие данные

    def test_profile_is_part_of_services_block(self):
        text = load_business_services_markdown(force_reload=True)
        self.assertIn("ПРАЙС-ЛИСТ", text)
        self.assertIn("СВЕДЕНИЯ ОБ АГЕНТСТВЕ", text)
        self.assertLess(text.index("ПРАЙС-ЛИСТ"), text.index("СВЕДЕНИЯ ОБ АГЕНТСТВЕ"))
        for section in ("АДРЕС И КАК ДОБРАТЬСЯ", "КОНСУЛЬТАЦИЯ", "ГАРАНТИИ", "ЧЕМ АГЕНТСТВО НЕ ЗАНИМАЕТСЯ", "ТОН ОБЩЕНИЯ", "РАБОЧИЕ ЧАСЫ"):
            self.assertIn(section, text)

    def test_notes_for_people_do_not_reach_the_model(self):
        text = load_business_profile()
        self.assertNotIn("<!--", text)
        self.assertNotIn("вымышлены", text)

    def test_working_hours_come_from_hours_file(self):
        text = load_business_profile()
        self.assertIn("пн 09:00–17:00", text)
        self.assertIn("Перерыв: 13:00–14:00", text)
        self.assertIn("государственные праздники Польши", text)

    def test_profile_reaches_system_prompt(self):
        prompt = build_system_prompt(load_business_services_markdown(force_reload=True), None, None, {}, "", "сейчас")
        self.assertIn("ul. Przykładowa 12", prompt)
        self.assertIn("«СВЕДЕНИЯ ОБ АГЕНТСТВЕ»", STATIC_SYSTEM_INSTRUCTIONS)

    def test_agency_contacts_survive_output_filter(self):
        allowed = load_business_services_markdown(force_reload=True)
        reply = "Телефон офиса: +48 610 000 000. Почта: kontakt@demo-pobyt.example."
        self.assertEqual(screen_reply(reply, "ru", allowed), (reply, []))

    def test_foreign_phone_is_still_removed(self):
        allowed = load_business_services_markdown(force_reload=True)
        cleaned, labels = screen_reply("Позвоните по номеру +48 559 222 333.", "ru", allowed)
        self.assertNotIn("511", cleaned)
        self.assertEqual(labels, ["чужой номер телефона"])

    def test_missing_profile_leaves_price_list_only(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(business_data, "PROFILE_FILE", Path(folder) / "нет.md"):
            self.assertEqual(load_business_profile(), "")
            text = load_business_services_markdown(force_reload=True)
        self.assertIn("ПРАЙС-ЛИСТ", text)
        self.assertNotIn("СВЕДЕНИЯ ОБ АГЕНТСТВЕ", text)

    def test_unreadable_hours_do_not_drop_profile(self):
        with mock.patch("app.booking.hours.load_hours", side_effect=ValueError("битый файл")):
            text = load_business_profile()
        self.assertIn("АДРЕС И КАК ДОБРАТЬСЯ", text)
        self.assertNotIn("РАБОЧИЕ ЧАСЫ", text)


class ServicesFileTests(unittest.TestCase):
    def test_every_row_has_exactly_the_header_columns(self):
        """Запятая без кавычек в последнем поле молча обрезала примечание (так терялся конец строки про кауцию)."""
        with open(SERVICES_FILE, encoding="utf-8-sig", newline="") as file:
            rows = list(csv.DictReader(file))
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn(None, row, f"лишние поля в строке «{row['service_name']}»: {row.get(None)}")
            self.assertTrue(all(value is not None for value in row.values()), f"не хватает полей в строке «{row['service_name']}»")
        self.assertIn("залог", rows[-1]["important_notes"])


if __name__ == "__main__":
    unittest.main()
