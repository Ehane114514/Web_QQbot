"""Run as a separate, opt-in service with access to the Docker Unix socket."""

import hashlib
import hmac
import http.client
import json
import os
import re
import socket
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode


INSTANCE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}\Z")
NETWORK_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}\Z")
CONTAINER_ID_RE = re.compile(r"[a-f0-9]{64}\Z")
OWNER_LABEL = "io.web-qqbot.runtime.owner"
INSTANCE_LABEL = "io.web-qqbot.runtime.instance"
BACKEND_LABEL = "io.web-qqbot.runtime.backend"


@dataclass(frozen=True)
class Template:
    image: str
    ui_port: int
    ui_path: str
    mounts: tuple


TEMPLATES = {
    "napcat": Template("mlikiowa/napcat-docker:latest", 6099, "/webui", (
        ("config", "/app/napcat/config"),
        ("qq", "/app/.config/QQ"),
    )),
    "snowluma": Template("motricseven7/snowluma:latest", 5099, "/", (
        ("data", "/app/data"),
        ("config", "/app/.config"),
        ("local", "/app/.local/share"),
    )),
}


class RuntimeErrorResponse(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class DockerError(RuntimeErrorResponse):
    def __init__(self, status):
        self.docker_status = status
        super().__init__(502, "Docker Engine 操作失败（HTTP %d）" % status)


class UnixConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/var/run/docker.sock")


class DockerEngine:
    def request(self, method, path, payload=None, raw=False):
        connection = UnixConnection("localhost", timeout=15)
        try:
            body = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"Content-Type": "application/json"} if body is not None else {}
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            if response.status >= 400:
                raise DockerError(response.status)
            content = response.read(1024 * 1024 + 1)
            if len(content) > 1024 * 1024:
                raise RuntimeErrorResponse(502, "Docker Engine 响应过大")
            if raw:
                return content
            return json.loads(content) if content else {}
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise RuntimeErrorResponse(503, "无法连接 Docker Engine 或解析响应") from e
        finally:
            connection.close()


def _env_token(name, required=False):
    value = os.environ.get(name, "").strip()
    if (required or value) and not re.fullmatch(r"[a-zA-Z0-9_.~-]{16,128}", value):
        raise ValueError("%s 必须设置为 16 至 128 位 URL 安全字符" % name)
    return value


def _local_link(container, port, path):
    rows = ((container.get("NetworkSettings") or {}).get("Ports") or {}).get("%d/tcp" % port)
    for row in rows or []:
        host_port = str(row.get("HostPort", ""))
        if row.get("HostIp") == "127.0.0.1" and host_port.isdigit() and 0 < int(host_port) < 65536:
            return "http://127.0.0.1:%s%s" % (host_port, path)
    return None


def _docker_log_lines(stream):
    """Extract a small set of generic lifecycle events, without raw login or QQ data."""
    offset = 0
    data = bytearray()
    while offset + 8 <= len(stream) and stream[offset] in (1, 2) and stream[offset + 1:offset + 4] == b"\0\0\0":
        size = int.from_bytes(stream[offset + 4:offset + 8], "big")
        if size > len(stream) - offset - 8:
            break
        data.extend(stream[offset + 8:offset + 8 + size])
        offset += 8 + size
    content = (data or stream).decode("utf-8", errors="replace")
    messages = (
        (r"qr.?code|二维码|扫码", "协议端记录了扫码登录事件"),
        (r"onebot.*(?:ready|started|初始化完成)", "OneBot 适配器已初始化"),
        (r"(?:login succeeded|登录成功)", "QQ 登录成功"),
        (r"(?:listen(?:ing)? on|启动完成|started.*server)", "协议端启动了服务"),
        (r"(?:\berror\b|\bfatal\b|失败)", "协议端记录了错误，请在宿主查看容器日志"),
    )
    output = []
    for line in content.splitlines():
        for pattern, description in messages:
            if re.search(pattern, line, re.IGNORECASE):
                if not output or output[-1] != description:
                    output.append(description)
                break
    return "\n".join(output[-30:])


class Controller:
    def __init__(self, engine, instance, network):
        if not INSTANCE_RE.fullmatch(instance):
            raise ValueError("QQBOT_RUNTIME_INSTANCE_ID 格式无效")
        if not NETWORK_RE.fullmatch(network) or network in {"host", "none", "bridge"}:
            raise ValueError("QQBOT_RUNTIME_NETWORK 必须是专用 Docker 网络名")
        self.engine = engine
        self.instance = instance
        self.network = network
        self.alias = "qqbot-%s-onebot" % instance
        self.owner = hashlib.sha256(network.encode()).hexdigest()[:16]
        self.name = "%s-%s" % (self.alias, self.owner)
        self.lock = threading.Lock()
        self.napcat_webui_token = _env_token("QQBOT_NAPCAT_WEBUI_TOKEN")
        self.snowluma_vnc_password = os.environ.get("QQBOT_SNOWLUMA_VNC_PASSWORD", "")
        self.images = {}
        for backend, template in TEMPLATES.items():
            repository = template.image.rsplit(":", 1)[0]
            image = os.environ.get("QQBOT_%s_IMAGE" % backend.upper()) or template.image
            qualifier = r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}|@sha256:[a-f0-9]{64})"
            if not re.fullmatch(re.escape(repository) + qualifier, image):
                raise ValueError("协议镜像只能使用 %s 的标签或摘要" % repository)
            self.images[backend] = image

    def inspect(self):
        try:
            result = self.engine.request("GET", "/containers/%s/json" % self.name)
        except DockerError as e:
            if e.docker_status == 404:
                return None
            raise
        labels = (result.get("Config") or {}).get("Labels") or {}
        if (labels.get(OWNER_LABEL) != self.owner or labels.get(INSTANCE_LABEL) != self.instance
                or labels.get(BACKEND_LABEL) not in TEMPLATES
                or not CONTAINER_ID_RE.fullmatch(str(result.get("Id", "")))):
            raise RuntimeErrorResponse(409, "同名容器不归当前控制器管理")
        return result

    def _volume(self, backend, suffix):
        name = "%s-%s-%s" % (self.name, backend, suffix)
        labels = {OWNER_LABEL: self.owner, INSTANCE_LABEL: self.instance, BACKEND_LABEL: backend}
        path = "/volumes/" + name
        try:
            volume = self.engine.request("GET", path)
        except DockerError as e:
            if e.docker_status != 404:
                raise
            volume = self.engine.request("POST", "/volumes/create", {"Name": name, "Labels": labels})
        found = volume.get("Labels") or {}
        if volume.get("Driver") != "local" or volume.get("Options") or any(found.get(k) != v for k, v in labels.items()):
            raise RuntimeErrorResponse(409, "同名数据卷不归当前控制器管理")
        return name

    def _create(self, backend):
        if backend not in TEMPLATES:
            raise RuntimeErrorResponse(400, "选择 napcat 或 snowluma 协议端")
        template = TEMPLATES[backend]
        image = self.images[backend]
        ports = ["%d/tcp" % template.ui_port]
        host = {
            "NetworkMode": self.network,
            "RestartPolicy": {"Name": "unless-stopped"},
            "ShmSize": 1024 * 1024 * 1024,
        }
        if backend == "napcat":
            if not self.napcat_webui_token:
                raise RuntimeErrorResponse(409, "请在部署配置中设置 QQBOT_NAPCAT_WEBUI_TOKEN")
            env = ["MODE=ws", "WS_ENABLE=true", "WEBUI_TOKEN=" + self.napcat_webui_token]
        else:
            env = ["SNOWLUMA_WEBUI_HOST=0.0.0.0", "SNOWLUMA_WEBUI_PORT=5099", "TZ=Asia/Shanghai"]
            if self.snowluma_vnc_password:
                env.append("VNC_PASSWD=" + self.snowluma_vnc_password)
            ports.append("6081/tcp")
            host.update(CapAdd=["SYS_PTRACE"], SecurityOpt=["seccomp=unconfined"],
                        Ulimits=[{"Name": "nofile", "Soft": 65536, "Hard": 1048576}])
        host["PortBindings"] = {port: [{"HostIp": "127.0.0.1", "HostPort": ""}] for port in ports}
        host["Mounts"] = [{"Type": "volume", "Source": self._volume(backend, suffix), "Target": target}
                          for suffix, target in template.mounts]
        body = {
            "Image": image,
            "Env": env,
            "Labels": {OWNER_LABEL: self.owner, INSTANCE_LABEL: self.instance, BACKEND_LABEL: backend},
            "ExposedPorts": {port: {} for port in ports},
            "HostConfig": host,
            "NetworkingConfig": {"EndpointsConfig": {self.network: {"Aliases": [self.alias]}}},
        }
        try:
            self.engine.request("POST", "/containers/create?" + urlencode({"name": self.name}), body)
        except DockerError as e:
            if e.docker_status == 404:
                raise RuntimeErrorResponse(409, "镜像或专用网络不存在，请先在宿主拉取镜像并启动平台网络") from e
            raise
        container = self.inspect()
        if not container:
            raise RuntimeErrorResponse(502, "Docker 创建成功后未找到协议容器")
        return container

    def _status(self, container):
        if not container:
            return {"ok": True, "instance_id": self.instance, "status": "absent", "backend": None}
        backend = container["Config"]["Labels"][BACKEND_LABEL]
        template = TEMPLATES[backend]
        state = (container.get("State") or {}).get("Status", "unknown")
        result = {"ok": True, "instance_id": self.instance, "status": state, "backend": backend,
                  "ws_url": "ws://%s:3001" % self.alias, "container": self.name}
        if state == "running":
            result["webui_url"] = _local_link(container, template.ui_port, template.ui_path)
            result["login_url"] = (_local_link(container, 6081, "/") if backend == "snowluma"
                                   else result["webui_url"])
        return result

    def dispatch(self, instance, action=None, backend=None):
        if instance != self.instance:
            raise RuntimeErrorResponse(404, "当前控制器不管理该实例")
        if action not in {None, "start", "stop", "restart", "remove", "logs"}:
            raise RuntimeErrorResponse(404, "未知运行时操作")
        if backend is not None and (not isinstance(backend, str) or backend not in TEMPLATES):
            raise RuntimeErrorResponse(400, "无效的协议端")
        with self.lock:
            container = self.inspect()
            if action is None:
                return self._status(container)
            if not container:
                if action == "start":
                    container = self._create(backend)
                elif action in {"stop", "remove"}:
                    return self._status(None)
                else:
                    raise RuntimeErrorResponse(404, "协议容器尚未创建")
            current = self._status(container)
            if backend and backend != current["backend"]:
                raise RuntimeErrorResponse(409, "请先停止并移除当前协议容器，再选择另一协议端")
            path = "/containers/" + container["Id"]
            if action == "logs":
                log = self.engine.request("GET", path + "/logs?stdout=1&stderr=1&tail=60", raw=True)
                return {**current, "logs": _docker_log_lines(log)}
            if action == "remove":
                if current["status"] not in {"created", "exited", "dead"}:
                    raise RuntimeErrorResponse(409, "请先停止协议容器")
                self.engine.request("DELETE", path)
                return self._status(None)
            if action == "start" and current["status"] == "running":
                return current
            if action == "stop" and current["status"] in {"created", "exited", "dead"}:
                return current
            tail = "/" + action + ("?t=10" if action in {"stop", "restart"} else "")
            self.engine.request("POST", path + tail)
            return self._status(self.inspect())


class Handler(BaseHTTPRequestHandler):
    def _reply(self, status, result):
        data = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self):
        try:
            if not hmac.compare_digest(
                    self.headers.get("Authorization", "").encode("utf-8"), self.server.authorization):
                raise RuntimeErrorResponse(401, "运行时控制器认证失败")
            match = re.fullmatch(r"/v1/instances/([a-z0-9][a-z0-9-]{0,39})(?:/([a-z]+))?", self.path)
            if not match or (self.command == "GET") != (match[2] is None):
                raise RuntimeErrorResponse(404, "未知运行时路径")
            data = {}
            if self.command == "POST":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 <= length <= 1024:
                        raise ValueError
                    data = json.loads(self.rfile.read(length)) if length else {}
                    if not isinstance(data, dict) or data.keys() - {"backend"}:
                        raise ValueError
                except (ValueError, UnicodeError) as e:
                    raise RuntimeErrorResponse(400, "无效的运行时请求") from e
            result = self.server.controller.dispatch(match[1], match[2], data.get("backend"))
            self._reply(200, result)
        except RuntimeErrorResponse as e:
            self._reply(e.status, {"ok": False, "error": str(e)})

    do_GET = _handle
    do_POST = _handle

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(10)
        return connection, address


def main():
    token = _env_token("QQBOT_RUNTIME_TOKEN", required=True)
    instance = os.environ.get("QQBOT_RUNTIME_INSTANCE_ID") or os.environ.get("QQBOT_INSTANCE_ID") or "default"
    controller = Controller(DockerEngine(), instance, os.environ.get("QQBOT_RUNTIME_NETWORK", ""))
    with Server(("0.0.0.0", 8080), Handler) as server:
        server.authorization = ("Bearer " + token).encode("ascii")
        server.controller = controller
        server.serve_forever()


if __name__ == "__main__":
    main()
