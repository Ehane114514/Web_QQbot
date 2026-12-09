"""Exercise one no-key sandbox message through the platform and real MockOneBot WS."""

from contextlib import ExitStack
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen


ROOT = Path(__file__).resolve().parents[1]
START = """
from pathlib import Path
import sys
from threading import Thread
from container_entrypoint import Supervisor
supervisor = Supervisor()
def watch_stop_file():
    stop_file = Path(sys.argv[1])
    while not stop_file.exists():
        if supervisor.stop.wait(.1):
            return
    supervisor.stop.set()
Thread(target=watch_stop_file, daemon=True).start()
raise SystemExit(supervisor.run())
"""


class LiveStatusTests(unittest.TestCase):
    def test_no_key_sandbox_replies_once_over_connected_mock(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            token = "test-local-platform-admin-token"
            (data / "ui_token").write_text(token, encoding="utf-8")
            (data / "app_config.json").write_text(
                json.dumps({"owner_qq": "10001", "protocol_backend": "mock"}),
                encoding="utf-8",
            )
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith("QQBOT_") and not key.endswith("_API_KEY")}
            env.update(QQBOT_DATA_DIR=folder, QQBOT_PLATFORM_MODE="1",
                       QQBOT_PROTOCOL_BACKEND="mock", PYTHONIOENCODING="utf-8")
            with ExitStack() as sockets:
                for name in ("UI_PORT", "DAEMON_PORT", "AGENT_ADMIN_PORT",
                             "MOCK_WS_PORT", "MOCK_API_PORT"):
                    sock = sockets.enter_context(socket.socket())
                    sock.bind(("127.0.0.1", 0))
                    env[f"QQBOT_{name}"] = str(sock.getsockname()[1])
            base = "http://127.0.0.1:" + env["QQBOT_UI_PORT"]
            opener = build_opener(HTTPCookieProcessor(CookieJar()))

            def request(path, body=None):
                payload = None if body is None else json.dumps(body).encode()
                headers = {"Content-Type": "application/json",
                           "X-UI-Token": "qqbot-platform-session"}
                with opener.open(Request(base + path, data=payload, headers=headers),
                                 timeout=3) as response:
                    if path == "/":
                        return response.read().decode()
                    raw = response.read()
                    return json.loads(raw) if raw else {}

            def wait_for(probe, label):
                deadline = time.monotonic() + 15
                last_error = None
                while time.monotonic() < deadline:
                    try:
                        result = probe()
                        if result:
                            return result
                    except URLError as error:
                        last_error = error
                    time.sleep(0.1)
                self.fail(f"Timed out waiting for {label}: {last_error}")

            stack_log = data / "supervisor.log"
            stop_file = data / "stop-supervisor"
            with stack_log.open("wb") as log, subprocess.Popen(
                [sys.executable, "-c", START, str(stop_file)], cwd=ROOT, env=env,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            ) as process:
                try:
                    wait_for(lambda: request("/health/ready").get("ok"), "platform")
                    request("/api/v1/platform/session", {"token": token})
                    page = request("/")
                    self.assertIn("<title>Web QQBot</title>", page)
                    self.assertIn("const PLATFORM_MODE='1'==='1'", page)

                    def connected_account():
                        status = request("/api/daemon-status")
                        return status.get("ws_connected") and (status.get("login") or {}).get("user_id")

                    self.assertEqual(str(wait_for(connected_account, "mock WS login")), "888888")
                    agent = request("/api/agent-status")
                    self.assertTrue(agent["ok"])
                    self.assertFalse(agent["ready"])
                    self.assertTrue(request("/api/sandbox/send", {
                        "chat_type": "private", "chat_id": "10001", "user_id": "10001",
                        "text": "状态",
                    }).get("ok"))
                    history = "/api/sandbox/history?chat_type=private&chat_id=10001"

                    def replies():
                        return [entry["text"] for entry in request(history)["items"] if entry.get("is_bot")]

                    reply, = wait_for(replies, "sandbox status response")
                    self.assertIn("WS：已连接", reply)
                    self.assertIn("大脑：运行（等待配置 API Key）", reply)
                    self.assertIn("(888888)", reply)
                    with urlopen("http://127.0.0.1:" + env["QQBOT_MOCK_API_PORT"] + "/sent",
                                 timeout=3) as response:
                        sent = [action for action in json.load(response)["actions"]
                                if action["action"] == "send_private_msg"]
                    self.assertEqual(len(sent), 1)
                    self.assertEqual(len(request(history)["items"]), 2)
                except BaseException:
                    print(f"Supervisor exit code: {process.poll()}")
                    print(stack_log.read_text(encoding="utf-8", errors="replace"))
                    status_path = data / "platform" / "status.json"
                    if status_path.exists():
                        print(status_path.read_text(encoding="utf-8"))
                    for path in sorted((data / "logs").glob("*.log")):
                        print(path.name, path.read_text(encoding="utf-8", errors="replace")[-2000:])
                    raise
                finally:
                    stop_file.touch()
                    try:
                        process.wait(timeout=12)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


if __name__ == "__main__":
    unittest.main()
