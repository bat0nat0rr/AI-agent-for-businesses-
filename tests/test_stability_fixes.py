"""Праздники считаются кодом, шаги фоновой проверки не зависят друг от друга, голосовое не теряется при остановке
во время расшифровки, карточки приходят нескольким админам."""
from datetime import date
from types import SimpleNamespace as NS
from unittest import mock

from app.booking.hours import easter_sunday, parse_hours, polish_holidays
from app.channels.telegram import admin_bot, admins, maintenance
from app.config import settings
from app.core import pipeline
from app.core.timeutils import now_utc
from app.db import repository as repo
from tests.test_engine import FakeOpenAI, function_call, message
from tests.test_pipeline import FakeAdapter, PipelineTestBase


class HolidayTests(PipelineTestBase):
    def test_polish_public_holidays_are_computed_for_any_year(self):
        self.assertEqual(easter_sunday(2026), date(2026, 4, 5))
        self.assertEqual(easter_sunday(2027), date(2027, 3, 28))
        year = polish_holidays(2027)
        for day in (date(2027, 1, 1), date(2027, 1, 6), date(2027, 3, 29), date(2027, 5, 3), date(2027, 5, 27),
                    date(2027, 8, 15), date(2027, 11, 11), date(2027, 12, 24), date(2027, 12, 26)):
            self.assertIn(day, year)
        self.assertEqual(len(year), 14)
        self.assertNotIn(date(2024, 12, 24), polish_holidays(2024))      # 24 декабря нерабочий только с 2025 года

    def test_hours_file_closes_holidays_without_listing_them(self):
        hours = parse_hours({})                                           # по умолчанию календарь Польши
        self.assertIsNone(hours.window(date(2027, 3, 29)))                # пасхальный понедельник
        self.assertIsNone(hours.window(date(2028, 11, 1)))                # среда, День всех святых
        self.assertIsNotNone(hours.window(date(2027, 3, 30)))             # обычный вторник
        self.assertIsNone(hours.window(date(2027, 4, 3)))                 # суббота остаётся выходным

    def test_agency_days_off_and_working_holidays(self):
        hours = parse_hours({"holidays": ["2027-03-30"], "working_days": ["2027-03-29"]})
        self.assertIsNone(hours.window(date(2027, 3, 30)))                # свой выходной агентства
        self.assertIsNotNone(hours.window(date(2027, 3, 29)))             # агентство работает в праздник
        self.assertIsNotNone(parse_hours({"public_holidays": ""}).window(date(2027, 3, 29)))
        with self.assertRaises(ValueError):
            parse_hours({"public_holidays": "XX"})


class MaintenanceStepTests(PipelineTestBase):
    async def test_failed_step_does_not_cancel_the_rest(self):
        ran: list[str] = []

        async def broken():
            raise RuntimeError("Telegram недоступен")

        async def later_step():
            ran.append("later")

        async def kick(uid):
            return False

        with mock.patch.object(maintenance, "send_pause_reminders", broken), \
                mock.patch.object(maintenance, "_backup", later_step), \
                mock.patch.object(maintenance, "EXTRA_STEPS", [("свой шаг", later_step)]):
            failed = await maintenance.maintenance_tick(kick)
        self.assertEqual(failed, ["напоминания о конце пауз"])
        self.assertEqual(ran, ["later", "later"])


class VoiceIsSavedFirstTests(PipelineTestBase):
    async def test_message_survives_a_stop_during_transcription(self):
        adapter = FakeAdapter()

        async def crash():
            raise RuntimeError("бот остановлен посреди расшифровки")

        with self.assertRaises(RuntimeError):
            await pipeline.accept_incoming(adapter, uid="v1", chat_ref="c1", message_id="m1", received_at=now_utc(),
                                           extract_text=crash, slow_extract=True)
        self.assertEqual((await repo.get_inbox_message("v1", "m1")).status, "extracting")     # сообщение уже в базе

        await pipeline.recover_pending_inbox(adapter)                    # бот запустился снова
        await self.settle("v1")
        self.assertEqual(len(adapter.sent), 1)
        self.assertIn("прослушать не удалось", self.generated[0][2])   # бот попросит написать текстом, клиент не забыт

    async def test_transcribed_voice_is_answered_as_usual(self):
        adapter = FakeAdapter()

        async def transcribe():
            return "[Голосовое сообщение]: сколько стоит карта"

        await pipeline.accept_incoming(adapter, uid="v2", chat_ref="c2", message_id="m1", received_at=now_utc(),
                                       extract_text=transcribe, slow_extract=True)
        await self.settle("v2")
        self.assertEqual(self.generated, [("v2", "whatsapp", "[Голосовое сообщение]: сколько стоит карта")])
        self.assertEqual((await repo.get_inbox_message("v2", "m1")).status, "processed")


class SeveralAdminsTests(PipelineTestBase):
    def setUp(self):
        for name, value in (("ADMIN_TELEGRAM_ID", 111), ("ADMIN_TELEGRAM_IDS", "222; 333, 111, мусор")):
            patcher = mock.patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_admin_list_and_message_refs(self):
        self.assertEqual(admins.admin_ids(), [111, 222, 333])
        self.assertTrue(admin_bot.is_admin(333))
        self.assertFalse(admin_bot.is_admin(444))
        self.assertEqual(admins.make_ref(111, 50), 50)                    # у главного админа номер прежний
        second = admins.make_ref(222, 50)
        self.assertNotEqual(second, 50)                                   # одинаковые номера в разных чатах не путаются
        self.assertEqual(admins.split_ref(second), (222, 50))
        self.assertEqual(admins.split_ref(50), (111, 50))

    async def test_card_goes_to_every_admin_and_survives_one_failure(self):
        sent: list[int] = []

        async def send_message(chat_id, text, **kw):
            if chat_id == 222:
                raise RuntimeError("этот админ не нажал Start")
            sent.append(chat_id)
            return NS(message_id=len(sent))

        bot = NS(send_message=send_message)
        await admin_bot.deliver_card(bot, "текст", "info", None, None)
        self.assertEqual(sent, [111, 333])

        async def nobody(chat_id, text, **kw):
            raise RuntimeError("нет сети")

        with self.assertRaises(RuntimeError):
            await admin_bot.deliver_card(NS(send_message=nobody), "текст", "info", None, None)


class ModelParamsTests(PipelineTestBase):
    def test_reasoning_models_get_effort_not_temperature(self):
        from app.core.llm_engine import model_params
        mini = model_params("gpt-5-mini", 0.1, 900)
        self.assertNotIn("temperature", mini)
        self.assertNotIn("max_tokens", mini)
        self.assertEqual(mini["reasoning_effort"], settings.OPENAI_REASONING_EFFORT)
        self.assertGreater(mini["max_completion_tokens"], 900)           # в предел входят токены рассуждения
        old = model_params("gpt-4o-mini", 0.1, 900)
        self.assertEqual(old, {"temperature": 0.1, "max_tokens": 900})
        self.assertEqual(model_params("gpt-4o-mini", 0.3), {"temperature": 0.3})
        for name in ("gpt-6-luna", "gpt-6.1-terra"):
            self.assertEqual(model_params(name, 0.3), {"reasoning_effort": settings.OPENAI_REASONING_EFFORT})

    def test_responses_calls_are_never_stored_and_reasoning_models_get_no_temperature(self):
        from app.core.llm_engine import response_params
        self.assertEqual(response_params("gpt-6-luna", 0.1),
                         {"store": False, "reasoning": {"effort": settings.OPENAI_REASONING_EFFORT},
                          "include": ["reasoning.encrypted_content"]})
        self.assertEqual(response_params("gpt-4o-mini", 0.1), {"store": False, "temperature": 0.1})


class OwnerCardAndWordingTests(PipelineTestBase):
    def test_owner_reason_drops_technical_sentences(self):
        from app.core.notifications import owner_reason
        raw = ("Клиент заявил срочность. По правилам при срочных случаях необходимо сразу передать вопрос специалисту. "
               "Установить needs_human_escalation=true.")
        cleaned = owner_reason(raw)
        self.assertNotIn("needs_human_escalation", cleaned)
        self.assertNotIn("Установить", cleaned)
        self.assertIn("Клиент заявил срочность", cleaned)
        self.assertTrue(owner_reason("Установить needs_human_escalation=true."))        # пустой остаток заменяется общей фразой
        self.assertTrue(owner_reason(None))

    def test_single_russian_word_in_polish_or_english_reply_is_a_language_mix(self):
        from app.core import reply_checks as rc
        self.assertTrue(rc.language_mix("Jeśli potrzebuje Pan umówić konsultację, могу zaproponować terminy.", "pl"))
        self.assertTrue(rc.language_mix("I can help, могу check the price.", "en"))
        self.assertIsNone(rc.language_mix("Dzień dobry, Глеб. Ile to kosztuje?", "pl"))     # имя клиента кириллицей допустимо
        self.assertIsNone(rc.language_mix("Хорошо, Вас записали на 10:00.", "ru"))

    async def test_download_is_retried_after_a_network_failure(self):
        from app.core.voice import fetch_with_retries
        calls = []

        async def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise TimeoutError("Telegram недоступен")
            return b"audio"

        with mock.patch("app.core.voice.asyncio.sleep", mock.AsyncMock()):
            self.assertEqual(await fetch_with_retries(flaky), b"audio")
            self.assertEqual(len(calls), 3)

            async def dead():
                raise TimeoutError("нет сети")

            with self.assertRaises(TimeoutError):
                await fetch_with_retries(dead)


class BrokenStructuredAnswerTests(PipelineTestBase):
    async def test_broken_model_answer_is_retried_before_failing(self):
        from app.core import llm_engine
        from app.core.schemas import AgentResponse
        good = llm_engine.AgentResponse.model_construct(reply_to_user="ок")
        replies = [message(refusal="мусор"), message(parsed=good)]

        async def parse(**kw):
            return replies.pop(0)

        client = NS(responses=NS(parse=parse))
        with mock.patch.object(llm_engine, "openai_client", client):
            result = await llm_engine._run_model([{"role": "user", "content": "x"}])
        self.assertEqual(result.reply_to_user, "ок")

        async def always_broken(**kw):
            return message(refusal="мусор")

        client = NS(responses=NS(parse=always_broken))
        with mock.patch.object(llm_engine, "openai_client", client), self.assertRaisesRegex(RuntimeError, "мусор"):
            await llm_engine._run_model([{"role": "user", "content": "x"}])

    async def test_cut_off_answer_that_does_not_parse_is_retried(self):
        from app.core import llm_engine
        good = llm_engine.AgentResponse.model_construct(reply_to_user="ок")
        attempts = []

        async def parse(**kw):
            attempts.append(1)
            if len(attempts) == 1:
                llm_engine.AgentResponse.model_validate_json('{"reply_to_user": "обор')   # так падает разбор в SDK
            return message(parsed=good)

        with mock.patch.object(llm_engine, "openai_client", NS(responses=NS(parse=parse))):
            result = await llm_engine._run_model([{"role": "user", "content": "x"}])
        self.assertEqual((result.reply_to_user, len(attempts)), ("ок", 2))


class ResponsesToolLoopTests(PipelineTestBase):
    async def test_reasoning_and_call_are_sent_back_with_the_tool_result_and_nothing_is_stored(self):
        from app.core import llm_engine
        good = llm_engine.AgentResponse.model_construct(reply_to_user="ок")
        fake = FakeOpenAI([message(reasoning=True, tool_calls=[function_call("c7", "check_available_slots",
                                                                             '{"day_of_week": "вторник"}')]),
                           message(parsed=good)])
        log: list = []
        with mock.patch.object(llm_engine, "openai_client", fake), mock.patch.object(settings, "OPENAI_MODEL", "gpt-6-luna"):
            await llm_engine._run_model([{"role": "user", "content": "x"}], tool_log=log)
        second = fake.calls[1]
        self.assertEqual([item.get("type") for item in second[1:]], ["reasoning", "function_call", "function_call_output"])
        self.assertEqual(second[1]["encrypted_content"], "enc")
        self.assertEqual(second[3]["call_id"], "c7")
        self.assertIs(fake.last_kwargs["store"], False)
        self.assertNotIn("temperature", fake.last_kwargs)
        self.assertEqual(fake.last_kwargs["tools"][0]["name"], "check_available_slots")
        self.assertIs(fake.last_kwargs["tools"][0]["strict"], True)
        self.assertEqual(log[0]["name"], "check_available_slots")

    async def test_tools_are_switched_off_on_the_last_round(self):
        from app.core import llm_engine
        call = function_call("c1", "check_available_slots", '{"day_of_week": "вторник"}')
        fake = FakeOpenAI([message(tool_calls=[call]) for _ in range(llm_engine.MAX_TOOL_ROUNDS + 1)])
        with mock.patch.object(llm_engine, "openai_client", fake), self.assertRaises(RuntimeError):
            await llm_engine._run_model([{"role": "user", "content": "x"}])
        self.assertNotIn("tools", fake.last_kwargs)


class MixedScriptWordTests(PipelineTestBase):
    def test_lookalike_latin_letter_in_russian_word_is_fixed(self):
        from app.core.llm_engine import fix_mixed_script
        self.assertEqual(fix_mixed_script("после положительной dецизии"), "после положительной децизии")
        self.assertEqual(fix_mixed_script("Карта pobyту"), "Карта побыту")

    def test_foreign_words_are_untouched(self):
        from app.core.llm_engine import fix_mixed_script
        text = "Załącznik nr 1 от ZUS и umowa zlecenie, Google Диск"
        self.assertEqual(fix_mixed_script(text), text)


