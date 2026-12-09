"""Client for the internal runtime API, without access to the Docker socket."""

import http.client
import json
import os
import re
from urllib.parse import urlsplit


def request(instance_id, action=None, backend=None):
    url = os.environ.get("QQBOT_RUNTIME_URL", "")
    token = os.environ.get("QQBOT_RUNTIME_TOKEN", "")
    if not url or not token:
        return {"ok": False, "error": "部署未启用运行时控制器"}
    if not isinstance(instance_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", instance_id):
        return {"ok": False, "error": "实例 ID 格式无效"}
    if action not in {None, "start", "stop", "restart", "remove", "logs"}:
        return {"ok": False, "error": "未知运行时操作"}
    if backend is not None and backend not in ("napcat", "snowluma"):
        return {"ok": False, "error": "无效的协议端"}
    conn = None
    try:
        target = urlsplit(url)
        if (target.scheme not in ("http", "https") or not target.hostname
                or target.username is not None or target.password is not None
                or target.path not in ("", "/") or target.query or target.fragment):
            return {"ok": False, "error": "QQBOT_RUNTIME_URL 必须是控制器 HTTP(S) 地址"}
        connection_cls = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        conn = connection_cls(target.hostname, target.port, timeout=120)
        route = "/v1/instances/" + instance_id
        headers = {"Authorization": "Bearer " + token}
        if action:
            headers["Content-Type"] = "application/json"
            conn.request("POST", route + "/" + action,
                         body=json.dumps({"backend": backend}) if backend else "{}", headers=headers)
        else:
            conn.request("GET", route, headers=headers)
        response = conn.getresponse()
        data = response.read(64 * 1024 + 1)
        if len(data) > 64 * 1024:
            return {"ok": False, "error": "运行时控制器响应过大"}
        result = json.loads(data)
        if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
            return {"ok": False, "error": "运行时控制器返回了无效响应"}
        if response.status >= 400:
            return {"ok": False, "error": result.get("error") or "运行时控制器操作失败",
                    "http_status": response.status}
        return result
    except (OSError, http.client.HTTPException, ValueError):
        return {"ok": False, "error": "运行时控制器不可用或响应无效"}
    finally:
        if conn:
            conn.close()
