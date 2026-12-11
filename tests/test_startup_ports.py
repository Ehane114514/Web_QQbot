"""Exercise native startup against real loopback listeners."""

from contextlib import ExitStack
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import unittest


ROOT = Path(__file__).resolve().parents[1]
PORT_KEYS = ("ui_port", "daemon_port", "agent_admin_port", "mock_ws_port", "mock_api_port")


class ForeignHandler(BaseHTTPRequestHandler):
    def record_request(self):
        self.server.requests.append((self.command, dict(self.headers)))
        body = b'{"ok":true,"pid":1,"proof":"invalid"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = record_request

    def log_message(self, *_args):
        pass


class StartupPortsTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("QQBOT_")}
        self.env.update(QQBOT_DATA_DIR=str(self.data), PYTHONIOENCODING="utf-8")
        self.config_path = self.data / "app_config.json"
        with ExitStack() as sockets:
            self.config = {"protocol_backend": "mock", "watchdog_enabled": False}
            for key in PORT_KEYS:
                sock = sockets.enter_context(socket.socket())
                sock.bind(("127.0.0.1", 0))
                self.config[key] = sock.getsockname()[1]
        self.save_config()

    def save_config(self):
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "run_web.py"), "--daemonize", "--no-browser", *args],
            env=self.env, cwd=ROOT, capture_output=True, encoding="utf-8", timeout=32,
        )

    def foreign_listener(self):
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), ForeignHandler))
        server.requests = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return server

    def test_foreign_console_has_no_ready_banner_or_shutdown_request(self):
        foreign = self.foreign_listener()
        self.config["ui_port"] = foreign.server_port
        self.save_config()

        launch = self.cli()
        self.assertEqual(launch.returncode, 1, launch.stdout + launch.stderr)
        self.assertIn(f"端口 {foreign.server_port} 已被其他进程占用", launch.stderr)
        self.assertNotIn("已就绪", launch.stdout)
        self.assertNotIn("?tk=", launch.stdout)

        status = self.cli("--status")
        self.assertIn("已被其他进程占用", status.stdout)
        self.assertNotIn("Web 控制台地址", status.stdout)
        self.assertEqual(self.cli("--stop").returncode, 1)
        self.assertTrue(foreign.requests)
        for method, headers in foreign.requests:
            self.assertEqual(method, "GET")
            self.assertFalse({"x-ui-token", "x-qqbot-token"} & {key.lower() for key in headers})

    def test_worker_and_mock_ports_are_checked_before_console_starts(self):
        foreign = self.foreign_listener()
        for key in ("daemon_port", "agent_admin_port", "mock_api_port", "mock_ws_port"):
            with self.subTest(key=key):
                old_port = self.config[key]
                self.config[key] = foreign.server_port
                self.save_config()
                launch = self.cli("--sandbox")
                self.assertEqual(launch.returncode, 1, launch.stdout + launch.stderr)
                self.assertIn(f"端口 {foreign.server_port} 已被其他进程占用", launch.stderr)
                self.assertNotIn("已就绪", launch.stdout)
                with self.assertRaises(OSError):
                    with socket.create_connection(("127.0.0.1", self.config["ui_port"]), timeout=0.2):
                        pass
                self.config[key] = old_port

    def test_failed_port_override_leaves_existing_config_intact(self):
        foreign = self.foreign_listener()
        before = self.config_path.read_bytes()
        launch = self.cli("--sandbox", "--port", str(foreign.server_port))
        self.assertEqual(launch.returncode, 1, launch.stdout + launch.stderr)
        self.assertEqual(self.config_path.read_bytes(), before)

    def test_web_status_and_power_reject_foreign_daemon(self):
        foreign = self.foreign_listener()
        self.config["daemon_port"] = foreign.server_port
        self.save_config()
        self.addCleanup(self.cli, "--stop")
        launch = self.cli()
        self.assertEqual(launch.returncode, 0, launch.stdout + launch.stderr)
        token = (self.data / "ui_token").read_text(encoding="utf-8").strip()
        conn = HTTPConnection("127.0.0.1", self.config["ui_port"], timeout=6)
        try:
            headers = {"X-UI-Token": token, "Content-Type": "application/json"}
            conn.request("GET", "/api/daemon-status", headers=headers)
            status = json.loads(conn.getresponse().read())
            self.assertEqual(status["error_code"], "port_conflict", status)
            conn.request("POST", "/api/power/on", body="{}", headers=headers)
            response = conn.getresponse()
            self.assertEqual(response.status, 409)
            self.assertIn(str(foreign.server_port), json.loads(response.read())["error"])
        finally:
            conn.close()
        self.assertTrue(foreign.requests)
        for method, headers in foreign.requests:
            self.assertEqual(method, "GET")
            self.assertNotIn("x-qqbot-token", {key.lower() for key in headers})

    def test_running_instance_can_be_recognized_and_stopped(self):
        self.addCleanup(self.cli, "--stop")
        first = self.cli("--sandbox")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        second = self.cli("--sandbox")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(second.stdout.count("已在运行"), 4, second.stdout)
        status = self.cli("--status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertEqual(status.stdout.count("运行中"), 4, status.stdout)
        stopped = self.cli("--stop")
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)

    def test_container_supervisor_rejects_internal_port_conflict(self):
        foreign = self.foreign_listener()
        self.env.update(QQBOT_PLATFORM_MODE="1", QQBOT_MOCK_API_PORT=str(foreign.server_port))
        for key in PORT_KEYS:
            self.env.setdefault("QQBOT_" + key.upper(), str(self.config[key]))
        result = subprocess.run(
            [sys.executable, str(ROOT / "container_entrypoint.py")],
            env=self.env, cwd=ROOT, capture_output=True, encoding="utf-8", timeout=12,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"端口 {foreign.server_port} 已被其他进程占用", result.stderr)
        self.assertNotIn("Web QQBot ready", result.stdout)


if __name__ == "__main__":
    unittest.main()
