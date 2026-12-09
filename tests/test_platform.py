from contextlib import contextmanager
import http.cookiejar
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from qq_platform_data import restore, snapshot


class MigrationTests(unittest.TestCase):
    def test_snapshot_and_restore_move_audio_and_preserve_target_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source, backup, target = (base / name for name in ("old", "snapshot", "new"))
            (source / "gsv_voices").mkdir(parents=True)
            (source / "gsv_voices" / "voice.wav").write_bytes(b"sample")
            (source / "gsv_voices.json").write_text(json.dumps({
                "voices": [{"file": r"C:\old\gsv_voices\voice.wav"}],
            }), encoding="utf-8")
            (source / "app_config.json").write_text(json.dumps({
                "owner_qq": "10001", "onebot_token": "old-secret",
                "qqnt_dir": r"C:\old\QQ", "api_proxy": "http://user:secret@example.com",
            }), encoding="utf-8")
            (source / "api_keys.json").write_text("{}", encoding="utf-8")
            target.mkdir()
            (target / "app_config.json").write_text(
                json.dumps({"onebot_token": "target-token"}), encoding="utf-8")

            snapshot(source, backup)
            self.assertFalse((backup / "api_keys.json").exists())
            public = json.loads((backup / "app_config.json").read_text(encoding="utf-8"))
            self.assertEqual(public, {"owner_qq": "10001", "api_proxy": "http://example.com"})
            with self.assertRaises(FileExistsError):
                restore(backup, target)
            restore(backup, target, replace=True)
            restored = json.loads((target / "app_config.json").read_text(encoding="utf-8"))
            self.assertEqual(restored["onebot_token"], "target-token")
            self.assertEqual(restored["owner_qq"], "10001")
            voice = json.loads((target / "gsv_voices.json").read_text(encoding="utf-8"))["voices"][0]
            self.assertEqual(Path(voice["file"]).read_bytes(), b"sample")

    def test_model_credential_references_survive_snapshot_and_restore(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source, backup, target = (base / name for name in ("old", "snapshot", "new"))
            source.mkdir()
            (source / "api_keys.json").write_text(json.dumps({"keys": [
                {"id": "custom-provider", "key": "private-provider-credential"},
            ]}), encoding="utf-8")
            (source / "model_chain.json").write_text(json.dumps({"models": [
                {"model": "fallback", "key": "k2", "nested": {"key": "private-nested-key"}},
                {"model": "custom", "key": "custom-provider"},
                {"model": "environment", "key": "env_anthropic"},
                {"model": "old", "key": "private-provider-credential"},
            ]}), encoding="utf-8")
            (source / "model_routes.json").write_text(json.dumps({"routes": {
                "reply": {"model": "custom", "key": "custom-provider"},
                "gate": {"model": "fallback", "key": "k2"},
                "arbitrary": {"key": "k2"},
            }}), encoding="utf-8")

            snapshot(source, backup)
            restore(backup, target)
            for location in (backup, target):
                self.assertFalse((location / "api_keys.json").exists())
                chain = json.loads((location / "model_chain.json").read_text(encoding="utf-8"))
                routes = json.loads((location / "model_routes.json").read_text(encoding="utf-8"))
                self.assertEqual(chain["models"], [
                    {"model": "fallback", "key": "k2", "nested": {}},
                    {"model": "custom", "key": "custom-provider"},
                    {"model": "environment", "key": "env_anthropic"},
                    {"model": "old"},
                ])
                self.assertEqual(routes["routes"], {
                    "reply": {"model": "custom", "key": "custom-provider"},
                    "gate": {"model": "fallback", "key": "k2"},
                    "arbitrary": {},
                })
            manifest = json.loads((backup / "snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["model_credential_ids"], ["custom-provider"])

    def test_restore_rejects_invalid_manifest_before_overwriting(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source, target = base / "snapshot", base / "target"
            source.mkdir()
            target.mkdir()
            current = target / "app_config.json"
            current.write_text("{}", encoding="utf-8")
            (source / "snapshot.json").write_text(json.dumps({
                "schema_version": 1, "paths": ["app_config.json", "../escape.json"],
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                restore(source, target, replace=True)
            self.assertEqual(current.read_text(encoding="utf-8"), "{}")


class PlatformHTTPTests(unittest.TestCase):
    @contextmanager
    def admin_server(self):
        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary)
            admin_token = "local-test-browser-administrator-token"
            (data / "ui_token").write_text(admin_token, encoding="utf-8")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = dict(os.environ, QQBOT_PLATFORM_MODE="1", QQBOT_DATA_DIR=temporary,
                       QQBOT_INSTANCE_ID="isolated", QQBOT_TASK_ADMIN_TOKEN="",
                       QQBOT_RUNTIME_URL="", PYTHONIOENCODING="utf-8")
            opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
            base = f"http://127.0.0.1:{port}"

            def request(path, body=None, *, csrf=False):
                headers = {"Content-Type": "application/json"} if body is not None else {}
                if csrf:
                    headers["X-UI-Token"] = "qqbot-platform-session"
                req = Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                              headers=headers)
                try:
                    response = opener.open(req, timeout=3)
                except HTTPError as error:
                    response = error
                with response:
                    raw = response.read()
                    return response.status, json.loads(raw) if raw else {}

            process = subprocess.Popen(
                [sys.executable, str(ROOT / "scripts" / "qq_admin_ui.py"), "--port", str(port)],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                for _ in range(80):
                    try:
                        if request("/health/live")[0] == 200:
                            break
                    except URLError:
                        time.sleep(0.05)
                else:
                    self.fail("platform HTTP server never started")
                yield data, admin_token, request
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    def test_browser_session_approves_and_cancels_queue_tasks_without_api_token(self):
        from qq_integrations.tasks import Queue

        with self.admin_server() as (data, admin_token, request):
            task = Queue(data / "agent-tasks.sqlite3", instance="isolated").create(
                requester="10001", source="qq", agent="codex", workspace_id="repo",
                payload="A local test task", idempotency_key="test-1",
            )
            route = "/api/v1/platform/tasks"
            self.assertEqual(request(route)[0], 401)
            self.assertEqual(request("/api/v1/platform/session", {"token": admin_token})[0], 204)
            self.assertEqual(request(route)[1]["tasks"][0]["status"], "pending_approval")
            approval = {"task_id": task["id"], "action": "approve"}
            self.assertEqual(request(route, approval)[0], 401)
            self.assertEqual(request(route, approval, csrf=True)[1]["task"]["status"], "queued")
            cancel = {**approval, "action": "cancel"}
            self.assertEqual(request(route, cancel, csrf=True)[1]["task"]["status"], "cancelled")
            self.assertEqual(request("/api/v1/tasks")[0], 401)
            self.assertEqual(request("/api/v1/platform/logout", {}, csrf=True)[0], 204)
            self.assertEqual(request(route)[0], 401)

    def test_model_editor_preserves_ids_and_default_limits(self):
        with self.admin_server() as (data, admin_token, request):
            stored = data / "model_chain.json"
            previous = {
                "vision_model": "Custom/Vision", "paused": True,
                "models": [{"model": "Custom/Existing", "key": "k1", "ctx": 32, "max_out": 1600}],
            }
            stored.write_text(json.dumps(previous), encoding="utf-8")
            self.assertEqual(request("/api/v1/platform/session", {"token": admin_token})[0], 204)
            route = "/api/config"
            existing = request(route)[1]
            self.assertIn("aistudio", existing["model_suggestions"])

            model_id = "Publisher/Custom-Chat-Experimental-Preview-with-A-Long-Case-Sensitive-Version"
            new_entry = {"model": model_id, "key": "k2"}
            models = existing["models"] + [new_entry, {"model": model_id, "key": "k3"}, "Provider/Fallback"]
            thinking = {
                "_default": {"enabled": True, "level": "high"},
                model_id: {"enabled": True, "level": "low"},
            }
            self.assertEqual(request(route, {"models": models, "thinking": thinking}, csrf=True)[0], 200)
            saved = request(route)[1]
            self.assertEqual(saved["models"], models)
            self.assertEqual(saved["thinking"], thinking)
            self.assertEqual(saved["vision_model"], previous["vision_model"])
            self.assertTrue(json.loads(stored.read_text(encoding="utf-8"))["paused"])


if __name__ == "__main__":
    unittest.main()
