import unittest
from unittest.mock import MagicMock, patch

from app.core.heartbeat import ping_external


class ExternalPingTests(unittest.TestCase):
    def test_without_url_nothing_is_sent(self):
        with patch("requests.get") as get:
            self.assertFalse(ping_external(""))
            get.assert_not_called()

    def test_sends_get_and_returns_true(self):
        response = MagicMock()
        with patch("requests.get", return_value=response) as get:
            self.assertTrue(ping_external("https://hc-ping.example/abc"))
            get.assert_called_once()
            response.raise_for_status.assert_called_once()

    def test_failure_is_swallowed_and_url_not_logged(self):
        with patch("requests.get", side_effect=OSError("secret-url-part")):
            with self.assertLogs("app.core.heartbeat", level="WARNING") as logs:
                self.assertFalse(ping_external("https://hc-ping.example/secret-key"))
        joined = "\n".join(logs.output)
        self.assertNotIn("secret-key", joined)
        self.assertNotIn("secret-url-part", joined)


if __name__ == "__main__":
    unittest.main()
