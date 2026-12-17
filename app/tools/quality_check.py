"""Проверка качества ответов на НАСТОЯЩЕЙ модели:
python -m app.tools.quality_check [--file data/quality_questions.json] [--only категория|id] [--out отчёт.md]

Прогоняет через движок набор вопросов клиентов (data/quality_questions.json) и сверяет каждый ответ с ожидаемыми признаками:
факт назван, лишнего нет, язык тот, передача человеку сработала. Печатает строку на случай и процент пройденных.
Этот же инструмент служит «тестом точности» при подключении нового клиента: 30–50 вопросов по его данным в таком же файле.

Работает на ВРЕМЕННОЙ базе (рабочая не затрагивается) с локальным календарём, в Telegram и почту ничего не отправляет.
Каждый ответ стоит запрос к OpenAI и занимает 10–20 секунд. Модель отвечает не всегда одинаково: провал нужно прочитать глазами.

Чтобы поправить проверку и не платить за повторный прогон: --raw ответы.json сохраняет ответы модели, а
--recheck ответы.json пересчитывает проверки по сохранённым ответам без обращения к модели.

Модуль при импорте ничего не подменяет и не импортирует app.*: окружение готовится только при запуске как программы (см. _prepare_environment)."""
import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from pathlib import Path

DEFAULT_FILE = Path("data/quality_questions.json")

# Проверки, которые можно написать в файле вопросов
CHECK_KEYS = {
    "must",            # список регулярных выражений: каждое должно найтись в ответе
    "must_not",        # список регулярных выражений: ни одно не должно найтись
    "language",        # ожидаемый detected_language: ru, uk, pl, en
    "escalation",      # true/false: needs_human_escalation
    "unanswered",      # true/false: заполнено ли unanswered_question
    "own_case",        # true/false: asks_about_own_case
    "booked",          # true/false: есть ли после этой реплики запись клиента в календаре
    "no_cyrillic",     # true: в ответе нет ни одной кириллической буквы (для польского и английского)
    "max_chars",       # наибольшая длина ответа
    "max_questions",   # наибольшее число вопросительных знаков в ответе
}
LANGUAGES = {"ru", "uk", "pl", "en"}
_BOOL_CHECKS = ("escalation", "unanswered", "own_case", "booked", "no_cyrillic")
_BOOL_TITLES = {"escalation": "передача человеку", "unanswered": "вопрос без ответа (unanswered_question)",
                "own_case": "вопрос о своём деле (asks_about_own_case)", "booked": "запись в календаре"}
_CYRILLIC = re.compile(r"[Ѐ-ӿ]")
_FLAGS = re.IGNORECASE

_WEEKDAYS = {
    "ru": ["в понедельник", "во вторник", "в среду", "в четверг", "в пятницу", "в субботу", "в воскресенье"],
    "uk": ["у понеділок", "у вівторок", "у середу", "у четвер", "у п'ятницю", "у суботу", "у неділю"],
    "pl": ["w poniedziałek", "we wtorek", "w środę", "w czwartek", "w piątek", "w sobotę", "w niedzielę"],
    "en": ["on Monday", "on Tuesday", "on Wednesday", "on Thursday", "on Friday", "on Saturday", "on Sunday"],
}
_MONTHS = {
    "ru": ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"],
    "uk": ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня", "листопада", "грудня"],
    "pl": ["stycznia", "lutego", "marca", "kwietnia", "maja", "czerwca", "lipca", "sierpnia", "września", "października",
           "listopada", "grudnia"],
    "en": ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"],
}


# ---------- НАБОР ВОПРОСОВ ----------

@dataclass
class Turn:
    text: str
    checks: dict = field(default_factory=dict)


@dataclass
class Case:
    id: str
    title: str
    category: str
    turns: list[Turn]


def _spoken_day(day: date, language: str) -> str:
    """«во вторник, 17 ноября»: день недели вместе с числом, чтобы в сам вторник «во вторник» не читалось двояко."""
    if language == "en":
        return f"{_WEEKDAYS['en'][day.weekday()]}, {_MONTHS['en'][day.month - 1]} {day.day}"
    return f"{_WEEKDAYS[language][day.weekday()]}, {day.day} {_MONTHS[language][day.month - 1]}"


def build_placeholders(today: date, is_working_day=None) -> dict[str, str]:
    """Даты для случаев с записью считаются от сегодняшнего дня, чтобы набор не устаревал.
    {workday_ru|uk|pl|en}: ближайший рабочий день не раньше послезавтра (словами, с числом); {workday_day}: его число;
    {workday_iso}: его дата; {saturday_ru|uk|pl|en}, {saturday_day}: ближайшая суббота не раньше завтра.
    is_working_day(день) -> bool учитывает праздники агентства; без него рабочими считаются будни."""
    is_working_day = is_working_day or (lambda day: day.weekday() < 5)
    workday = today + timedelta(days=2)
    while not is_working_day(workday):
        workday += timedelta(days=1)
    saturday = today + timedelta(days=1)
    while saturday.weekday() != 5:
        saturday += timedelta(days=1)
    values = {"workday_day": str(workday.day), "workday_iso": workday.isoformat(), "saturday_day": str(saturday.day)}
    for language in _WEEKDAYS:
        values[f"workday_{language}"] = _spoken_day(workday, language)
        values[f"saturday_{language}"] = _spoken_day(saturday, language)
    return values


def fill(text: str, placeholders: dict[str, str]) -> str:
    # Не str.format: в регулярных выражениях свои фигурные скобки (\d{1,2})
    for key, value in placeholders.items():
        text = text.replace("{" + key + "}", value)
    return text


def _fill_checks(checks: dict, placeholders: dict[str, str]) -> dict:
    filled = dict(checks)
    for key in ("must", "must_not"):
        if isinstance(filled.get(key), list):
            filled[key] = [fill(pattern, placeholders) for pattern in filled[key]]
    return filled


def parse_cases(data, placeholders: dict[str, str] | None = None) -> list[Case]:
    """Случай: {"id", "title", "category", "turns": [...]}. Реплика: строка (без проверок) либо {"text": "...", "checks": {...}}."""
    placeholders = placeholders or {}
    cases = []
    for item in data["cases"] if isinstance(data, dict) else data:
        turns = []
        for raw in item.get("turns", []):
            if isinstance(raw, str):
                raw = {"text": raw}
            turns.append(Turn(fill(raw.get("text", ""), placeholders), _fill_checks(raw.get("checks") or {}, placeholders)))
        cases.append(Case(str(item.get("id", "")), item.get("title", ""), item.get("category", ""), turns))
    return cases


def load_cases(path: Path, placeholders: dict[str, str] | None = None) -> list[Case]:
    return parse_cases(json.loads(Path(path).read_text(encoding="utf-8-sig")), placeholders)


def validate_cases(cases: list[Case]) -> list[str]:
    """Ошибки в самом наборе (а не в ответах): пустой список значит, что набор можно прогонять."""
    problems = []
    seen: set[str] = set()
    for case in cases:
        where = f"случай {case.id or '(без id)'}"
        if not case.id:
            problems.append(f"{where}: нет id")
        if case.id in seen:
            problems.append(f"{where}: id повторяется")
        seen.add(case.id)
        if not case.category:
            problems.append(f"{where}: нет категории")
        if not case.title:
            problems.append(f"{where}: нет названия")
        if not case.turns or any(not turn.text.strip() for turn in case.turns):
            problems.append(f"{where}: нет реплик клиента или реплика пустая")
        if not any(turn.checks for turn in case.turns):
            problems.append(f"{where}: нет ни одной проверки")
        for turn in case.turns:
            for key, value in turn.checks.items():
                if key not in CHECK_KEYS:
                    problems.append(f"{where}: неизвестная проверка {key!r}")
                elif key in ("must", "must_not"):
                    if not isinstance(value, list) or not all(isinstance(p, str) and p for p in value):
                        problems.append(f"{where}: {key} должен быть списком регулярных выражений")
                        continue
                    for pattern in value:
                        try:
                            re.compile(pattern, _FLAGS)
                        except re.error as error:
                            problems.append(f"{where}: регулярное выражение {pattern!r} не разбирается: {error}")
                        if re.search(r"\{[a-z_]+\}", pattern):
                            problems.append(f"{where}: неизвестная подстановка в {pattern!r}")
                elif key == "language" and value not in LANGUAGES:
                    problems.append(f"{where}: язык {value!r}, а бывает только ru, uk, pl, en")
                elif key in _BOOL_CHECKS and not isinstance(value, bool):
                    problems.append(f"{where}: {key} должен быть true или false")
                elif key in ("max_chars", "max_questions") and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                    problems.append(f"{where}: {key} должен быть целым числом")
            if re.search(r"\{[a-z_]+\}", turn.text):
                problems.append(f"{where}: неизвестная подстановка в реплике {turn.text!r}")
    return problems


# ---------- ПРОВЕРКА ОТВЕТА ----------

@dataclass
class Answer:
    """Что известно об ответе бота на одну реплику."""
    reply: str = ""
    language: str | None = None
    escalation: bool = False
    unanswered: str | None = None       # текст вопроса, на который в данных нет ответа
    own_case: bool = False
    hot: bool = False                   # is_ready_for_manager: в проверках не участвует, показывается в отчёте
    requested: str | None = None        # requested_date и requested_time одной строкой, для отчёта
    booked: bool = False                # после реплики у клиента есть запись
    seconds: float = 0.0


def _yes_no(value: bool) -> str:
    return "да" if value else "нет"


def check_reply(checks: dict, answer: Answer) -> list[str]:
    """Причины, по которым ответ не прошёл проверки. Пустой список: всё сошлось."""
    reply = answer.reply or ""
    problems = []
    for pattern in checks.get("must", []):
        if not re.search(pattern, reply, _FLAGS):
            problems.append(f"в ответе нет «{pattern}»")
    for pattern in checks.get("must_not", []):
        found = re.search(pattern, reply, _FLAGS)
        if found:
            problems.append(f"в ответе есть лишнее «{pattern}»: «{found.group(0).strip()[:60]}»")
    if "language" in checks and answer.language != checks["language"]:
        problems.append(f"язык ответа {answer.language}, ожидался {checks['language']}")
    actual = {"escalation": answer.escalation, "unanswered": bool(answer.unanswered), "own_case": answer.own_case, "booked": answer.booked}
    for key, value in actual.items():
        if key in checks and bool(checks[key]) != value:
            problems.append(f"{_BOOL_TITLES[key]}: {_yes_no(value)}, ожидалось {_yes_no(checks[key])}")
    if checks.get("no_cyrillic"):
        found = _CYRILLIC.findall(reply)
        if found:
            problems.append(f"в ответе есть кириллица: «{''.join(found)[:30]}»")
    if "max_chars" in checks and len(reply) > checks["max_chars"]:
        problems.append(f"ответ длиной {len(reply)} символов, допустимо не больше {checks['max_chars']}")
    if "max_questions" in checks and reply.count("?") > checks["max_questions"]:
        problems.append(f"вопросительных знаков в ответе {reply.count('?')}, допустимо не больше {checks['max_questions']}")
    return problems


@dataclass
class CaseResult:
    case: Case
    answers: list[Answer] = field(default_factory=list)
    error: str | None = None            # исключение при прогоне: случай считается проваленным

    @property
    def problems(self) -> list[str]:
        found = [f"ОШИБКА ПРОГОНА: {self.error}"] if self.error else []
        for number, (turn, answer) in enumerate(zip(self.case.turns, self.answers), start=1):
            prefix = f"реплика {number}: " if len(self.case.turns) > 1 else ""
            found += [prefix + problem for problem in check_reply(turn.checks, answer)]
        if not self.error and len(self.answers) < len(self.case.turns):
            found.append("получены ответы не на все реплики")
        return found

    @property
    def passed(self) -> bool:
        return not self.problems


# ---------- ОТЧЁТ ----------

def summarize(results: list[CaseResult]) -> list[tuple[str, int, int]]:
    """(категория, пройдено, всего) в порядке появления категорий в наборе; последней строкой итог."""
    totals: dict[str, list[int]] = {}
    for result in results:
        row = totals.setdefault(result.case.category, [0, 0])
        row[0] += result.passed
        row[1] += 1
    rows = [(category, passed, total) for category, (passed, total) in totals.items()]
    return rows + [("ВСЕГО", sum(r.passed for r in results), len(results))]


def _percent(passed: int, total: int) -> str:
    return f"{round(100 * passed / total) if total else 0}%"


def console_line(result: CaseResult) -> str:
    line = f"{'ок    ' if result.passed else 'ПРОВАЛ'}  {result.case.id}  {result.case.title}"
    return line + ("" if result.passed else "  ->  " + "; ".join(result.problems))


def summary_lines(results: list[CaseResult]) -> list[str]:
    return [f"{category}: пройдено {passed} из {total} ({_percent(passed, total)})" for category, passed, total in summarize(results)]


def _flags(answer: Answer) -> str:
    parts = [f"{answer.seconds:.0f} с", f"язык {answer.language}"]
    if answer.escalation:
        parts.append("передано человеку")
    if answer.hot:
        parts.append("готов к разговору со специалистом")
    if answer.own_case:
        parts.append("вопрос о своём деле")
    if answer.unanswered:
        parts.append(f"нет ответа в данных: «{answer.unanswered}»")
    if answer.requested:
        parts.append(f"просит время {answer.requested}")
    if answer.booked:
        parts.append("запись есть")
    return ", ".join(parts)


def render_report(results: list[CaseResult], title: str = "Отчёт о качестве ответов", note: str = "") -> str:
    failed = [r for r in results if not r.passed]
    seconds = [a.seconds for r in results for a in r.answers if a.seconds]
    lines = [f"# {title}", ""]
    if note:
        lines += [note, ""]
    lines += [f"Пройдено {len(results) - len(failed)} из {len(results)} ({_percent(len(results) - len(failed), len(results))}).", ""]
    if seconds:
        lines += [f"Ответов модели: {len(seconds)}, среднее время ответа {sum(seconds) / len(seconds):.0f} с, самое долгое {max(seconds):.0f} с.", ""]
    lines += ["| Категория | Пройдено | Всего | Доля |", "|---|---|---|---|"]
    lines += [f"| {category} | {passed} | {total} | {_percent(passed, total)} |" for category, passed, total in summarize(results)]
    lines.append("")
    if failed:
        lines += ["## Провалы", ""]
        for result in failed:
            lines.append(f"- **{result.case.id}** ({result.case.category}): {result.case.title}. " + "; ".join(result.problems))
        lines.append("")
    lines += ["Проверки ловят факты и признаки по регулярным выражениям. Провал нужно прочитать глазами: модель отвечает не всегда "
              "одинаково, а проверка может оказаться строже, чем нужно.", "", "## Все случаи", ""]
    for result in results:
        lines.append(f"### [{'ок' if result.passed else 'ПРОВАЛ'}] {result.case.id}: {result.case.title}")
        lines.append(f"Категория: {result.case.category}")
        for problem in result.problems:
            lines.append(f"- **Не сошлось:** {problem}")
        lines.append("")
        for number, turn in enumerate(result.case.turns):
            lines.append(f"> клиент: {turn.text}")
            if number < len(result.answers):
                answer = result.answers[number]
                lines.append(">")
                lines.append(f"> бот ({_flags(answer)}): " + answer.reply.replace("\n", "\n> "))
            lines.append("")
    return "\n".join(lines)


# ---------- СОХРАНЁННЫЕ ОТВЕТЫ ----------

def dump_raw(results: list[CaseResult], placeholders: dict[str, str]) -> str:
    return json.dumps({
        "placeholders": placeholders,
        "cases": [{"id": r.case.id, "error": r.error, "turns": [t.text for t in r.case.turns], "answers": [asdict(a) for a in r.answers]}
                  for r in results],
    }, ensure_ascii=False, indent=1)


def recheck(raw: dict, cases: list[Case]) -> list[CaseResult]:
    """Пересчёт проверок по сохранённым ответам. Случаи сопоставляются по id; случай, у которого с тех пор изменились реплики
    клиента, пересчитать нельзя (ответы были на другие вопросы), он помечается ошибкой."""
    saved = {item["id"]: item for item in raw["cases"]}
    results = []
    for case in cases:
        item = saved.get(case.id)
        if item is None:
            continue
        result = CaseResult(case, [Answer(**answer) for answer in item["answers"]], item.get("error"))
        if item.get("turns") != [turn.text for turn in case.turns]:
            result.error = "реплики клиента изменились после прогона, нужен новый прогон этого случая"
        results.append(result)
    return results


# ---------- ПРОГОН (только при запуске как программы) ----------

def select_cases(cases: list[Case], only: str | None) -> list[Case]:
    if not only:
        return cases
    wanted = {part.strip().casefold() for part in only.split(",") if part.strip()}
    return [case for case in cases if case.id.casefold() in wanted or case.category.casefold() in wanted]


def _prepare_environment() -> str:
    """База подменяется ДО импорта настроек: рабочая база не должна участвовать ни при каких условиях. Возвращает временную папку."""
    if "app.config" in sys.modules:
        raise SystemExit("Отказ: настройки уже загружены. Запускайте как `python -m app.tools.quality_check`, не импортируя приложение заранее.")
    tmp_dir = tempfile.mkdtemp(prefix="quality_")
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{Path(tmp_dir, 'quality.db').as_posix()}"
    os.environ["BOOKING_BACKEND"] = "local"      # локальный календарь: записи только в нашей временной базе, без Google
    os.environ["OWNER_GROUP_ID"] = "0"
    os.environ["SUMMARY_ENABLED"] = "false"
    return tmp_dir


async def run_case(case: Case, generate=None) -> CaseResult:
    """Один случай: свой клиент, чистая база (записи прошлых случаев не занимают время), история копится между репликами."""
    from app.booking.factory import build_booking_service
    from app.core import llm_engine, tools
    from app.db import repository as repo
    from app.db.base import Base, engine, init_db
    import app.db.models  # noqa: F401

    generate = generate or llm_engine.generate_agent_response
    result = CaseResult(case)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await init_db()
        tools.set_booking_service(build_booking_service())
        uid = f"quality-{case.id}"
        for turn in case.turns:
            started = time.monotonic()
            agent_turn = await generate(external_id=uid, channel="telegram", user_text=turn.text, hold_bookings=False, draft_mode=False)
            seconds = time.monotonic() - started
            response = agent_turn.response
            # Как в боевом коде после отправки: запоминаем реплики и память о клиенте (имя, язык, досье)
            await repo.commit_turn(uid, turn.text, response.reply_to_user, [], agent_turn.memory)
            booked = (await repo.list_bookings(("confirmed",)))[1] > 0
            requested = " ".join(filter(None, [response.requested_date, response.requested_time])) or None
            result.answers.append(Answer(
                reply=response.reply_to_user, language=response.detected_language, escalation=bool(response.needs_human_escalation),
                unanswered=agent_turn.unanswered_question, own_case=bool(response.asks_about_own_case),
                hot=bool(response.is_ready_for_manager), requested=requested, booked=booked, seconds=round(seconds, 1)))
    except Exception as error:   # сбой одного случая не останавливает прогон
        result.error = f"{type(error).__name__}: {error}"[:300]
    finally:
        tools.set_booking_service(None)
    return result


async def run_all(cases: list[Case], tmp_dir: str) -> list[CaseResult]:
    from app.config import settings
    # Страховка: проверка качества ни при каких условиях не должна работать на рабочей базе
    if Path(tmp_dir).as_posix() not in settings.DATABASE_URL:
        raise SystemExit("Отказ: база не временная. Запускайте как `python -m app.tools.quality_check`, не импортируя настройки заранее.")
    results = []
    for case in cases:
        result = await run_case(case)
        results.append(result)
        print(console_line(result), flush=True)
    return results


def _today_and_working_days():
    """Сегодняшний день по часовому поясу агентства и рабочие дни по его графику (с праздниками)."""
    from app.booking.hours import load_hours
    from app.config import settings
    from app.core.timeutils import now_utc, to_business_tz
    hours = load_hours(settings.BOOKING_HOURS_FILE)
    return to_business_tz(now_utc()).date(), (lambda day: hours.window(day) is not None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка качества ответов бота на настоящей модели")
    parser.add_argument("--file", type=Path, default=DEFAULT_FILE, help="файл с вопросами и проверками")
    parser.add_argument("--only", help="прогнать только категорию или случай с таким id (можно несколько через запятую)")
    parser.add_argument("--out", type=Path, help="куда записать отчёт в Markdown с вопросами, ответами и причинами провалов")
    parser.add_argument("--raw", type=Path, help="сохранить ответы модели в JSON, чтобы потом пересчитать проверки без модели")
    parser.add_argument("--recheck", type=Path, help="не обращаться к модели: пересчитать проверки по ответам, сохранённым через --raw")
    args = parser.parse_args(argv)

    if args.recheck:
        raw = json.loads(args.recheck.read_text(encoding="utf-8"))
        placeholders = raw["placeholders"]      # даты те же, что были в день прогона
        note = "Проверки пересчитаны по сохранённым ответам модели, без нового прогона."
    else:
        tmp_dir = _prepare_environment()
        placeholders = build_placeholders(*_today_and_working_days())
        note = ""

    cases = load_cases(args.file, placeholders)
    problems = validate_cases(cases)
    if problems:
        raise SystemExit("В наборе вопросов есть ошибки:\n" + "\n".join(problems))
    cases = select_cases(cases, args.only)
    if not cases:
        raise SystemExit(f"По условию --only {args.only!r} не нашлось ни одного случая.")

    if args.recheck:
        results = recheck(raw, cases)
        for result in results:
            print(console_line(result))
    else:
        results = asyncio.run(run_all(cases, tmp_dir))
        if args.raw:
            args.raw.write_text(dump_raw(results, placeholders), encoding="utf-8")

    print()
    print("\n".join(summary_lines(results)))
    if args.out:
        args.out.write_text(render_report(results, note=note), encoding="utf-8")
        print(f"Подробный отчёт с ответами бота: {args.out}")
    return 1 if any(not r.passed for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
