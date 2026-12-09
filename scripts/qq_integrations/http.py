"""HTTP endpoints mounted before the browser's legacy admin authentication."""

import hmac
import json
import os
import re
import sqlite3
from http.client import HTTPException
from urllib.parse import urlsplit

from . import anthropic
from .tasks import Queue, TaskError

TASKS = "/api/v1/tasks"
MESSAGES = "/v1/messages"
TASK_ACTION = re.compile(r"/api/v1/tasks/([a-f0-9]{32})(?:/([a-z]+))?")
MESSAGE_FIELDS = {"model", "max_tokens", "messages", "metadata", "stop_sequences", "stream",
                  "system", "temperature", "tool_choice", "tools", "top_k", "top_p",
                  "thinking", "output_config", "cache_control", "service_tier"}


def _notify_qq(queue, task_id):
    from qq_common import load_app_config
    from qq_services import http_json, read_token_file

    try:
        cfg = load_app_config()
        owner = str(cfg.get("owner_qq") or "").strip()
        if not re.fullmatch(r"[0-9]+", owner):
            return
        task = queue.reserve_qq_notice(task_id, owner)
        if not task:
            return
        delivered = False
        try:
            token = read_token_file("token")
            if token:
                message = f"Agent 任务 {task_id}：{task['status']}"
                if task["result"]:
                    message += "\n" + task["result"][:700]
                receipt = http_json(int(cfg["daemon_port"]), "POST", "/send",
                                    {"chat_type": "private", "chat_id": owner, "texts": [message]},
                                    timeout=4, headers={"X-QQBot-Token": token})
                delivered = isinstance(receipt, dict) and receipt.get("ok") is True
        finally:
            queue.record_qq_notice(task_id, delivered)
    except (OSError, ValueError, KeyError, HTTPException, sqlite3.Error):
        # The task result is already committed. An ambiguous send stays at one attempt.
        pass


def _json(handler, status, payload, request_id=None):
    blob = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(blob)))
    if request_id:
        handler.send_header("request-id", request_id)
    handler.end_headers()
    handler.wfile.write(blob)


def _matches(value, expected):
    return bool(expected) and hmac.compare_digest(value.encode(), expected.encode())


def _body(handler, limit):
    try:
        if handler.headers.get("Transfer-Encoding"):
            raise ValueError
        lengths = handler.headers.get_all("Content-Length", [])
        if len(lengths) > 1:
            raise ValueError
        length = int(lengths[0]) if lengths else 0
        if length < 0:
            raise ValueError
    except ValueError:
        handler.close_connection = True
        raise TaskError("invalid content length") from None
    if length > limit:
        handler.close_connection = True
        raise TaskError("request too large", 413)
    try:
        previous_timeout = handler.connection.gettimeout()
        handler.connection.settimeout(15)
        try:
            data = json.loads(handler.rfile.read(length)) if length else {}
        finally:
            handler.connection.settimeout(previous_timeout)
    except (UnicodeDecodeError, ValueError, RecursionError, TimeoutError):
        handler.close_connection = True
        raise TaskError("invalid JSON body") from None
    if not isinstance(data, dict):
        raise TaskError("expected JSON object")
    return data


def _tasks(handler, path):
    admin = os.environ.get("QQBOT_TASK_ADMIN_TOKEN", "")
    connector = os.environ.get("QQBOT_CONNECTOR_TOKEN", "")
    reader = os.environ.get("QQBOT_TASK_READ_TOKEN", "")
    authorization = handler.headers.get("Authorization", "")
    token = authorization[7:] if authorization.startswith("Bearer ") else ""
    tokens = [value for value in (admin, connector, reader) if value]
    if len(tokens) != len(set(tokens)):
        raise TaskError("task API requires distinct credentials", 503)
    role = next((name for name, value in (("admin", admin), ("connector", connector), ("reader", reader))
                 if _matches(token, value)), None)
    if role is None:
        handler.close_connection = True
        raise TaskError("authentication required", 401)
    queue = Queue()
    post = handler.command == "POST"
    match = TASK_ACTION.fullmatch(path)
    action = match[2] if match else None
    if not post:
        if role not in ("admin", "reader"):
            raise TaskError("read credential required", 403)
        if path == TASKS:
            return 200, {"tasks": queue.list()}
        if match and not action:
            return 200, queue.info(match[1])
        raise TaskError("route not found", 404)

    body = _body(handler, 160 * 1024)
    if "instance_id" in body and body["instance_id"] != queue.instance:
        raise TaskError("instance mismatch", 403)
    if path == TASKS:
        if role != "admin":
            raise TaskError("admin credential required", 403)
        return 201, {"task": queue.create(
            requester="platform_admin", source="api", agent=body.get("agent"),
            workspace_id=body.get("workspace_id"), payload=body.get("payload"),
            idempotency_key=body.get("idempotency_key"))}
    if action in ("approve", "cancel"):
        if role != "admin":
            raise TaskError("admin credential required", 403)
        return 200, {"task": queue.moderate(match[1], action)}
    if path == TASKS + "/claim":
        if role != "connector":
            raise TaskError("connector credential required", 403)
        return 200, {"task": queue.claim(body.get("worker"), body.get("agent"), body.get("workspace_id"))}
    if action in ("start", "renew", "event", "complete", "fail"):
        if role != "connector":
            raise TaskError("connector credential required", 403)
        task = queue.update(match[1], action, body.get("worker"), body.get("run_id"),
                            result=body.get("result"), detail=body.get("detail"))
        if action in ("complete", "fail") and task["source"] == "qq":
            _notify_qq(queue, match[1])
        return 200, {"task": task}
    raise TaskError("route not found", 404)


def _messages_error(handler, status, kind, message):
    _json(handler, status, {"type": "error", "error": {"type": kind, "message": message}})


def _messages(handler):
    if handler.command != "POST":
        return _messages_error(handler, 405, "invalid_request_error", "POST required")
    token = os.environ.get("QQBOT_MESSAGES_API_KEY", "")
    auth = handler.headers.get("Authorization", "")
    key = handler.headers.get("x-api-key") or (auth[7:] if auth.startswith("Bearer ") else "")
    if not _matches(key, token):
        handler.close_connection = True
        return _messages_error(handler, 401, "authentication_error", "invalid API key")
    models = {name.strip() for name in os.environ.get("QQBOT_MESSAGES_MODELS", "").split(",") if name.strip()}
    if not models:
        handler.close_connection = True
        return _messages_error(handler, 503, "api_error", "gateway model allowlist is not configured")
    try:
        body = _body(handler, 16 * 1024 * 1024)
        unknown = sorted(body.keys() - MESSAGE_FIELDS)
        if unknown:
            raise TaskError("unsupported Messages field: " + unknown[0][:100])
        if handler.headers.get("anthropic-beta"):
            raise TaskError("anthropic-beta is not supported by this gateway")
        model = body.get("model")
        tokens = body.get("max_tokens")
        if not isinstance(model, str) or model not in models:
            raise TaskError("model not available", 404)
        if type(tokens) is not int or tokens <= 0 or not isinstance(body.get("messages"), list):
            raise TaskError("max_tokens and messages are required")
        if "stream" in body and type(body["stream"]) is not bool:
            raise TaskError("stream must be boolean")
        version = handler.headers.get("anthropic-version")
        if version and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", version):
            raise TaskError("invalid anthropic-version")
    except TaskError as err:
        return _messages_error(handler, err.status, "invalid_request_error", str(err))

    from qq_ai_providers import primary_credential

    cred = primary_credential("anthropic")
    if not cred:
        return _messages_error(handler, 503, "api_error", "Anthropic upstream is not configured")
    try:
        conn, response = anthropic.upstream(body, cred, timeout=90, version=version)
    except (OSError, ValueError, RuntimeError, HTTPException):
        return _messages_error(handler, 502, "api_error", "Anthropic upstream connection failed")
    try:
        request_id = response.getheader("request-id")
        content_type = response.getheader("Content-Type", "").lower()
        if response.status == 200 and body.get("stream") and "text/event-stream" not in content_type:
            return _messages_error(handler, 502, "api_error", "upstream did not return an event stream")
        if response.status != 200 or not body.get("stream"):
            try:
                data = anthropic.read_json(response)
            except (OSError, ValueError, HTTPException):
                return _messages_error(handler, 502, "api_error", "invalid upstream response")
            return _json(handler, response.status, data, request_id)

        handler.close_connection = True
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("X-Accel-Buffering", "no")
        handler.send_header("Connection", "close")
        if request_id:
            handler.send_header("request-id", request_id)
        handler.end_headers()
        try:
            for line in anthropic.sse_lines(response):
                handler.wfile.write(line)
                handler.wfile.flush()
        except (OSError, ValueError, HTTPException):
            # Closing the socket gives SDKs an interrupted stream; a fabricated
            # success event would acknowledge an incomplete tool/output block.
            pass
    finally:
        conn.close()


def handle(handler):
    path = urlsplit(handler.path).path
    if path == MESSAGES:
        _messages(handler)
        return True
    if path != TASKS and not path.startswith(TASKS + "/"):
        return False
    try:
        status, data = _tasks(handler, path)
    except TaskError as err:
        status, data = err.status, {"error": str(err)}
    except (sqlite3.Error, OSError):
        status, data = 503, {"error": "task store unavailable"}
    _json(handler, status, data)
    return True
