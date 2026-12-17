"""Язык чата: фиксируется по первым содержательным сообщениям клиента, разовое сообщение на другом языке его не меняет,
три полных сообщения подряд на другом языке меняют."""
from unittest import mock

from app.core import chat_language as cl
from app.core import llm_engine
from app.core.client_profile import format_facts
from app.core.prompts import build_language_directive, untrusted_dossier
from app.db import repository as repo
from tests.support import DBTestCase, agent
from tests.test_engine import FakeOpenAI, message

LONG_UK = "Добрий день, цікавить карта побиту по роботі"
LONG_RU = "Здравствуйте, сколько стоит карта побыту по работе?"
LONG_PL = "Dzień dobry, ile kosztuje karta pobytu na podstawie pracy?"


def feed(dossier: dict, *turns) -> dict:
    """Применяет ходы (текст клиента, язык ответа) к досье так же, как это делает движок."""
    dossier = dict(dossier)
    for text, lang in turns:
        dossier.update(cl.next_state(dossier, text, lang))
    return dossier


class ChatLanguageStateTests(DBTestCase):
    def test_fixed_after_three_substantive_messages_by_majority(self):
        dossier = feed({}, (LONG_UK, "uk"), (LONG_UK, "uk"))
        self.assertIsNone(cl.chat_language(dossier))                      # двух сообщений мало
        dossier = feed(dossier, (LONG_RU, "ru"))
        self.assertEqual(cl.chat_language(dossier), "uk")                 # два из трёх

    def test_first_greeting_in_another_language_does_not_win(self):
        dossier = feed({}, (LONG_RU, "ru"), (LONG_UK, "uk"), (LONG_UK, "uk"))
        self.assertEqual(cl.chat_language(dossier), "uk")

    def test_three_different_languages_take_the_latest(self):
        self.assertEqual(cl.chat_language(feed({}, (LONG_RU, "ru"), (LONG_UK, "uk"), (LONG_PL, "pl"))), "pl")

    def test_short_replies_voice_and_service_notes_do_not_count(self):
        dossier = feed({}, ("Ок", "en"), ("14:00", "ru"), ("Район?", "ru"), ("[Голосовое сообщение]: dzień dobry, chciałbym zapytać o kartę", "pl"),
                       ("[Клиент прислал фото]: вот мои документы для подачи", "ru"))
        self.assertEqual(dossier, {})
        self.assertFalse(cl.is_substantive("Спасибо!"))
        self.assertTrue(cl.is_substantive(LONG_UK))

    def test_single_message_in_another_language_keeps_the_setting(self):
        dossier = feed({}, (LONG_UK, "uk"), (LONG_UK, "uk"), (LONG_UK, "uk"), (LONG_PL, "pl"))
        self.assertEqual(cl.chat_language(dossier), "uk")
        dossier = feed(dossier, (LONG_PL, "pl"), (LONG_UK, "uk"), (LONG_PL, "pl"), (LONG_PL, "pl"))     # не подряд: установка прежняя
        self.assertEqual(cl.chat_language(dossier), "uk")

    def test_three_full_messages_in_a_row_switch_the_setting(self):
        dossier = feed({}, (LONG_RU, "ru"), (LONG_RU, "ru"), (LONG_RU, "ru"), (LONG_UK, "uk"), (LONG_UK, "uk"))
        self.assertEqual(cl.chat_language(dossier), "ru")
        self.assertEqual(cl.chat_language(feed(dossier, (LONG_UK, "uk"))), "uk")

    def test_unknown_language_and_garbage_in_dossier_are_ignored(self):
        self.assertEqual(cl.next_state({}, LONG_RU, "de"), {})
        self.assertIsNone(cl.chat_language({"chat_language": "de"}))
        self.assertEqual(cl.next_state({"language_log": ["xx", "ru"]}, LONG_RU, "ru")["language_log"], ["ru", "ru"])


class LanguageDirectiveTests(DBTestCase):
    def test_full_message_gets_chat_language_with_one_exception(self):
        text = build_language_directive(LONG_RU, "ru", "uk")
        self.assertTrue(text.startswith("ЯЗЫК ЧАТА"))
        self.assertIn("украинский", text)
        self.assertIn("ЦЕЛИКОМ", text)
        self.assertIn("detected_language=uk", text)

    def test_short_reply_and_voice_always_get_chat_language(self):
        for body in ("Ok", "14:00", "[Голосовое сообщение]: dzień dobry, chciałbym zapytać o kartę pobytu"):
            text = build_language_directive(body, "pl", "uk")
            self.assertTrue(text.startswith("ЯЗЫК ОТВЕТА"), body)
            self.assertIn("украинский", text)
            self.assertNotIn("Исключение", text)

    def test_without_fixed_language_old_behaviour_stays(self):
        self.assertIn("польский", build_language_directive("Ok", "pl"))
        self.assertEqual(build_language_directive(LONG_RU, "pl"), "")
        self.assertEqual(build_language_directive("Ok", None, None), "")

    def test_service_keys_are_hidden_from_the_model_but_owner_sees_the_language(self):
        dossier = {"target_service": "карта побыту", "chat_language": "uk", "language_log": ["uk", "uk", "uk"]}
        shown = untrusted_dossier(dossier)
        self.assertIn("карта побыту", shown)
        self.assertNotIn("chat_language", shown)
        self.assertNotIn("language_log", shown)
        self.assertIn("Язык общения: украинский", format_facts(dossier))


class ChatLanguageEngineTests(DBTestCase):
    async def turn(self, uid, text, lang, reply="Відповідь."):
        fake = FakeOpenAI([message(parsed=agent(reply, lang=lang))])
        with mock.patch.object(llm_engine, "openai_client", fake):
            turn = await llm_engine.generate_agent_response(uid, "telegram", text)
        await repo.commit_turn(uid, text, turn.response.reply_to_user, [], turn.memory)
        return [m["content"] for m in fake.calls[0] if m["role"] == "system"]

    async def test_setting_is_stored_and_used_for_profile_language_and_directive(self):
        await repo.get_or_create_user("c1", "telegram")
        for _ in range(3):
            await self.turn("c1", LONG_UK, "uk")
        user = await repo.get_user("c1")
        self.assertEqual(user.dossier.get("chat_language"), "uk")
        self.assertEqual(user.language, "uk")

        # Разовое полное сообщение по-польски: бот отвечает по-польски, а язык клиента в профиле остаётся украинским
        system = await self.turn("c1", LONG_PL, "pl", reply="Odpowiedź.")
        self.assertTrue(any(text.startswith("ЯЗЫК ЧАТА") and "украинский" in text for text in system))
        user = await repo.get_user("c1")
        self.assertEqual(user.dossier.get("chat_language"), "uk")
        self.assertEqual(user.language, "uk")          # напоминания и расшифровка голосовых пойдут на языке чата

        system = await self.turn("c1", "Ok", "uk")
        self.assertTrue(any(text.startswith("ЯЗЫК ОТВЕТА") and "украинский" in text for text in system))
        self.assertTrue(system[-1].startswith("ДИРЕКТИВА ПО ПРИВЕТСТВИЮ"))

    async def test_three_polish_messages_in_a_row_switch_the_chat(self):
        await repo.get_or_create_user("c2", "telegram")
        for _ in range(3):
            await self.turn("c2", LONG_RU, "ru", reply="Ответ.")
        for _ in range(3):
            await self.turn("c2", LONG_PL, "pl", reply="Odpowiedź.")
        user = await repo.get_user("c2")
        self.assertEqual(user.dossier.get("chat_language"), "pl")
        self.assertEqual(user.language, "pl")

    async def test_before_fixing_profile_language_follows_the_last_reply(self):
        await repo.get_or_create_user("c3", "telegram")
        await self.turn("c3", LONG_PL, "pl", reply="Odpowiedź.")
        user = await repo.get_user("c3")
        self.assertIsNone(user.dossier.get("chat_language"))
        self.assertEqual(user.language, "pl")
