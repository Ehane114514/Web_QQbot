import http.client
import io
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import qq_ai_providers
from qq_integrations import anthropic, http as routes, mcp
from qq_integrations.connector import API, run_once
from qq_integrations.tasks import Queue, TaskError


def sample_request():
    return {"requester": "123", "source": "qq", "agent": "codex",
            "workspace_id": "repo", "payload": "inspect README", "idempotency_key": "qq:1"}


class TaskTests(unittest.TestCase):
    def test_qq_handoff_is_private_owner_only_and_idempotent(self):
        with patch("logging.FileHandler", return_value=logging.NullHandler()):
            import qq_bot_agent

        message = {"chat_type": "private", "sender_id": "123", "message_id": "qq-1",
                   "text": "转交 Claude Code repo：概括启动流程"}
        with tempfile.TemporaryDirectory() as root:
            queue = Queue(Path(root) / "queue.sqlite3")
            with patch.object(qq_bot_agent, "owner_qq", return_value="123"), \
                 patch("qq_integrations.tasks.Queue", return_value=queue), \
                 patch.dict(os.environ, {"QQBOT_TASK_ADMIN_TOKEN": "a"}):
                for update in ({"chat_type": "group"}, {"sender_id": "456"}):
                    self.assertTrue(qq_bot_agent.owner_command({**message, **update})[0])
                self.assertEqual(queue.list(), [])
                first = qq_bot_agent.owner_command(message)
                self.assertEqual(first, qq_bot_agent.owner_command(message))
                task, = queue.list()
                self.assertEqual((task["agent"], task["status"]), ("claude", "pending_approval"))
                self.assertIn(task["id"], first[1])

    def test_qq_handoff_accepts_queue_payload_limit_and_rejects_larger_payload(self):
        with patch("logging.FileHandler", return_value=logging.NullHandler()):
            import qq_bot_agent

        message = {"chat_type": "private", "sender_id": "123", "message_id": "qq-long"}
        payload = "详" * 16_000
        with tempfile.TemporaryDirectory() as root:
            queue = Queue(Path(root) / "queue.sqlite3")
            with patch.object(qq_bot_agent, "owner_qq", return_value="123"), \
                 patch("qq_integrations.tasks.Queue", return_value=queue), \
                 patch.dict(os.environ, {"QQBOT_TASK_ADMIN_TOKEN": "a"}):
                handled, reply = qq_bot_agent.owner_command(
                    {**message, "text": "转交 Codex repo：" + payload})
                self.assertTrue(handled)
                task, = queue.list()
                self.assertIn(task["id"], reply)
                self.assertEqual(queue.info(task["id"])["task"]["payload"], payload)

                handled, reply = qq_bot_agent.owner_command(
                    {**message, "message_id": "qq-too-long", "text": "转交 Claude repo：" + payload + "细"})
                self.assertTrue(handled)
                self.assertIn("16000", reply)
                self.assertEqual([row["id"] for row in queue.list()], [task["id"]])
                self.assertEqual(qq_bot_agent.owner_command(
                    {**message, "text": "长" * 401}), (False, ""))

    def test_lifecycle_fencing_and_instance_scope(self):
        with tempfile.TemporaryDirectory() as root:
            clock = [1_000]
            path = Path(root) / "queue.sqlite3"
            queue = Queue(path, "alpha", lambda: clock[0])
            task = queue.create(**sample_request())
            task_id = task["id"]
            self.assertEqual(queue.create(**sample_request())["id"], task_id)
            with self.assertRaises(TaskError):
                queue.create(**{**sample_request(), "payload": "different"})
            self.assertIsNone(queue.claim("host", "codex", "repo"))
            queue.moderate(task_id, "approve")
            self.assertIsNone(queue.claim("host", "codex", "other-repo"))
            first = queue.claim("host", "codex", "repo")
            clock[0] += 100
            next_claim = queue.claim("host", "codex", "repo")
            self.assertNotEqual(next_claim["run_id"], first["run_id"])
            with self.assertRaises(TaskError):
                queue.update(task_id, "start", "host", first["run_id"])
            queue.update(task_id, "start", "host", next_claim["run_id"])
            clock[0] += 100
            self.assertIsNone(queue.claim("host", "codex", "repo"))
            self.assertEqual(queue.info(task_id)["task"]["status"], "uncertain")
            for _ in range(2):
                completed = queue.update(task_id, "complete", "host", next_claim["run_id"], result="ok")
                self.assertEqual(completed["status"], "succeeded")
            with self.assertRaises(TaskError):
                queue.update(task_id, "complete", "host", next_claim["run_id"], result="changed")
            self.assertEqual(Queue(path, "beta").list(), [])

    def test_running_cancellation_is_acknowledged_by_the_lease_holder(self):
        with tempfile.TemporaryDirectory() as root:
            queue = Queue(Path(root) / "queue.sqlite3")
            task_id = queue.create(**sample_request())["id"]
            queue.moderate(task_id, "approve")
            claim = queue.claim("host", "codex", "repo")
            queue.update(task_id, "start", "host", claim["run_id"])
            self.assertEqual(queue.moderate(task_id, "cancel")["status"], "cancel_requested")
            self.assertEqual(queue.update(task_id, "renew", "host", claim["run_id"])["status"], "cancel_requested")
            completed = queue.update(task_id, "fail", "host", claim["run_id"], result="cancelled")
            self.assertEqual(completed["status"], "cancelled")

    def test_connector_uses_configured_workspace_and_passes_prompt_as_stdin(self):
        class Client:
            requests = []

            def request(self, path, data):
                self.requests.append((path, data))
                if path.endswith("/claim"):
                    return {"task": {"id": "id", "run_id": "fence", "payload": "task $(text)"}}
                return {"task": {"status": "running"}}

        class Process:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def wait(self, timeout):
                return 0

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory() as root:
            def popen(args, **kwargs):
                self.assertFalse(kwargs["shell"])
                self.assertEqual(kwargs["stdin"].read(), b"task $(text)")
                self.assertEqual(kwargs["cwd"], Path(root))
                self.assertNotIn("QQBOT_CONNECTOR_TOKEN", kwargs["env"])
                Path(args[args.index("--output-last-message") + 1]).write_text("done")
                return Process()

            client = Client()
            with patch.dict(os.environ, {"QQBOT_CONNECTOR_TOKEN": "test-token"}):
                self.assertTrue(run_once(client, worker="host", agent="codex", workspace_id="repo",
                                         directory=Path(root), executable="fake", popen=popen))
            self.assertEqual(client.requests[-1][0], API + "/id/complete")
            self.assertEqual(client.requests[-1][1]["result"], "done")

    def test_connector_cancellation_stops_the_process_tree_and_acknowledges(self):
        class Client:
            requests = []

            def request(self, path, data):
                self.requests.append((path, data))
                if path.endswith("/claim"):
                    return {"task": {"id": "id", "run_id": "fence", "payload": "read README"}}
                return {"task": {"status": "cancel_requested"}}

        class Process:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def wait(self, timeout):
                raise subprocess.TimeoutExpired("fake", timeout)

            def poll(self):
                return None

        process = Process()
        client = Client()
        with tempfile.TemporaryDirectory() as root, \
             patch("qq_integrations.connector._stop_tree") as stop:
            self.assertTrue(run_once(client, worker="host", agent="codex", workspace_id="repo",
                                     directory=Path(root), executable="fake",
                                     popen=lambda *args, **kwargs: process))
        stop.assert_called_once_with(process)
        self.assertEqual(client.requests[-1][0], API + "/id/fail")
        self.assertEqual(client.requests[-1][1]["result"], "Agent execution cancelled")


class AnthropicTests(unittest.TestCase):
    def test_tools_images_and_prompt_mapping(self):
        messages = [
            {"role": "system", "content": "instructions"},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]},
            {"role": "assistant", "tool_calls": [{"id": "toolu_1", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "toolu_1", "content": "tool result"},
        ]
        payload = anthropic.to_messages("claude-test", messages, {"max_tokens": 65})
        self.assertEqual(payload["system"][0]["text"], "instructions")
        self.assertEqual(payload["messages"][0]["content"][0]["source"]["media_type"], "image/png")
        self.assertEqual(payload["messages"][1]["content"][0]["input"], {})
        self.assertEqual(payload["messages"][2]["content"][0]["tool_use_id"], "toolu_1")
        self.assertEqual(payload["max_tokens"], 65)

    def test_stream_assembles_tool_input(self):
        events = [
            {"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 4}}},
            {"type": "content_block_start", "index": 0, "content_block":
             {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {}}},
            {"type": "content_block_delta", "index": 0, "delta":
             {"type": "input_json_delta", "partial_json": '{"path":'}},
            {"type": "content_block_delta", "index": 0, "delta":
             {"type": "input_json_delta", "partial_json": '"README"}'}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 8}},
            {"type": "message_stop"},
        ]
        data = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
        result = anthropic.to_completion(anthropic.collect_stream(io.BytesIO(data)))
        call = result["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(json.loads(call["function"]["arguments"]), {"path": "README"})
        self.assertEqual(result["usage"]["total_tokens"], 12)


class HTTPTests(unittest.TestCase):
    def test_qq_completion_notifies_the_owner_at_most_once(self):
        with tempfile.TemporaryDirectory() as root:
            queue = Queue(Path(root) / "queue.sqlite3")
            task_id = queue.create(**sample_request())["id"]
            queue.moderate(task_id, "approve")
            claim = queue.claim("host", "codex", "repo")
            queue.update(task_id, "start", "host", claim["run_id"])
            queue.update(task_id, "complete", "host", claim["run_id"], result="done")
            with patch("qq_common.load_app_config", return_value={"owner_qq": "other", "daemon_port": 9000}), \
                 patch("qq_services.read_token_file", return_value="test-token"), \
                 patch("qq_services.http_json", return_value={"ok": True}) as send:
                routes._notify_qq(queue, task_id)
                send.assert_not_called()
                with patch("qq_common.load_app_config", return_value={"owner_qq": "123", "daemon_port": 9000}):
                    routes._notify_qq(queue, task_id)
                    routes._notify_qq(queue, task_id)
                send.assert_called_once()
                self.assertEqual(send.call_args.args[3]["chat_id"], "123")
                self.assertIn("done", send.call_args.args[3]["texts"][0])
            self.assertEqual(queue.info(task_id)["events"][-1]["action"], "qq_notice_sent")

    def test_task_role_scope_and_native_gateway(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.assert_handled()

            def do_POST(self):
                self.assert_handled()

            def assert_handled(self):
                if not routes.handle(self):
                    self.send_error(404)

            def log_message(self, *_):
                pass

        with tempfile.TemporaryDirectory() as root:
            queue = Queue(Path(root) / "queue.sqlite3")
            env = {"QQBOT_TASK_ADMIN_TOKEN": "a", "QQBOT_CONNECTOR_TOKEN": "b",
                   "QQBOT_TASK_READ_TOKEN": "r", "QQBOT_MESSAGES_API_KEY": "c",
                   "QQBOT_MESSAGES_MODELS": "test"}
            with patch.dict(os.environ, env), patch.object(routes, "Queue", return_value=queue):
                server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                self.addCleanup(server.server_close)
                self.addCleanup(server.shutdown)

                def request(method, path, token, data=None):
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    try:
                        conn.request(method, path, json.dumps(data) if data is not None else None,
                                     {"Authorization": "Bearer " + token})
                        response = conn.getresponse()
                        return response.status, response.read()
                    finally:
                        conn.close()

                payload = {key: value for key, value in sample_request().items() if key not in ("requester", "source")}
                self.assertEqual(request("POST", API, "r", payload)[0], 403)
                self.assertEqual(request("GET", API, "b")[0], 403)
                status, raw = request("POST", API, "a", payload)
                self.assertEqual(status, 201)
                task_id = json.loads(raw)["task"]["id"]
                self.assertEqual(request("POST", f"{API}/{task_id}/approve", "a", {})[0], 200)
                self.assertEqual(request("POST", API + "/claim", "b",
                                         {"worker": "host", "agent": "codex", "workspace_id": "repo"})[0], 200)
                self.assertEqual(request("GET", f"{API}/{task_id}", "r")[0], 200)
                body = {"model": "test", "max_tokens": 10, "messages": [{"role": "user", "content": "hello"}]}
                self.assertEqual(request("POST", "/v1/messages", "wrong", body)[0], 401)
                status, raw = request("POST", "/v1/messages", "c", {**body, "beta_placeholder": True})
                self.assertEqual(status, 400)
                self.assertIn("unsupported Messages field", json.loads(raw)["error"]["message"])

                class FakeResponse(io.BytesIO):
                    status = 200

                    def getheader(self, name, default=None):
                        return "text/event-stream" if name == "Content-Type" and body.get("stream") else default

                class FakeConnection:
                    def close(self):
                        pass

                with patch.object(qq_ai_providers, "primary_credential", return_value={"key": "upstream"}):
                    with patch.object(anthropic, "upstream", return_value=(
                        FakeConnection(), FakeResponse(b'{"type":"message","content":[]}'))):
                        self.assertEqual(request("POST", "/v1/messages", "c", body)[0], 200)
                    body["stream"] = True
                    sse = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
                    with patch.object(anthropic, "upstream", return_value=(FakeConnection(), FakeResponse(sse))):
                        self.assertEqual(request("POST", "/v1/messages", "c", body), (200, sse))

    def test_mcp_rejects_unexpected_task_id(self):
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "task_status", "arguments": {"task_id": "../"}}}
        self.assertTrue(mcp.dispatch(req, None)["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
