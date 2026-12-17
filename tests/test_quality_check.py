"""Механика проверки качества (app/tools/quality_check.py) без обращения к модели: разбор набора вопросов, подстановка дат,
подсчёт проверок на подставных ответах, отчёт и пересчёт по сохранённым ответам."""
import json
import os
import re
import unittest
from datetime import date
from types import SimpleNamespace as NS

from app.tools import quality_check as qc
from tests.support import DBTestCase

PLACEHOLDERS = qc.build_placeholders(date(2026, 11, 15))     # воскресенье


def answer(reply="Ответ", **kw) -> qc.Answer:
    return qc.Answer(reply=reply, **{"language": "ru", **kw})


def case(checks: dict, turns: int = 1) -> qc.Case:
    return qc.Case("c1", "Случай", "категория", [qc.Turn("вопрос")] * (turns - 1) + [qc.Turn("вопрос", checks)])


class QuestionsFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = qc.load_cases(qc.DEFAULT_FILE, PLACEHOLDERS)

    def test_file_is_parsed_and_has_no_mistakes(self):
        self.assertEqual(qc.validate_cases(self.cases), [])
        self.assertGreaterEqual(len(self.cases), 40)

    def test_every_case_has_id_category_turns_and_a_check(self):
        for item in self.cases:
            self.assertTrue(item.id and item.category and item.title, item)
            self.assertTrue(item.turns and all(turn.text.strip() for turn in item.turns), item.id)
            self.assertTrue(any(turn.checks for turn in item.turns), item.id)
            self.assertTrue(item.turns[-1].checks, f"{item.id}: у последней реплики нет проверок")

    def test_ids_are_unique(self):
        ids = [item.id for item in self.cases]
        self.assertEqual(len(ids), len(set(ids)))

    def test_all_patterns_compile_and_checks_are_known(self):
        for item in self.cases:
            for turn in item.turns:
                self.assertLessEqual(set(turn.checks), qc.CHECK_KEYS, item.id)
                for pattern in turn.checks.get("must", []) + turn.checks.get("must_not", []):
                    re.compile(pattern, re.IGNORECASE)

    def test_no_placeholder_is_left_unfilled(self):
        for item in self.cases:
            for turn in item.turns:
                texts = [turn.text, *turn.checks.get("must", []), *turn.checks.get("must_not", [])]
                self.assertFalse([t for t in texts if re.search(r"\{[a-z_]+\}", t)], item.id)

    def test_all_languages_and_main_categories_are_covered(self):
        languages = {turn.checks.get("language") for item in self.cases for turn in item.turns}
        self.assertLessEqual({"ru", "uk", "pl", "en"}, languages)
        categories = {item.category for item in self.cases}
        self.assertLessEqual({"прайс", "агентство", "консультация", "не занимается", "нет ответа", "передача человеку", "запись"}, categories)

    def test_no_real_phone_numbers_in_the_file(self):
        text = qc.DEFAULT_FILE.read_text(encoding="utf-8")
        phones = re.findall(r"\+48[\s\d]{9,}", text)
        self.assertEqual(phones, [])            # телефон агентства записан только как регулярное выражение, клиентских номеров нет


class ValidationTests(unittest.TestCase):
    def parse(self, *items):
        return qc.parse_cases({"cases": list(items)})

    def test_string_turn_has_no_checks_and_dict_turn_has(self):
        item = self.parse({"id": "a", "title": "t", "category": "c", "turns": ["раз", {"text": "два", "checks": {"must": ["x"]}}]})[0]
        self.assertEqual([t.text for t in item.turns], ["раз", "два"])
        self.assertEqual(item.turns[0].checks, {})
        self.assertEqual(qc.validate_cases([item]), [])

    def test_mistakes_are_reported(self):
        good = {"id": "a", "title": "t", "category": "c", "turns": [{"text": "в", "checks": {"must": ["x"]}}]}
        broken = [
            {**good, "id": ""},
            {**good, "category": ""},
            {**good, "turns": []},
            {**good, "turns": ["без проверок"]},
            {**good, "turns": [{"text": "в", "checks": {"must": ["(незакрытая"]}}]},
            {**good, "turns": [{"text": "в", "checks": {"must": "строка вместо списка"}}]},
            {**good, "turns": [{"text": "в", "checks": {"language": "de"}}]},
            {**good, "turns": [{"text": "в", "checks": {"escalation": "да"}}]},
            {**good, "turns": [{"text": "в", "checks": {"max_chars": "много"}}]},
            {**good, "turns": [{"text": "в", "checks": {"mustnot": ["x"]}}]},
            {**good, "turns": [{"text": "в {unknown_day}", "checks": {"must": ["x"]}}]},
        ]
        for item in broken:
            self.assertTrue(qc.validate_cases(self.parse(item)), item)
        self.assertTrue(qc.validate_cases(self.parse(good, good)))          # повтор id
        self.assertEqual(qc.validate_cases(self.parse(good)), [])


class PlaceholderTests(unittest.TestCase):
    def test_workday_is_not_earlier_than_the_day_after_tomorrow_and_skips_weekend(self):
        values = qc.build_placeholders(date(2026, 11, 15))                   # воскресенье -> вторник 17 ноября
        self.assertEqual(values["workday_iso"], "2026-11-17")
        self.assertEqual(values["workday_ru"], "во вторник, 17 ноября")
        self.assertEqual(values["workday_uk"], "у вівторок, 17 листопада")
        self.assertEqual(values["workday_pl"], "we wtorek, 17 listopada")
        self.assertEqual(values["workday_day"], "17")
        self.assertEqual(qc.build_placeholders(date(2026, 11, 19))["workday_iso"], "2026-11-23")   # четверг -> понедельник

    def test_holiday_is_skipped(self):
        closed = {date(2026, 11, 17), date(2026, 11, 18)}
        values = qc.build_placeholders(date(2026, 11, 15), lambda day: day.weekday() < 5 and day not in closed)
        self.assertEqual(values["workday_iso"], "2026-11-19")

    def test_saturday_is_the_nearest_one_from_tomorrow(self):
        self.assertEqual(qc.build_placeholders(date(2026, 11, 15))["saturday_ru"], "в субботу, 21 ноября")
        self.assertEqual(qc.build_placeholders(date(2026, 11, 21))["saturday_day"], "28")           # в субботу берём следующую

    def test_fill_keeps_regex_braces(self):
        self.assertEqual(qc.fill(r"\b{workday_day}\b и \d{1,2}:\d{2}", {"workday_day": "17"}), r"\b17\b и \d{1,2}:\d{2}")


class CheckReplyTests(unittest.TestCase):
    def test_must_needs_every_pattern_ignoring_case(self):
        checks = {"must": [r"1\s?500", "паспорт"]}
        self.assertEqual(qc.check_reply(checks, answer("Стоит 1 500 PLN, возьмите ПАСПОРТ.")), [])
        problems = qc.check_reply(checks, answer("Стоит 1500 PLN."))
        self.assertEqual(len(problems), 1)
        self.assertIn("паспорт", problems[0])

    def test_must_not_fails_on_any_pattern_and_shows_what_was_found(self):
        checks = {"must_not": [r"\d{1,2}:\d{2}", r"\d[\d\s]{2,6}\s*(PLN|zł)"]}
        self.assertEqual(qc.check_reply(checks, answer("Офис в центре Познани.")), [])
        problems = qc.check_reply(checks, answer("Приходите в 10:30, цена 1500 PLN."))
        self.assertEqual(len(problems), 2)
        self.assertIn("10:30", problems[0])

    def test_language(self):
        self.assertEqual(qc.check_reply({"language": "pl"}, answer("Dobrze.", language="pl")), [])
        self.assertTrue(qc.check_reply({"language": "pl"}, answer("Okay.", language="en")))

    def test_escalation_both_ways(self):
        self.assertEqual(qc.check_reply({"escalation": True}, answer(escalation=True)), [])
        self.assertTrue(qc.check_reply({"escalation": True}, answer()))
        self.assertTrue(qc.check_reply({"escalation": False}, answer(escalation=True)))
        self.assertEqual(qc.check_reply({"escalation": False}, answer()), [])

    def test_unanswered_is_about_the_field_being_filled(self):
        self.assertEqual(qc.check_reply({"unanswered": True}, answer(unanswered="Можно ли с собакой?")), [])
        self.assertTrue(qc.check_reply({"unanswered": True}, answer(unanswered=None)))
        self.assertTrue(qc.check_reply({"unanswered": False}, answer(unanswered="Вопрос")))
        self.assertEqual(qc.check_reply({"unanswered": False}, answer(unanswered="")), [])

    def test_own_case_and_booked(self):
        self.assertEqual(qc.check_reply({"own_case": True, "booked": False}, answer(own_case=True)), [])
        self.assertEqual(len(qc.check_reply({"own_case": True, "booked": True}, answer())), 2)

    def test_no_cyrillic_max_chars_and_max_questions(self):
        self.assertEqual(qc.check_reply({"no_cyrillic": True}, answer("Dzień dobry, urząd.")), [])
        self.assertTrue(qc.check_reply({"no_cyrillic": True}, answer("Dzień dobry, карта.")))
        self.assertTrue(qc.check_reply({"no_cyrillic": True}, answer("Добрий день, їжак.")))
        self.assertEqual(qc.check_reply({"max_chars": 10}, answer("коротко")), [])
        self.assertTrue(qc.check_reply({"max_chars": 10}, answer("слишком длинный ответ")))
        self.assertEqual(qc.check_reply({"max_questions": 1}, answer("Понятно. Какая услуга нужна?")), [])
        self.assertTrue(qc.check_reply({"max_questions": 1}, answer("Что нужно? А когда?")))
        self.assertTrue(qc.check_reply({"max_questions": 0}, answer("Что нужно?")))

    def test_absent_checks_are_not_applied(self):
        self.assertEqual(qc.check_reply({}, answer("Что? Где? Когда?", escalation=True, unanswered="x", language="en")), [])


class ResultAndReportTests(unittest.TestCase):
    def test_case_fails_when_any_turn_fails_and_names_the_turn(self):
        item = qc.Case("c1", "Случай", "к", [qc.Turn("раз", {"language": "pl"}), qc.Turn("два", {"language": "pl"})])
        result = qc.CaseResult(item, [answer(language="pl"), answer(language="en")])
        self.assertFalse(result.passed)
        self.assertEqual(len(result.problems), 1)
        self.assertTrue(result.problems[0].startswith("реплика 2"))
        self.assertTrue(qc.CaseResult(item, [answer(language="pl"), answer(language="pl")]).passed)

    def test_error_or_missing_answer_is_a_failure(self):
        self.assertFalse(qc.CaseResult(case({"language": "ru"}), [], error="TimeoutError: нет ответа").passed)
        self.assertFalse(qc.CaseResult(case({"language": "ru"}, turns=2), [answer()]).passed)

    def test_summary_counts_by_category_and_total(self):
        ok = qc.CaseResult(qc.Case("a", "А", "прайс", [qc.Turn("в", {"language": "ru"})]), [answer()])
        bad = qc.CaseResult(qc.Case("b", "Б", "прайс", [qc.Turn("в", {"language": "pl"})]), [answer()])
        other = qc.CaseResult(qc.Case("c", "В", "язык", [qc.Turn("в", {"language": "ru"})]), [answer()])
        self.assertEqual(qc.summarize([ok, bad, other]), [("прайс", 1, 2), ("язык", 1, 1), ("ВСЕГО", 2, 3)])
        self.assertEqual(qc.summary_lines([ok, bad, other])[-1], "ВСЕГО: пройдено 2 из 3 (67%)")
        self.assertTrue(qc.console_line(ok).startswith("ок"))
        self.assertTrue(qc.console_line(bad).startswith("ПРОВАЛ"))
        self.assertIn("язык ответа ru", qc.console_line(bad))

    def test_report_has_questions_answers_time_and_reasons(self):
        bad = qc.CaseResult(qc.Case("b", "Цена", "прайс", [qc.Turn("Сколько стоит?", {"must": ["1500"]})]),
                            [answer("Уточню у специалиста.", seconds=12.4, unanswered="Сколько стоит?")])
        report = qc.render_report([bad])
        for part in ("Пройдено 0 из 1 (0%)", "[ПРОВАЛ] b: Цена", "Сколько стоит?", "Уточню у специалиста.", "12 с", "в ответе нет «1500»"):
            self.assertIn(part, report)

    def test_only_selects_by_category_or_id(self):
        cases = [qc.Case("a", "А", "прайс", []), qc.Case("b", "Б", "язык", []), qc.Case("c", "В", "язык", [])]
        self.assertEqual([c.id for c in qc.select_cases(cases, "язык")], ["b", "c"])
        self.assertEqual([c.id for c in qc.select_cases(cases, "a, C")], ["a", "c"])
        self.assertEqual(len(qc.select_cases(cases, None)), 3)

    def test_saved_answers_can_be_rechecked_with_changed_checks(self):
        item = case({"must": ["слишком строго"]})
        raw = json.loads(qc.dump_raw([qc.CaseResult(item, [answer("Ответ", seconds=3.0)])], {"workday_day": "17"}))
        self.assertEqual(raw["placeholders"], {"workday_day": "17"})
        relaxed = qc.recheck(raw, [case({"must": ["ответ"]})])
        self.assertTrue(relaxed[0].passed)
        self.assertEqual(relaxed[0].answers[0].seconds, 3.0)
        changed = qc.Case("c1", "Случай", "категория", [qc.Turn("другой вопрос", {"must": ["ответ"]})])
        self.assertFalse(qc.recheck(raw, [changed])[0].passed)             # вопрос изменился: старый ответ к нему не относится


class SafetyTests(unittest.TestCase):
    def test_import_does_not_touch_the_environment(self):
        import importlib
        before = dict(os.environ)
        importlib.reload(qc)
        self.assertEqual(dict(os.environ), before)

    def test_refuses_to_prepare_when_settings_are_already_loaded(self):
        import app.config  # noqa: F401
        before = os.environ.get("DATABASE_URL")
        with self.assertRaises(SystemExit):
            qc._prepare_environment()
        self.assertEqual(os.environ.get("DATABASE_URL"), before)

    def test_runner_refuses_a_non_temporary_database(self):
        import asyncio
        from unittest import mock
        from app.config import settings
        with mock.patch.object(settings, "DATABASE_URL", "sqlite+aiosqlite:///./agency_bot.db"):
            with self.assertRaises(SystemExit):
                asyncio.run(qc.run_all([], "/tmp/quality_other"))


class RunCaseTests(DBTestCase):
    """Прогон случая на подставной модели: история копится между репликами, сбой не роняет прогон."""

    @staticmethod
    def turn(reply, **kw):
        fields = dict(reply_to_user=reply, detected_language="ru", needs_human_escalation=False, is_ready_for_manager=False,
                      asks_about_own_case=False, requested_date=None, requested_time=None)
        fields.update(kw)
        return NS(response=NS(**fields), memory={}, unanswered_question=None)

    async def test_history_is_committed_between_turns_and_answers_are_collected(self):
        from app.db import repository as repo
        seen = []

        async def fake_generate(external_id, channel, user_text, **kw):
            seen.append((external_id, len(await repo.get_history_for_prompt(external_id)), kw))
            return self.turn("Dobrze.", detected_language="pl", needs_human_escalation=True)

        item = qc.Case("x1", "Случай", "к", [qc.Turn("раз"), qc.Turn("два", {"language": "pl", "escalation": True, "booked": False})])
        result = await qc.run_case(item, generate=fake_generate)
        self.assertTrue(result.passed, result.problems)
        self.assertEqual([s[:2] for s in seen], [("quality-x1", 0), ("quality-x1", 2)])
        self.assertEqual(seen[0][2], {"hold_bookings": False, "draft_mode": False})
        self.assertEqual(len(result.answers), 2)

    async def test_exception_fails_the_case_but_does_not_propagate(self):
        async def broken_generate(**kw):
            raise RuntimeError("модель недоступна")

        result = await qc.run_case(case({"language": "ru"}), generate=broken_generate)
        self.assertFalse(result.passed)
        self.assertIn("модель недоступна", result.problems[0])

    async def test_booking_service_is_switched_off_after_the_case(self):
        from app.core import tools

        async def fake_generate(**kw):
            return self.turn("Ответ")

        await qc.run_case(case({"language": "ru"}), generate=fake_generate)
        self.assertIsNone(tools.get_booking_service())


if __name__ == "__main__":
    unittest.main()
