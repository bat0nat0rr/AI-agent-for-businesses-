import unittest

from app.core.prompts import STATIC_SYSTEM_INSTRUCTIONS, build_greeting_directive


class AiIdentityTests(unittest.TestCase):
    def test_prompt_forbids_claiming_to_be_human_and_requires_honest_answer(self):
        text = STATIC_SYSTEM_INSTRUCTIONS
        self.assertIn("ИИ-ассистент", text)
        self.assertIn("Никогда не называй себя человеком", text)
        self.assertNotIn("живой менеджер так не делает", text)

    def test_assistant_mode_adds_intro_only_with_greeting(self):
        with_intro = build_greeting_directive(True, None, None, "assistant")
        self.assertIn("представься", with_intro)
        self.assertIn("ИИ-ассистент", with_intro)
        self.assertNotIn("представься", build_greeting_directive(False, None, None, "assistant"))

    def test_neutral_mode_has_no_intro(self):
        self.assertNotIn("представься", build_greeting_directive(True, None, None, "neutral"))
        self.assertNotIn("представься", build_greeting_directive(True, None))


if __name__ == "__main__":
    unittest.main()
