"""Report SnowLuma login separately from the QQBot processes' health."""

import http.client
import json
import os


def _snowluma_webui_available(host, port):
    connection = http.client.HTTPConnection(host, port, timeout=0.8)
    try:
        connection.request("GET", "/api/ui/public")
        response = connection.getresponse()
        if response.status != 200:
            return False
        # This anonymous SnowLuma endpoint identifies its WebUI but does not
        # expose account state. The OneBot handshake supplies the other signal.
        public = json.loads(response.read(65536))
        return isinstance(public, dict) and isinstance(public.get("appearance"), dict)
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def snowluma_protocol_status(config, daemon):
    backend = config.get("protocol_backend")
    compose_host = os.environ.get("QQBOT_SNOWLUMA_STATUS_HOST")
    if backend != "snowluma" and not (backend == "external_ws" and compose_host):
        return None

    state = "stopped"
    if daemon.get("ok"):
        error = daemon.get("ws_error")
        if daemon.get("ws_connected"):
            state = "online" if (daemon.get("login") or {}).get("user_id") else "connecting"
        elif error == "authentication":
            state = "authentication_error"
        elif error == "handshake":
            state = "protocol_error"
        elif error:
            host = compose_host or config.get("snowluma_host") or "127.0.0.1"
            port = 5099 if compose_host else int(config.get("snowluma_webui_port") or 5099)
            if not _snowluma_webui_available(host, port):
                state = "snowluma_unreachable"
            elif error == "refused" and not daemon.get("ws_has_logged_in"):
                state = "waiting_qq_login"
            else:
                state = "protocol_unavailable"
        else:
            state = "connecting"
    return {"backend": "snowluma", "state": state}
