"""Container administration, browser sessions and service state."""

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import tempfile
from threading import Lock
import time
from contextlib import closing
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

import qq_common as C

ROOT = C.DATA_ROOT / "platform"
DESIRED_PATH = ROOT / "desired.json"
STATUS_PATH = ROOT / "status.json"
SESSION_PATH = ROOT / "sessions.sqlite3"
SESSION_LIFETIME = 8 * 60 * 60
CSRF_HEADER = "qqbot-platform-session"
INSTANCE_ID = os.environ.get("QQBOT_INSTANCE_ID", "default")
if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", INSTANCE_ID):
    raise ValueError("Invalid QQBOT_INSTANCE_ID")
SESSION_COOKIE = f"qqbot_session_{INSTANCE_ID}"
POWER_LOCK = Lock()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as temporary:
        tmp_path = Path(temporary.name)
        try:
            json.dump(value, temporary, ensure_ascii=False)
        except BaseException:
            temporary.close()
            tmp_path.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def read_json(path, default):
    try:
        with path.open(encoding="utf-8") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else default
    except (FileNotFoundError, ValueError):
        return default


def set_power(action):
    with POWER_LOCK:
        write_json(DESIRED_PATH, {
            "running": action != "stop",
            "generation": secrets.token_hex(8),
        })


def status():
    state = read_json(STATUS_PATH, {})
    wanted = read_json(DESIRED_PATH, {"generation": "initial"})
    ready = (time.time() - state.get("updated_at", 0) < 10
             and state.get("generation") == wanted.get("generation")
             and state.get("ready", False))
    return {**state, "ok": bool(ready), "instance_id": INSTANCE_ID}


def _session_connection():
    ROOT.mkdir(parents=True, exist_ok=True)
    database = sqlite3.connect(SESSION_PATH, timeout=5)
    database.execute("CREATE TABLE IF NOT EXISTS sessions "
                     "(digest TEXT PRIMARY KEY, expires INTEGER NOT NULL)")
    return database


def _session_id(handler):
    cookies = SimpleCookie()
    try:
        cookies.load(handler.headers.get("Cookie", ""))
    except CookieError:
        return ""
    token = cookies[SESSION_COOKIE].value if SESSION_COOKIE in cookies else ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return ""
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def session_authed(handler):
    digest = _session_id(handler)
    if not digest:
        return False
    with closing(_session_connection()) as database:
        return database.execute(
            "SELECT 1 FROM sessions WHERE digest=? AND expires>?",
            (digest, int(time.time())),
        ).fetchone() is not None


def browser_authed(handler):
    if handler.command not in {"GET", "HEAD"}:
        if handler.headers.get("X-UI-Token") != CSRF_HEADER:
            return False
        origin = handler.headers.get("Origin")
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme not in {"http", "https"} or parsed.netloc != handler.headers.get("Host"):
                return False
    return session_authed(handler)


def _set_cookie(handler, token, max_age):
    secure = "; Secure" if os.environ.get("QQBOT_SECURE_COOKIE") == "1" else ""
    handler.send_header("Set-Cookie", f"{SESSION_COOKIE}={token}; Path=/; "
                        f"Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}")


LOGIN_PAGE = """<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Web QQBot</title>
<style>body{font:1rem system-ui;background:#f4f6fa;color:#172334;margin:0}main{max-width:24rem;margin:12vh auto;padding:2rem;background:white;border-radius:.75rem}label{display:block;margin-bottom:.5rem}input{width:95%;padding:.6rem;margin-bottom:.75rem}button{padding:.5rem 1rem}p{line-height:1.5}</style>
<main><h1>Web QQBot</h1><form id="login"><label for="token">管理员令牌</label>
<input id="token" type="password" autocomplete="current-password" required maxlength="256">
<button>登录</button><p id="error" role="alert"></p></form>
<script>document.querySelector('#login').addEventListener('submit',async e=>{
e.preventDefault();const error=document.querySelector('#error');
try{const r=await fetch('/api/v1/platform/session',{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({token:document.querySelector('#token').value})});
if(r.ok){location.replace('/');return}error.textContent=r.status===429?'尝试次数过多，请稍后重试。':'管理员令牌无效。'}
catch(e){error.textContent='无法连接服务器。'}
});</script></main></html>
""".encode("utf-8")


def session_route(handler, body, admin_token):
    # Limit guesses without storing a password or browser token.
    with _ATTEMPT_LOCK:
        now = time.monotonic()
        if now - _ATTEMPTS[0] > 60:
            _ATTEMPTS[:] = [now, 0]
        if _ATTEMPTS[1] >= 20:
            return handler._reply(429, {"ok": False, "error": "Try again shortly."})
        supplied = body.get("token")
        if not isinstance(supplied, str) or not hmac.compare_digest(
            supplied.strip().encode("utf-8"), admin_token.encode("utf-8")
        ):
            _ATTEMPTS[1] += 1
            return handler._reply(401, {"ok": False, "error": "Invalid administrator token."})
    origin = handler.headers.get("Origin")
    if origin and urlsplit(origin).netloc != handler.headers.get("Host"):
        return handler._reply(403, {"ok": False, "error": "Invalid origin."})
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    now = int(time.time())
    with closing(_session_connection()) as database, database:
        database.execute("DELETE FROM sessions WHERE expires<=? OR digest=?", (now, _session_id(handler)))
        database.execute("INSERT INTO sessions VALUES (?, ?)", (digest, now + SESSION_LIFETIME))
    handler.send_response(204)
    _set_cookie(handler, token, SESSION_LIFETIME)
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()


_ATTEMPT_LOCK = Lock()
_ATTEMPTS = [0.0, 0]


def logout(handler):
    with closing(_session_connection()) as database, database:
        database.execute("DELETE FROM sessions WHERE digest=?", (_session_id(handler),))
    handler.send_response(204)
    _set_cookie(handler, "", 0)
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()


def runtime_status(action=None, backend=None):
    if not os.environ.get("QQBOT_RUNTIME_URL"):
        return {"ok": False, "enabled": False,
                "error": "未启用容器控制器，请通过 Compose 管理协议容器。"}
    repo = str(Path(__file__).resolve().parent.parent)
    if repo not in sys.path:
        sys.path.insert(0, repo)
    from runtime.client import request

    try:
        response = request(INSTANCE_ID, action=action, backend=backend)
    except (OSError, RuntimeError, ValueError):
        return {"ok": False, "enabled": True, "error": "无法连接协议容器控制器。"}
    return {"enabled": True, **response}
