"""OneBot transport regressions and controller contracts without a real QQ account."""

import base64
import hashlib
import http.client
import json
import os
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import patch

import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from qq_daemon import Daemon, ONEBOT_MEDIA_LIMIT, WSClient
from runtime import client
from runtime.controller import (BACKEND_LABEL, Controller, DockerError, Handler,
                                RuntimeErrorResponse, Server)


class FakeEngine:
    id = "b" * 64

    def __init__(self):
        self.container = None
        self.volumes = {}
        self.calls = []
        self.spec = None

    def request(self, method, path, payload=None, raw=False):
        self.calls.append((method, path))
        if method == "GET" and path.endswith("/json"):
            if not self.container:
                raise DockerError(404)
            return self.container
        if method == "GET" and path.startswith("/volumes/"):
            try:
                return self.volumes[path.split("/")[-1]]
            except KeyError:
                raise DockerError(404) from None
        if path == "/volumes/create":
            volume = {**payload, "Driver": "local", "Options": None}
            self.volumes[volume["Name"]] = volume
            return volume
        if path.startswith("/containers/create?"):
            self.spec = payload
            self.container = {
                "Id": self.id,
                "Config": {"Labels": payload["Labels"]},
                "State": {"Status": "created"},
                "NetworkSettings": {"Ports": {
                    "6099/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49200"}],
                    "6081/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49201"}],
                    "5099/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49202"}],
                }},
            }
            return {"Id": self.id}
        prefix = "/containers/" + self.id
        if not path.startswith(prefix):
            raise AssertionError(path)
        tail = path.removeprefix(prefix)
        if method == "DELETE" and not tail:
            self.container = None
        elif tail.startswith("/start") or tail.startswith("/restart"):
            self.container["State"]["Status"] = "running"
        elif tail.startswith("/stop"):
            self.container["State"]["Status"] = "exited"
        elif tail.startswith("/logs") and raw:
            log = b"onebot initialized\nWebUi token: not-for-browser\nQQ login succeeded\n"
            return b"\x01\0\0\0" + len(log).to_bytes(4, "big") + log
        else:
            raise AssertionError(path)
        return {}


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.engine = FakeEngine()
        with patch.dict(os.environ, {"QQBOT_NAPCAT_WEBUI_TOKEN": "example-only-token"}):
            self.controller = Controller(self.engine, "default", "test-project_default")

    def test_owned_lifecycle_volume_retention_and_redacted_logs(self):
        ctrl = self.controller
        self.assertEqual(ctrl.dispatch("default")["status"], "absent")
        result = ctrl.dispatch("default", "start", "napcat")
        self.assertEqual(result["status"], "running")
        self.assertEqual(result["ws_url"], "ws://qqbot-default-onebot:3001")
        self.assertEqual(result["login_url"], "http://127.0.0.1:49200/webui")
        self.assertEqual(self.engine.spec["Image"], ctrl.images["napcat"])
        self.assertEqual(self.engine.spec["HostConfig"]["PortBindings"], {
            "6099/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}],
        })
        self.assertEqual(self.engine.spec["NetworkingConfig"]["EndpointsConfig"]["test-project_default"]
                         ["Aliases"], ["qqbot-default-onebot"])
        with self.assertRaisesRegex(RuntimeErrorResponse, "停止"):
            ctrl.dispatch("default", "remove")
        logs = ctrl.dispatch("default", "logs")["logs"]
        self.assertIn("QQ 登录成功", logs)
        self.assertNotIn("not-for-browser", logs)
        self.assertEqual(ctrl.dispatch("default", "stop")["status"], "exited")
        self.assertEqual(ctrl.dispatch("default", "restart")["status"], "running")
        ctrl.dispatch("default", "stop")
        self.assertEqual(ctrl.dispatch("default", "remove")["status"], "absent")
        self.assertEqual(len(self.engine.volumes), 2)
        self.assertEqual(ctrl.dispatch("default", "start", "snowluma")["status"], "running")
        self.assertEqual(len(self.engine.volumes), 5)

    def test_other_instances_and_foreign_resources_rejected(self):
        ctrl = self.controller
        with self.assertRaises(RuntimeErrorResponse) as exc:
            ctrl.dispatch("other", "start", "napcat")
        self.assertEqual(exc.exception.status, 404)
        self.assertFalse(self.engine.calls)
        with self.assertRaises(RuntimeErrorResponse):
            ctrl.dispatch("default", "start", "other/repo:latest")
        self.assertFalse(self.engine.calls)
        name = ctrl.name + "-napcat-config"
        self.engine.volumes[name] = {"Name": name, "Labels": {}, "Driver": "local"}
        with self.assertRaisesRegex(RuntimeErrorResponse, "数据卷"):
            ctrl.dispatch("default", "start", "napcat")
        self.engine.container = {"Config": {"Labels": {BACKEND_LABEL: "napcat"}}}
        with self.assertRaisesRegex(RuntimeErrorResponse, "同名容器"):
            ctrl.dispatch("default", "stop")
        self.assertFalse(any(method == "POST" and path.endswith("/stop") for method, path in self.engine.calls))

    def test_http_client_checks_auth_and_rejects_extra_options(self):
        with Server(("127.0.0.1", 0), Handler) as server:
            server.authorization = b"Bearer correct-token"
            server.controller = self.controller
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_port
                env = {"QQBOT_RUNTIME_URL": "http://127.0.0.1:%d" % port,
                       "QQBOT_RUNTIME_TOKEN": "incorrect"}
                with patch.dict(os.environ, env):
                    self.assertEqual(client.request("default")["http_status"], 401)
                    os.environ["QQBOT_RUNTIME_TOKEN"] = "correct-token"
                    self.assertEqual(client.request("default")["status"], "absent")
                    self.assertEqual(client.request("other")["http_status"], 404)
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    conn.request("POST", "/v1/instances/default/start", body=json.dumps({
                        "backend": "napcat", "command": ["arbitrary"],
                    }), headers={"Authorization": "Bearer correct-token"})
                    self.assertEqual(conn.getresponse().status, 400)
                finally:
                    conn.close()
                self.assertIsNone(self.engine.container)
            finally:
                server.shutdown()
                thread.join(timeout=3)


class FakeWebSocket:
    def __init__(self, valid=True):
        self.valid = valid
        self.response = b""
        self.closed = False

    def sendall(self, data):
        key_line = next(line for line in data.split(b"\r\n") if line.startswith(b"Sec-WebSocket-Key: "))
        key = key_line.split(b": ", 1)[1]
        accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        self.response = (b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                         b"Connection: keep-alive, Upgrade\r\nSec-WebSocket-Accept: "
                         + (accept if self.valid else b"bad-value") + b"\r\n\r\n\x81\x02{}\x81\x02[]")

    def recv(self, count):
        data, self.response = self.response[:count], self.response[count:]
        return data

    def close(self):
        self.closed = True

    def settimeout(self, timeout):
        pass


class OneBotTests(unittest.TestCase):
    def test_valid_handshake_preserves_buffer_and_accepts_two_frames(self):
        ws = FakeWebSocket()
        with patch("qq_daemon.socket.create_connection", return_value=ws):
            transport = WSClient("ws://localhost:3001")
            transport.connect()
            self.assertEqual(transport.recv_message(), "{}")
            self.assertEqual(transport.recv_message(), "[]")
            transport.reset()
        self.assertTrue(ws.closed)

    def test_invalid_handshake_closes_socket(self):
        ws = FakeWebSocket(valid=False)
        with patch("qq_daemon.socket.create_connection", return_value=ws):
            with self.assertRaisesRegex(ConnectionError, "Sec-WebSocket-Accept"):
                WSClient("ws://localhost:3001").connect()
        self.assertTrue(ws.closed)

    def test_media_inline_and_oversized_media_rejected(self):
        daemon = object.__new__(Daemon)
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "attachment.png"
            with patch("qq_daemon.load_app_config", return_value={"protocol_backend": "external_ws"}):
                path.write_bytes(b"image")
                self.assertEqual(daemon._encode_media_uri(str(path)), "base64://aW1hZ2U=")
                with path.open("wb") as fh:
                    fh.truncate(ONEBOT_MEDIA_LIMIT + 1)
                with self.assertRaisesRegex(ValueError, "11 MiB"):
                    daemon._encode_media_uri(str(path))

    def test_external_protocol_cannot_resolve_platform_files(self):
        daemon = object.__new__(Daemon)
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            shared = root / "snowluma" / "data"
            shared.mkdir(parents=True)
            (shared / "image.png").touch()
            secret = root / "credentials.json"
            secret.touch()
            with (patch.dict(os.environ, {"QQBOT_ONEBOT_WS_URL": "ws://protocol:3001"}),
                  patch("qq_daemon.DATA_DIR", temp)):
                self.assertEqual(daemon._resolve_container_path(str(secret)), "")
                self.assertEqual(daemon._resolve_container_path("/app/data/../../credentials.json"), "")
                self.assertEqual(daemon._resolve_container_path("/app/data/image.png"),
                                 str((shared / "image.png").resolve()))

    def test_duplicate_messages_are_scoped_to_conversation(self):
        daemon = object.__new__(Daemon)
        daemon._incoming_message_ids = {}
        daemon.lock = threading.RLock()
        event = {"self_id": 1, "message_type": "group", "group_id": 2, "message_id": 3}
        self.assertTrue(daemon._accept_message_id(event))
        self.assertFalse(daemon._accept_message_id(event))
        self.assertTrue(daemon._accept_message_id({**event, "group_id": 4}))


if __name__ == "__main__":
    unittest.main()
