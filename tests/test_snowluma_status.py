import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from qq_protocol_status import snowluma_protocol_status


class SnowLumaStatusTests(unittest.TestCase):
    def test_compose_waits_for_login_when_webui_is_up_without_onebot_listener(self):
        config = {"protocol_backend": "external_ws"}
        daemon = {"ok": True, "ws_error": "refused", "ws_connected": False}
        with patch.dict(os.environ, {"QQBOT_SNOWLUMA_STATUS_HOST": "snowluma"}):
            with patch("qq_protocol_status._snowluma_webui_available", return_value=True) as available:
                self.assertEqual(snowluma_protocol_status(config, daemon), {
                    "backend": "snowluma", "state": "waiting_qq_login",
                })
                self.assertEqual(snowluma_protocol_status(config, {
                    **daemon, "ws_has_logged_in": True,
                })["state"], "protocol_unavailable")
                available.assert_called_with("snowluma", 5099)

            with patch("qq_protocol_status._snowluma_webui_available", return_value=False):
                self.assertEqual(snowluma_protocol_status(config, daemon)["state"], "snowluma_unreachable")

    def test_snowluma_checks_login_identity_and_distinguishes_authentication_failure(self):
        config = {"protocol_backend": "snowluma"}
        with patch("qq_protocol_status._snowluma_webui_available") as available:
            cases = (
                ({}, "stopped"),
                ({"ok": True}, "connecting"),
                ({"ok": True, "ws_connected": True}, "connecting"),
                ({"ok": True, "ws_connected": True, "login": {"user_id": 10001}}, "online"),
                ({"ok": True, "ws_error": "authentication"}, "authentication_error"),
                ({"ok": True, "ws_error": "handshake"}, "protocol_error"),
            )
            for daemon, expected in cases:
                with self.subTest(expected=expected):
                    self.assertEqual(snowluma_protocol_status(config, daemon)["state"], expected)
            available.assert_not_called()

    def test_generic_external_onebot_is_not_treated_as_snowluma(self):
        with patch.dict(os.environ, {"QQBOT_SNOWLUMA_STATUS_HOST": ""}):
            self.assertIsNone(snowluma_protocol_status({"protocol_backend": "external_ws"}, {
                "ok": True, "ws_error": "refused",
            }))


if __name__ == "__main__":
    unittest.main()
