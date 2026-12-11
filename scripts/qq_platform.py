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
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Web QQBot · 登录</title>
<style>
:root{--bg:#f5f7fb;--card:#fff;--line:#e2e8f0;--ink:#0f172a;--dim:#64748b;--accent:#2563eb;--err:#dc2626}
@media (prefers-color-scheme:dark){:root{--bg:#0b1120;--card:#161f33;--line:#27344f;--ink:#f1f5f9;--dim:#94a3b8;--accent:#3b82f6;--err:#ef4444}}
*{box-sizing:border-box}
body{font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;background:var(--bg);color:var(--ink);margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:16px}
main{width:100%;max-width:400px;padding:28px;background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:0 12px 32px rgba(0,0,0,.12)}
h1{margin:0 0 6px;font-size:20px}
.sub{color:var(--dim);font-size:13px;margin:0 0 18px}
label{display:block;font-weight:600;margin-bottom:6px}
input{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);font:inherit;margin-bottom:12px}
button{width:100%;padding:10px 14px;border:0;border-radius:8px;background:var(--accent);color:#fff;font:inherit;font-weight:600;cursor:pointer}
.hint{margin-top:14px;padding-top:12px;border-top:1px solid var(--line);color:var(--dim);font-size:12px}
code{font-family:ui-monospace,monospace;background:var(--bg);padding:2px 5px;border-radius:4px}
#error{color:var(--err);min-height:18px;margin:8px 0 0;font-size:13px}
</style></head><body><main>
<h1>Web QQBot 控制台</h1>
<p class="sub">请输入管理员令牌解锁控制台会话</p>
<form id="login"><label for="token">管理员令牌</label>
<input id="token" type="password" autocomplete="current-password" placeholder="粘贴 ui_token 或 QQBOT_UI_TOKEN" required maxlength="256">
<button type="submit">登录控制台</button><p id="error" role="alert"></p></form>
<div class="hint">Docker 部署可通过 <code>docker compose exec -T app cat /data/ui_token</code> 查看令牌，或在 <code>.env</code> 中预设 <code>QQBOT_UI_TOKEN</code>。</div>
<script>document.querySelector('#login').addEventListener('submit',async e=>{
e.preventDefault();const error=document.querySelector('#error');error.textContent='';
try{const r=await fetch('/api/v1/platform/session',{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({token:document.querySelector('#token').value})});
if(r.ok){location.replace('/');return}error.textContent=r.status===429?'尝试次数过多，请稍后重试。':'管理员令牌无效。'}
catch(e){error.textContent='无法连接服务器。'}
});</script></main></body></html>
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
