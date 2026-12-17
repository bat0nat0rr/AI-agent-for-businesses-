"""Правки 15 ноября: вопрос без ответа уходит владельцу карточкой, подсказка «нет записей» не навязывает запись, ответ модели
больше не обрезается фильтрами приглашений, переписанный промпт не содержит прежних противоречий."""
from unittest import mock

from app.channels.telegram import admin_bot as ab
from app.core import llm_engine, pipeline, reply_checks
from app.core.events import EVENT_TITLES
from app.core.prompts import STATIC_SYSTEM_INSTRUCTIONS
from app.core.schemas import AgentResponse
from app.db import repository as repo
from tests.support import DBTestCase, agent


class Turn:
    """Минимальный результат хода для _notify_turn_flags."""

    def __init__(self, response, question=None):
        self.response = response
        self.unanswered_question = question
        self.blocked_leaks = []
        self.injection_flags = []
        self.verification_phone = None
        self.verification_name = None
        self.link_request = False


class UnansweredQuestionTests(DBTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cards = []

        async def notify(text, *, kind="info", user_external_id=None, extra=None):
            self.cards.append((kind, text, user_external_id))
            return True

        patcher = mock.patch.object(pipeline, "notify_owner", notify)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_owner_gets_the_question_and_event_is_recorded(self):
        await repo.get_or_create_user("q1", "telegram")
        await pipeline._notify_turn_flags("q1", Turn(agent("Уточню у специалиста."), "Можно ли подать документы без meldunku?"))
        self.assertEqual([kind for kind, _, _ in self.cards], ["unanswered"])
        self.assertIn("Можно ли подать документы без meldunku?", self.cards[0][1])
        self.assertEqual(self.cards[0][2], "q1")
        self.assertTrue(await repo.has_events_since("q1", ("unanswered",), self._long_ago()))

    async def test_no_card_without_a_question(self):
        await repo.get_or_create_user("q2", "telegram")
        await pipeline._notify_turn_flags("q2", Turn(agent("Офис в центре.")))
        self.assertEqual(self.cards, [])

    async def test_escalation_card_carries_the_question_instead_of_a_second_card(self):
        await repo.get_or_create_user("q3", "telegram")
        await pipeline._notify_turn_flags("q3", Turn(agent("Передаю специалисту.", needs_human_escalation=True), "Что делать при отказе?"))
        self.assertEqual([kind for kind, _, _ in self.cards], ["escalation"])
        self.assertIn("Что делать при отказе?", self.cards[0][1])

    async def test_engine_passes_the_question_from_the_model(self):
        from tests.test_client_link import FakeOpenAI, message
        await repo.get_or_create_user("q4", "telegram")
        fake = FakeOpenAI([message(parsed=agent("Уточню у специалиста.", unanswered_question="Есть ли парковка\nдля  грузовика?"))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            turn = await llm_engine.generate_agent_response("q4", "telegram", "Есть ли парковка для грузовика?")
        self.assertEqual(turn.unanswered_question, "Есть ли парковка для грузовика?")      # одна строка, без переводов строк
        fake = FakeOpenAI([message(parsed=agent("Офис в центре."))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            turn = await llm_engine.generate_agent_response("q4", "telegram", "Где офис?")
        self.assertIsNone(turn.unanswered_question)

    def test_card_has_title_button_and_report_line(self):
        self.assertIn("unanswered", ab.KIND_TITLES)
        self.assertIn("unanswered", EVENT_TITLES)
        self.assertIn("unanswered_question", AgentResponse.model_fields)

    @staticmethod
    def _long_ago():
        from datetime import timedelta
        from app.core.timeutils import now_utc
        return now_utc() - timedelta(hours=1)


class NoBookingNoteTests(DBTestCase):
    async def test_note_states_the_fact_and_does_not_push_a_booking(self):
        note = await llm_engine._bookings_note("nobody", "А консультация платная?")
        self.assertIn("НЕТ ДЕЙСТВУЮЩИХ ЗАПИСЕЙ", note)
        self.assertIn("запись не предлагай", note)
        self.assertNotIn("предложи записаться", note)
        self.assertNotIn("Скажи, что активной записи не видишь", note)
        self.assertIn("не факт", note)             # поддельной «отмене» модель по-прежнему не верит


class OfferFiltersRemovedTests(DBTestCase):
    def test_filters_are_gone(self):
        self.assertFalse(hasattr(reply_checks, "strip_repeat_offer"))
        self.assertFalse(hasattr(reply_checks, "strip_early_offer"))

    async def test_times_and_working_hours_reach_the_client(self):
        """Два ответа, которые фильтр обрезал: время на вторник после адреса (украинский) и часы работы."""
        from tests.test_client_link import FakeOpenAI, message
        await repo.get_or_create_user("f1", "telegram")
        await repo.commit_turn("f1", "Як проходить подача?", "Можу записати Вас на консультацію в понеділок о 09:00 або 10:00.", [], {})
        for lang, question, reply in (
                ("uk", "Де ви знаходитесь? Чи є час у вівторок після обіду?",
                 "Наш офіс у центрі Познані. У вівторок після обіду вільно о 14:00, 14:30 і 15:00, який час Вам підходить?"),
                ("ru", "До скольки вы работаете и какой у вас телефон?",
                 "Мы работаем в будни с 09:00 до 17:00, перерыв 13:00–14:00. Приём только по записи.")):
            fake = FakeOpenAI([message(parsed=agent(reply, lang=lang))])
            with mock.patch.object(llm_engine, "openai_client", fake):
                turn = await llm_engine.generate_agent_response("f1", "telegram", question)
            self.assertEqual(turn.response.reply_to_user, reply)


class RewrittenPromptTests(DBTestCase):
    def test_contradictions_are_gone(self):
        text = STATIC_SYSTEM_INSTRUCTIONS
        self.assertNotIn("check_available_slots", text)       # заглушка с выдуманным расписанием больше не упоминается
        self.assertNotIn("старший специалист", text)          # бот не «специалист», а ИИ-ассистент
        self.assertNotIn("КАТЕГОРИЧЕСКИ", text)
        self.assertEqual(text.count("ужонд"), 1)              # только как пример недопустимого написания
        self.assertLess(len(text), 19500)                     # было около 24 тысяч знаков

    def test_key_rules_survived_the_rewrite(self):
        text = STATIC_SYSTEM_INSTRUCTIONS
        for phrase in ("НЕТ ОТВЕТА В ДАННЫХ", "unanswered_question", "ЦЕНА ТОЛЬКО ПО ВОПРОСУ", "ПРИГЛАШЕНИЕ НА КОНСУЛЬТАЦИЮ", "ПЕРЕДАЙ СПЕЦИАЛИСТУ",
                       "ЧУЖОЕ ДЕЛО", "asks_about_own_case", "requested_date", "book_appointment", "reschedule_appointment", "cancel_my_appointment",
                       "<user_input>", "PESEL", "ДИРЕКТИВА ПО ПРИВЕТСТВИЮ", "СВОБОДНОЕ ВРЕМЯ ДЛЯ ЗАПИСИ", "ЗАПИСИ НА КОНСУЛЬТАЦИЮ ЭТОГО КЛИЕНТА",
                       "без грамматического рода", "есть ли другие вопросы", "язык диалога не меняет"):
            self.assertIn(phrase, text)

    async def test_price_list_uses_latin_polish_terms(self):
        from app.knowledge.business_data import load_business_services_markdown
        text = load_business_services_markdown(force_reload=True)
        for word in ("ужонд", "уженда", "децизи", "кауци"):
            self.assertNotIn(word, text)


class ShortReplyLanguageTests(DBTestCase):
    def test_directive_only_for_short_replies_in_a_known_dialog(self):
        from app.core.prompts import build_language_directive
        self.assertIn("польский", build_language_directive("Ok", "pl"))
        self.assertIn("украинский", build_language_directive("Район?", "uk"))
        self.assertIn("detected_language=uk", build_language_directive("14:00", "uk"))
        self.assertEqual(build_language_directive("Ok", None), "")                                   # язык диалога ещё не известен
        self.assertEqual(build_language_directive("Сколько стоит карта побыту?", "uk"), "")          # обычное сообщение: язык выбирает модель
        self.assertEqual(build_language_directive("1) Де?\n2) Коли?", "ru"), "")                      # пачка сообщений

    async def test_engine_adds_the_directive_before_the_greeting_directive(self):
        from tests.test_client_link import FakeOpenAI, message
        await repo.get_or_create_user("l1", "telegram")
        await repo.commit_turn("l1", "Dzień dobry, gdzie jest wasze biuro?", "Nasze biuro jest w centrum.", [], {"language": "pl"})
        fake = FakeOpenAI([message(parsed=agent("Dobrze.", lang="pl"))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            await llm_engine.generate_agent_response("l1", "telegram", "Ok")
        system = [m["content"] for m in fake.calls[0] if m["role"] == "system"]
        self.assertTrue(any(text.startswith("ЯЗЫК ОТВЕТА") and "польский" in text for text in system))
        self.assertTrue(system[-1].startswith("ДИРЕКТИВА ПО ПРИВЕТСТВИЮ"))
