from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import qq_admin_ui as ui


class GroupModesTests(unittest.TestCase):
    route = "/api/group-modes"
    group_id = "123456"

    def setUp(self):
        data_dir = Path(self.enterContext(TemporaryDirectory()))
        self.modes_path = data_dir / "group_reply_modes.json"
        self.enterContext(patch.object(ui.C, "PLATFORM_MODE", False))
        self.enterContext(patch.object(ui, "ui_token", return_value="group-modes-test-token"))
        self.enterContext(patch.object(ui, "GROUP_MODES_PATH", str(self.modes_path)))
        self.enterContext(patch.object(ui, "REPLY_CONFIG_PATH", str(data_dir / "reply_config.json")))
        self.enterContext(patch.object(ui.UiHandler, "log_message"))
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), ui.UiHandler))
        self.server_port = server.server_port
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()

        def stop_server():
            server.shutdown()
            thread.join()

        self.addCleanup(stop_server)

    def request(self, method, route, body=None):
        conn = HTTPConnection("127.0.0.1", self.server_port, timeout=3)
        self.addCleanup(conn.close)
        conn.request(method, route, body=None if body is None else json.dumps(body), headers={
            "Content-Type": "application/json",
            "X-UI-Token": "group-modes-test-token",
        })
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def save_override(self, override):
        return self.request("POST", self.route, {"chat_id": self.group_id, "override": override})

    def read_modes(self):
        status, response = self.request("GET", self.route)
        self.assertEqual(status, 200)
        return response["modes"]

    def test_inherit_clears_reply_fields_only(self):
        trigger = {
            "reply_mode": "chat",
            "keywords": ["hello"],
            "chat_probability": 0.25,
            "chat_min_interval_sec": 30,
        }
        paused = {"paused": True}
        proactive = {"proactive": False, "proactive_min_interval_sec": 300}
        other = {**paused, **proactive}
        self.modes_path.write_text(json.dumps({
            self.group_id: {**trigger, **other},
            "999999": {"reply_mode": "keyword"},
        }), encoding="utf-8")

        self.assertEqual(self.save_override({"inherit_reply": True}), (200, {"ok": True, "saved": other}))
        self.assertEqual(self.read_modes(), {self.group_id: other, "999999": {"reply_mode": "keyword"}})

    def test_inherit_removes_empty_override_and_rejects_conflicting_fields(self):
        self.assertEqual(self.save_override({"reply_mode": "keyword"})[0], 200)
        self.assertEqual(self.save_override({"inherit_reply": True, "reply_mode": "chat"})[0], 400)
        self.assertEqual(self.read_modes(), {self.group_id: {"reply_mode": "keyword"}})
        self.assertEqual(self.save_override({"inherit_reply": True}), (200, {"ok": True, "saved": {}}))
        self.assertEqual(self.read_modes(), {})

    def test_stale_form_cannot_resume_paused_group(self):
        self.assertEqual(self.save_override({"paused": True})[0], 200)
        status, response = self.request("POST", self.route, {
            "chat_id": self.group_id, "override": {"reply_mode": "chat"}, "preserve_paused": True,
        })
        self.assertEqual(status, 409)
        self.assertFalse(response["ok"])
        self.assertEqual(self.read_modes(), {self.group_id: {"paused": True}})
        self.assertEqual(self.save_override({"reply_mode": "chat"})[0], 200)
        self.assertEqual(self.read_modes(), {self.group_id: {"reply_mode": "chat"}})

    def test_global_reply_fields_round_trip(self):
        trigger = {
            "reply_mode": "chat",
            "keywords": ["hello"],
            "chat_probability": 0.0,
            "chat_min_interval_sec": 0,
        }
        self.assertEqual(self.request("POST", "/api/reply-config", trigger)[0], 200)
        status, config = self.request("GET", "/api/reply-config")
        self.assertEqual(status, 200)
        self.assertEqual({key: config[key] for key in trigger}, trigger)


if __name__ == "__main__":
    unittest.main()
