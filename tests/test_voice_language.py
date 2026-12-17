from types import SimpleNamespace as NS
from unittest import mock

from app.core import voice
from app.db import repository as repo
from tests.support import DBTestCase


class DialogueLanguageTests(DBTestCase):
    async def test_new_client_gets_no_hint_but_a_known_dialogue_does(self):
        await repo.get_or_create_user("u1", "telegram")
        self.assertIsNone(await voice.dialogue_language("u1"))                    # по умолчанию в базе «ru», но клиент ещё не писал
        await repo.add_message("u1", "user", "Привет")
        await repo.update_user_memory("u1", language="uk")
        self.assertEqual(await voice.dialogue_language("u1"), "uk")
        await repo.update_user_memory("u1", language="de")
        self.assertIsNone(await voice.dialogue_language("u1"))                    # язык, которого нет у Whisper-подсказки, не передаём
        self.assertIsNone(await voice.dialogue_language("nobody"))

    async def test_language_is_passed_to_whisper_only_when_known(self):
        calls = []

        async def create(**kwargs):
            calls.append(kwargs)
            return NS(text="текст")

        client = NS(audio=NS(transcriptions=NS(create=create)))
        with mock.patch.object(voice, "openai_client", client):
            await voice.transcribe_audio_bytes(b"x", language="ru")
            await voice.transcribe_audio_bytes(b"x")
            await voice.transcribe_audio_bytes(b"x", language="xx")
        self.assertEqual(calls[0]["language"], "ru")
        self.assertNotIn("language", calls[1])
        self.assertNotIn("language", calls[2])


class VoiceModelFallbackTests(DBTestCase):
    async def test_fallback_model_is_used_when_the_main_one_rejects_the_request(self):
        import httpx
        from openai import BadRequestError
        models = []

        async def create(**kwargs):
            models.append(kwargs["model"])
            if kwargs["model"] == voice.settings.VOICE_MODEL:
                request = httpx.Request("POST", "https://api.openai.com/v1/audio/transcriptions")
                raise BadRequestError("prompt is not supported", response=httpx.Response(400, request=request), body=None)
            return NS(text="текст")

        client = NS(audio=NS(transcriptions=NS(create=create)))
        with mock.patch.object(voice, "openai_client", client):
            self.assertEqual(await voice.transcribe_audio_bytes(b"x"), "текст")
        self.assertEqual(models, [voice.settings.VOICE_MODEL, voice.settings.VOICE_FALLBACK_MODEL])
