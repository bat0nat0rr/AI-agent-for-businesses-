"""Кнопка панели клиента для неавторизованного чата называется «Авторизовать», а не «Привязать к базе»."""
import unittest
from types import SimpleNamespace

from app.channels.telegram.admin_views import panel_keyboard


def _user(**kw):
    base = dict(external_id="123", channel="telegram", pause_until=None, is_bot_paused=False, verified_phone=None,
                phone=None, verification_requested_phone=None, dossier={})
    base.update(kw)
    return SimpleNamespace(**base)


def _labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


class AuthorizeButtonTests(unittest.TestCase):
    def test_unverified_telegram_client_gets_authorize_button(self):
        labels = _labels(panel_keyboard(_user(), None, 0))
        self.assertTrue(any("Авторизовать клиента" in t for t in labels), labels)
        self.assertFalse(any("Привязать" in t for t in labels), labels)

    def test_email_client_has_no_authorize_button(self):
        labels = _labels(panel_keyboard(_user(channel="email", external_id="a@b.pl"), None, 0))
        self.assertFalse(any("Авторизовать" in t for t in labels), labels)


if __name__ == "__main__":
    unittest.main()
