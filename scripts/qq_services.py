#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_services.py — 组件生命周期与协议框架管理（Web 控制台 / 启动器共用）。"""

import errno
import glob
import hmac
import http.client
import json
import os
import pathlib
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.parse

import qq_common as C

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PY_EXE = sys.executable
SERVICE_PROBE_PREFIX = "/_qqbot/health/"
SERVICE_PORT_KEYS = {
    "ui": ("ui_port",),
    "daemon": ("daemon_port",),
    "agent": ("agent_admin_port",),
    "mock": ("mock_api_port", "mock_ws_port"),
}
SERVICE_LABELS = {"ui": "管理台", "daemon": "daemon", "agent": "agent", "mock": "内置 OneBot 沙盒模拟器"}


def port_open(port):
    s = socket.socket()
    s.settimeout(1.0)
    try:
        s.connect(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def http_json(port, method, path, body=None, timeout=6, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"} if payload else {}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=payload, headers=hdrs)
        return json.loads(conn.getresponse().read().decode("utf-8"))
    finally:
        conn.close()


def read_token_file(name):
    try:
        return (C.DATA_ROOT / name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _service_proof(token, kind, nonce, pid, ws_port):
    directory = os.path.normcase(os.path.realpath(C.DATA_DIR))
    payload = f"{kind}:{nonce}:{pid}:{ws_port}:{directory}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), payload, "sha256").hexdigest()


def service_probe(path, kind, ws_port=0):
    """证明当前监听属于这一数据目录，不把控制令牌发给端口上的未知服务。"""
    nonce = path.removeprefix(SERVICE_PROBE_PREFIX)
    if nonce == path or not re.fullmatch(r"[0-9a-f]{32}", nonce):
        return None
    token = read_token_file("token")
    if not token:
        return {}
    pid = os.getpid()
    return {"pid": pid, "proof": _service_proof(token, kind, nonce, pid, ws_port)}


def service_ports(kind, cfg):
    return tuple(int(cfg[key]) for key in SERVICE_PORT_KEYS[kind])


def identify_service(conn, kind, ws_port=0):
    token = read_token_file("token")
    if not token:
        return None
    nonce = secrets.token_hex(16)
    try:
        conn.request("GET", SERVICE_PROBE_PREFIX + nonce)
        response = conn.getresponse()
        if response.status != 200:
            return None
        data = json.loads(response.read(1024))
        if not isinstance(data, dict):
            return None
        pid, proof = data.get("pid"), data.get("proof")
        if type(pid) != int or pid <= 0 or not isinstance(proof, str) or not proof.isascii():
            return None
        expected = _service_proof(token, kind, nonce, pid, ws_port)
        return pid if hmac.compare_digest(proof, expected) else None
    except (OSError, http.client.HTTPException, ValueError):
        return None


def service_pid(kind, cfg, timeout=0.4):
    ports = service_ports(kind, cfg)
    conn = http.client.HTTPConnection("127.0.0.1", ports[0], timeout=timeout)
    try:
        return identify_service(conn, kind, ports[1] if kind == "mock" else 0)
    finally:
        conn.close()


def worker_components(cfg):
    return ("mock", "daemon", "agent") if protocol_backend(cfg) == "mock" else ("daemon", "agent")


def set_listener_options(sock):
    if os.name == "nt":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def _port_error(host, port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            set_listener_options(probe)
            probe.bind((host, port))
            probe.listen()
    except OSError as error:
        if error.errno in (errno.EADDRINUSE, 10048) or (error.errno == 10013 and port_open(port)):
            return f"端口 {port} 已被其他进程占用"
        return f"端口 {port} 无法绑定（{error}）"
    return ""


def startup_port_errors(cfg, components, *, allow_running=True, ui_bind="127.0.0.1"):
    errors = []
    assigned = {}
    for kind in components:
        conflicts = []
        for port in service_ports(kind, cfg):
            label = SERVICE_LABELS[kind]
            if port in assigned:
                errors.append((kind, f"{label} 启动失败：端口 {port} 与 {assigned[port]} 配置重复"))
                continue
            assigned[port] = label
            error = _port_error(ui_bind if kind == "ui" else "127.0.0.1", port)
            if error:
                conflicts.append((kind, f"{label} 启动失败：{error}"))
        if conflicts and not (allow_running and service_pid(kind, cfg)):
            errors.extend(conflicts)
    return errors


def write_token_file(name, value):
    p = C.DATA_ROOT / name
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{name}.qqbot.tmp")
    tmp.write_text(str(value).strip(), encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(str(tmp), 0o600)
        except OSError:
            pass
    os.replace(str(tmp), str(p))


def _ensure_token(name, min_len=16, env_var=None):
    if env_var:
        env_val = os.environ.get(env_var, "").strip()
        if len(env_val) >= 8:
            if read_token_file(name) != env_val:
                try:
                    write_token_file(name, env_val)
                except OSError:
                    pass
            return env_val
    cur = read_token_file(name)
    if len(cur) >= min_len:
        return cur
    tok = secrets.token_hex(16)
    try:
        write_token_file(name, tok)
    except OSError:
        return tok
    return tok


def ensure_ui_token():
    """确保 ui_token 存在；若设置 QQBOT_UI_TOKEN（>=8位）则同步并以其为准。"""
    return _ensure_token("ui_token", min_len=24, env_var="QQBOT_UI_TOKEN")


def ensure_ctl_token():
    """确保内部控制令牌（data/token）存在且非空。"""
    return _ensure_token("token", min_len=16)


def ensure_ws_token(path=None):
    """确保 OneBot WS 令牌存在且非空。path 供离线测试注入。"""
    if path is None:
        return _ensure_token("ws_token", min_len=1)
    p = pathlib.Path(path)
    try:
        t = p.read_text(encoding="utf-8").strip()
        if t:
            return t
    except OSError:
        pass
    t = secrets.token_hex(16)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".qqbot.tmp")
        tmp.write_text(t, encoding="utf-8")
        os.replace(str(tmp), str(p))
    except OSError:
        return t
    return t


def _spawn(script, args, log_name):
    """以参数列表启动组件脚本，stdout/stderr 追加重定向到数据目录日志。"""
    log_path = pathlib.Path(C.logs_dir()) / log_name
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if log_path.exists() and log_path.stat().st_size > 20 * 1024 * 1024:
            old = log_path.with_suffix(".log.old")
            old.unlink(missing_ok=True)
            log_path.replace(old)
    except OSError:
        pass
    # 子进程切换到脚本目录后，仍使用启动器解析出的数据目录。
    env = dict(os.environ, QQBOT_DATA_DIR=C.DATA_DIR)
    with open(log_path, "a", encoding="utf-8", errors="replace") as logf:
        return subprocess.Popen(
            [PY_EXE, script] + args,
            cwd=C.SCRIPTS_DIR,
            env=env,
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=(os.name != "nt"),
            creationflags=CREATE_NO_WINDOW,
        )


def wait_port_closed(port, timeout_sec, step=0.25):
    deadline = time.time() + max(0.5, float(timeout_sec))
    while time.time() < deadline:
        if not port_open(port):
            return True
        time.sleep(step)
    return not port_open(port)


# ---------------- 进程清理（退出时兜底） ----------------

_PROC_MARKERS = {
    "ui": ("qq_admin_ui.py",),
    "daemon": ("qq_daemon.py",),
    "agent": ("qq_bot_agent.py",),
    "mock": ("mock_onebot.py",),
}


def _ps_lines(script, timeout=15):
    if os.name != "nt":
        return []
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        return (r.stdout or "").splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def _linux_pids_on_port(port):
    port = int(port)
    pids = []
    for cmd, pat in (
        (["ss", "-ltnp", f"sport = :{port}"], r"pid=(\d+)"),
        (["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], r"^\s*(\d+)\s*$"),
    ):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            for m in re.finditer(pat, r.stdout or "", re.M):
                pid = int(m.group(1))
                if pid > 0 and pid not in pids:
                    pids.append(pid)
            if pids:
                return pids
        except (OSError, subprocess.SubprocessError):
            pass
    # /proc/net/tcp 纯标准库兜底
    target_hex = f"{port:04X}"
    inodes = set()
    for netf in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(netf, "r", encoding="utf-8") as f:
                for ln in f.readlines()[1:]:
                    cols = ln.split()
                    if len(cols) >= 10 and cols[3] == "0A" and cols[1].upper().endswith(":" + target_hex):
                        inodes.add(cols[9])
        except OSError:
            continue
    if inodes and os.path.isdir("/proc"):
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            fd_dir = f"/proc/{entry}/fd"
            try:
                for fd in os.listdir(fd_dir):
                    try:
                        link = os.readlink(f"{fd_dir}/{fd}")
                    except OSError:
                        continue
                    if any(f"socket:[{ino}]" in link for ino in inodes):
                        pid = int(entry)
                        if pid not in pids:
                            pids.append(pid)
            except OSError:
                continue
    return pids


def pids_on_port(port):
    port = int(port)
    if os.name != "nt":
        return _linux_pids_on_port(port)
    pids = []
    for ln in _ps_lines(
        f"Get-NetTCPConnection -State Listen -LocalPort {port} -ErrorAction SilentlyContinue "
        "| Select-Object -ExpandProperty OwningProcess",
        timeout=12,
    ):
        s = ln.strip()
        if s.isdigit() and int(s) > 0 and int(s) not in pids:
            pids.append(int(s))
    return pids


def _proc_cmdlines(pids):
    if not pids:
        return {}
    if os.name != "nt":
        rows = {}
        for p in pids:
            pid = int(p)
            try:
                raw = pathlib.Path(f"/proc/{pid}/cmdline").read_bytes()
                rows[pid] = raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
                if rows[pid]:
                    continue
            except OSError:
                pass
            try:
                r = subprocess.run(["ps", "-p", str(pid), "-o", "args="],
                                   capture_output=True, text=True, timeout=5)
                if r.stdout:
                    rows[pid] = r.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        return rows
    ids = ",".join(str(int(p)) for p in pids)
    script = (
        f"Get-CimInstance Win32_Process | Where-Object {{ $_.ProcessId -in @({ids}) }} "
        "| ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"
    )
    rows = {}
    for ln in _ps_lines(script, timeout=15):
        pid_s, _, cmd = ln.partition("\t")
        if pid_s.strip().isdigit():
            rows[int(pid_s.strip())] = cmd.strip()
    return rows


def _kill_pid(pid, tree=False):
    pid = int(pid)
    if os.name != "nt":
        if tree and os.path.isdir("/proc"):
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                try:
                    st = pathlib.Path(f"/proc/{entry}/stat").read_text(encoding="utf-8")
                    after = st.rsplit(")", 1)[-1].split()
                    if len(after) >= 2 and int(after[1]) == pid:
                        os.kill(int(entry), signal.SIGTERM)
                except (OSError, ValueError):
                    continue
        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(8):
                time.sleep(0.15)
                try:
                    os.kill(pid, 0)
                except OSError:
                    return True
            os.kill(pid, signal.SIGKILL)
            return True
        except ProcessLookupError:
            return True
        except OSError:
            return False
    args = ["taskkill", "/PID", str(pid)] + (["/T"] if tree else []) + ["/F"]
    try:
        return subprocess.run(args, capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _force_stop_port(port, kind, expected_pid, timeout=6):
    if expected_pid not in pids_on_port(port):
        return False
    markers = tuple(m.lower() for m in _PROC_MARKERS.get(kind, ()))
    cmd = str(_proc_cmdlines([expected_pid]).get(expected_pid) or "").lower()
    if not any(marker in cmd for marker in markers):
        return False
    return _kill_pid(expected_pid, tree=(kind != "ui")) and wait_port_closed(port, timeout)


# ---------------- 组件启停 ----------------

def _ensure_component(kind, cfg, script, args, log_name, timeout):
    label = SERVICE_LABELS[kind]
    if service_pid(kind, cfg):
        return True, f"{label} 已在运行"
    errors = startup_port_errors(cfg, (kind,))
    if errors:
        return False, errors[0][1]
    try:
        proc = _spawn(script, args, log_name)
    except OSError as error:
        return False, f"{label} 启动失败：{error}"
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        if service_pid(kind, cfg) == proc.pid:
            return True, f"{label} 已启动"
        time.sleep(0.2)
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if service_pid(kind, cfg):
        return True, f"{label} 已在运行"
    errors = startup_port_errors(cfg, (kind,))
    if errors:
        return False, errors[0][1]
    return False, f"{label} 启动失败（看 logs/{log_name}）"


def ensure_ui(cfg, parent_pid=None):
    ensure_ui_token()
    ensure_ctl_token()
    args = ["--port", str(cfg["ui_port"]), "--daemon-port", str(cfg["daemon_port"]),
            "--agent-port", str(cfg["agent_admin_port"])]
    if parent_pid:
        args += ["--parent-pid", str(int(parent_pid))]
    return _ensure_component("ui", cfg, "qq_admin_ui.py", args, "ui.log", 12)[1]


def stop_ui(cfg=None, timeout=8):
    return _stop_http_component(cfg or C.load_app_config(), "/api/shutdown", "ui", timeout)


def ensure_mock(cfg):
    ensure_ctl_token()
    api_port, ws_port = service_ports("mock", cfg)
    args = ["--ws-port", str(ws_port), "--api-port", str(api_port)]
    ok, message = _ensure_component("mock", cfg, "mock_onebot.py", args, "mock_onebot.log", 8)
    return ok, f"{message}（WS :{ws_port} / API :{api_port}）" if ok else message


def stop_mock(cfg=None):
    cfg = cfg or C.load_app_config()
    api_port, ws_port = service_ports("mock", cfg)
    pid = service_pid("mock", cfg)
    if not pid:
        if port_open(api_port) or port_open(ws_port):
            return f"沙盒模拟器停止失败（端口 {api_port}/{ws_port} 上的监听不属于本实例）"
        return "沙盒模拟器未在运行"
    try:
        headers = {"X-QQBot-Token": read_token_file("token")}
        http_json(api_port, "POST", "/shutdown", {}, timeout=2, headers=headers)
    except (OSError, http.client.HTTPException, ValueError):
        pass
    if wait_port_closed(api_port, 3) or _force_stop_port(api_port, "mock", pid):
        return "沙盒模拟器已停止"
    return f"沙盒模拟器停止失败（端口 {api_port}/{ws_port} 仍被占用）"


def ensure_daemon(cfg):
    ws_token = "" if os.environ.get("QQBOT_ONEBOT_TOKEN", "").strip() else ensure_ws_token()
    ctl_token = read_token_file("token") or ensure_ctl_token()
    args = [
        "--ws-url", protocol_ws_url(cfg),
        "--ws-token", ws_token,
        "--port", str(cfg["daemon_port"]),
        "--ctl-token", ctl_token,
    ]
    return _ensure_component("daemon", cfg, "qq_daemon.py", args, "daemon.log", 20)[1]


def ensure_agent(cfg):
    ensure_ctl_token()
    args = ["--port", str(cfg["daemon_port"]), "--admin-port", str(cfg["agent_admin_port"])]
    return _ensure_component("agent", cfg, "qq_bot_agent.py", args, "agent.log", 20)[1]


def _stop_http_component(cfg, path, kind, timeout=8):
    label = SERVICE_LABELS[kind]
    port = service_ports(kind, cfg)[0]
    pid = service_pid(kind, cfg)
    if not pid:
        if port_open(port):
            return f"{label} 停止失败（端口 {port} 上的监听不属于本实例）"
        return f"{label} 未在运行"
    token_file, header = ("ui_token", "X-UI-Token") if kind == "ui" else ("token", "X-QQBot-Token")
    try:
        http_json(port, "POST", path, {}, headers={header: read_token_file(token_file)})
    except Exception:
        pass
    if wait_port_closed(port, timeout):
        return f"{label} 已停止"
    if _force_stop_port(port, kind, pid):
        return f"{label} 未响应关闭指令，已强制结束"
    return f"{label} 停止失败（端口 {port} 仍被占用）"


def stop_agent(cfg):
    return _stop_http_component(cfg, "/admin/shutdown", "agent")


def stop_daemon(cfg):
    return _stop_http_component(cfg, "/shutdown", "daemon")


# ======================= 协议框架注册表 =======================

PROTOCOL_BACKENDS = {
    "snowluma": {
        "title": "VNC + SnowLuma（Linux QQ + noVNC 远程桌面 · 推荐）",
        "status": "活跃维护（TomyJan/SnowLuma 容器化远程协议）",
        "maintained": True,
        "mechanism": "Linux QQ + Xvfb + VNC/noVNC (:6081) + SnowLuma WebUI (:5099) + OneBot v11 WS (:3001)，跨容器图片/语音自动 Base64 编解码",
        "pros": [
            "浏览器直连 noVNC 远程桌面扫码登录与处理滑块验证，真 Linux QQ 客户端风控更稳",
            "独立 SnowLuma WebUI (:5099) 管理节点与连接",
            "支持本机 Docker Compose 一键启停，也支持连接远程 SnowLuma 实例",
            "自动启用跨容器 Base64 富媒体通道，无需宿主同路径挂载",
        ],
        "cons": ["图形桌面容器需约 500MB–1GB 内存（建议 shm_size >= 1GB）"],
        "capabilities": {"notice": True, "emoji_like": True, "image_fetch": True, "group_admin": True},
    },
    "external_ws": {
        "title": "通用外部 OneBot v11（NapCat Docker / Lagrange / Shamrock）",
        "status": "跨平台通用标准模式",
        "maintained": True,
        "mechanism": "连接任意外部 OneBot v11 正向 WebSocket 服务（默认 ws://127.0.0.1:3001）",
        "pros": [
            "兼容 NapCat Docker、Lagrange、Shamrock 等任意标准 OneBot v11 协议端",
            "协议端未启动时机器人大脑与 Web 沙盒仍可独立启动联调",
        ],
        "cons": ["需独立运行外部协议端容器或进程"],
        "capabilities": {"notice": True, "emoji_like": True, "image_fetch": True, "group_admin": True},
    },
    "mock": {
        "title": "Web 沙盒模拟器（免 QQ 体验与调试）",
        "status": "内置零配置模拟服务端",
        "maintained": True,
        "mechanism": "自动拉起内置 MockOneBot WS 服务端（无需登录真实 QQ 即可全链路测试对话、记忆、生图、工具与插件）",
        "pros": [
            "零风控、免扫码、秒级启动，适合调试人设、模型接口与 Agent 联动",
            "Web 控制台直接模拟群聊 @、私聊指令与结果查看",
        ],
        "cons": ["仅在本机沙盒内收发消息，不连接真实 QQ"],
        "capabilities": {"notice": True, "emoji_like": True, "image_fetch": True, "group_admin": True},
    },
}


def protocol_backend(cfg):
    pb = str((cfg or {}).get("protocol_backend") or "snowluma").strip().lower()
    return pb if pb in PROTOCOL_BACKENDS else "snowluma"


def protocol_ws_port(cfg):
    pb = protocol_backend(cfg)
    if pb == "mock":
        return int(cfg.get("mock_ws_port") or 3300)
    custom = str(cfg.get("onebot_ws_url") or "").strip()
    if custom:
        u = urllib.parse.urlsplit(custom if "://" in custom else "ws://" + custom)
        if u.port:
            return int(u.port)
    if pb == "snowluma":
        return int(cfg.get("snowluma_ws_port") or 3001)
    return int(cfg.get("napcat_ws_port") or 3001)


def protocol_ws_url(cfg):
    pb = protocol_backend(cfg)
    if pb == "mock":
        return "ws://127.0.0.1:%d" % int(cfg.get("mock_ws_port") or 3300)
    custom = str(cfg.get("onebot_ws_url") or "").strip()
    if custom:
        return custom if custom.startswith(("ws://", "wss://")) else ("ws://" + custom)
    if pb == "snowluma":
        host = str(cfg.get("snowluma_host") or "127.0.0.1").strip() or "127.0.0.1"
        return "ws://%s:%d" % (host, int(cfg.get("snowluma_ws_port") or 3001))
    return "ws://127.0.0.1:%d" % int(cfg.get("napcat_ws_port") or 3001)


def backend_meta(cfg):
    return PROTOCOL_BACKENDS[protocol_backend(cfg)]


# ---------------- VNC + SnowLuma 容器与远程节点管理 ----------------

def ensure_snowluma_vnc_passwd(cfg=None):
    cfg = cfg or C.load_app_config()
    pw = str(cfg.get("snowluma_vnc_passwd") or "").strip()
    if pw:
        return pw
    pw = "agy_" + secrets.token_hex(4)
    cfg["snowluma_vnc_passwd"] = pw
    try:
        C.save_app_config(cfg)
    except Exception:
        pass
    return pw


def tcp_reachable(host, port, timeout=0.8):
    try:
        with socket.create_connection((str(host or "127.0.0.1"), int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def snowluma_compose_dir():
    return C.DATA_ROOT / "snowluma"


def _snowluma_params(cfg=None):
    cfg = cfg or C.load_app_config()
    return {
        "vnc_pw": ensure_snowluma_vnc_passwd(cfg),
        "ws_tok": ensure_ws_token(),
        "img": str(cfg.get("snowluma_image") or "motricseven7/snowluma:latest").strip(),
        "cname": str(cfg.get("snowluma_container") or "agy-snowluma").strip(),
        "ws_port": int(cfg.get("snowluma_ws_port") or 3001),
        "http_port": int(cfg.get("snowluma_http_port") or 3000),
        "webui_port": int(cfg.get("snowluma_webui_port") or 5099),
        "novnc_port": int(cfg.get("snowluma_novnc_port") or 6081),
        "tz": str(cfg.get("timezone") or "Asia/Shanghai").strip(),
        "uid": os.getuid() if hasattr(os, "getuid") else 1000,
        "gid": os.getgid() if hasattr(os, "getgid") else 1000,
    }


def snowluma_compose_yaml(cfg=None):
    p = _snowluma_params(cfg)
    return (
        "services:\n"
        "  snowluma:\n"
        f"    image: {p['img']}\n"
        f"    container_name: {p['cname']}\n"
        "    restart: unless-stopped\n"
        "    shm_size: 1gb\n"
        "    cap_add:\n"
        "      - SYS_PTRACE\n"
        "    security_opt:\n"
        "      - seccomp=unconfined\n"
        "    environment:\n"
        f"      VNC_PASSWD: \"{p['vnc_pw']}\"\n"
        f"      SNOWLUMA_UID: \"{p['uid']}\"\n"
        f"      SNOWLUMA_GID: \"{p['gid']}\"\n"
        "      SNOWLUMA_WEBUI_HOST: \"0.0.0.0\"\n"
        f"      SNOWLUMA_WEBUI_PORT: \"{p['webui_port']}\"\n"
        f"      ONEBOT_ACCESS_TOKEN: \"{p['ws_tok']}\"\n"
        f"      TZ: \"{p['tz']}\"\n"
        "      SNOWLUMA_SCREEN: \"1366x768x24\"\n"
        "      SNOWLUMA_QQ_FLAGS: \"--disable-gpu --disable-software-rasterizer --disable-gpu-compositing\"\n"
        "    ports:\n"
        f"      - \"127.0.0.1:{p['novnc_port']}:6081\"\n"
        f"      - \"127.0.0.1:{p['webui_port']}:{p['webui_port']}\"\n"
        f"      - \"127.0.0.1:{p['http_port']}:3000\"\n"
        f"      - \"127.0.0.1:{p['ws_port']}:3001\"\n"
        "    volumes:\n"
        "      - ./data:/app/data\n"
        "      - ./config:/app/.config\n"
        "      - ./local:/app/.local/share\n"
    )


def snowluma_docker_run_cmd(cfg=None):
    p = _snowluma_params(cfg)
    base = str(snowluma_compose_dir())
    return (
        f"docker run -d --name {p['cname']} --restart unless-stopped --shm-size=1g "
        f"--cap-add=SYS_PTRACE --security-opt seccomp=unconfined "
        f"-e VNC_PASSWD='{p['vnc_pw']}' -e SNOWLUMA_WEBUI_HOST=0.0.0.0 "
        f"-e SNOWLUMA_WEBUI_PORT={p['webui_port']} -e ONEBOT_ACCESS_TOKEN='{p['ws_tok']}' -e TZ='{p['tz']}' "
        f"-p 127.0.0.1:{p['novnc_port']}:6081 -p 127.0.0.1:{p['webui_port']}:{p['webui_port']} "
        f"-p 127.0.0.1:{p['http_port']}:3000 -p 127.0.0.1:{p['ws_port']}:3001 "
        f"-v '{base}/data:/app/data' -v '{base}/config:/app/.config' -v '{base}/local:/app/.local/share' "
        f"{p['img']}"
    )


def snowluma_write_compose(cfg=None):
    cfg = cfg or C.load_app_config()
    d = snowluma_compose_dir()
    for sub in ("data", "config", "local"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    yml_path = d / "docker-compose.yml"
    yml_path.write_text(snowluma_compose_yaml(cfg), encoding="utf-8")
    return str(yml_path)


def _extract_snowluma_webui_pwd(logs_text):
    for pat in (
        r"(?:WebUI|webui|Initial|initial|Admin|admin)[^\n:：]{0,24}(?:Password|password|Token|token|密码|密钥)\s*[:：=]\s*([A-Za-z0-9_\-!@#$%^&*.]{4,64})",
        r"(?:password|token)\s*[:=]\s*([A-Za-z0-9_\-]{6,64})",
    ):
        hits = re.findall(pat, str(logs_text or ""))
        if hits:
            return hits[-1]
    return ""


def snowluma_sync_ws_token(cfg=None):
    """从 SnowLuma 容器配置目录读取实际 wsServers accessToken 并同步至 ws_token。"""
    cfg = cfg or C.load_app_config()
    if protocol_backend(cfg) != "snowluma":
        return False, "当前非 SnowLuma 模式"
    ws_port = int(cfg.get("snowluma_ws_port") or 3001)
    cfg_dir = snowluma_compose_dir() / "data" / "config"
    if not cfg_dir.is_dir():
        return False, "SnowLuma 配置目录尚未生成"
    cands = sorted(cfg_dir.glob("onebot_*.json")) + [cfg_dir / "onebot.json"]
    for fp in cands:
        if not fp.is_file():
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for srv in ((data.get("networks") or {}).get("wsServers") or []):
            if not isinstance(srv, dict):
                continue
            if int(srv.get("port") or 3001) == ws_port and str(srv.get("accessToken") or "").strip():
                tok = str(srv["accessToken"]).strip()
                if read_token_file("ws_token") != tok:
                    write_token_file("ws_token", tok)
                return True, f"已同步 SnowLuma WS Token（来源 {fp.name}）"
    return False, "未在 SnowLuma 配置中找到匹配的 wsServers accessToken"


def snowluma_status(cfg=None):
    cfg = cfg or C.load_app_config()
    host = str(cfg.get("snowluma_host") or "127.0.0.1").strip() or "127.0.0.1"
    p = _snowluma_params(cfg)
    docker_bin = shutil.which("docker")
    container_state = "not_found"
    webui_hint_pwd = ""
    if docker_bin and host in ("127.0.0.1", "localhost"):
        try:
            r = subprocess.run([docker_bin, "inspect", "-f", "{{.State.Status}}", p["cname"]],
                               capture_output=True, text=True, timeout=4, creationflags=CREATE_NO_WINDOW)
            if r.returncode == 0 and r.stdout.strip():
                container_state = r.stdout.strip()
                rl = subprocess.run([docker_bin, "logs", "--tail", "120", p["cname"]],
                                    capture_output=True, text=True, errors="replace", timeout=4,
                                    creationflags=CREATE_NO_WINDOW)
                webui_hint_pwd = _extract_snowluma_webui_pwd((rl.stdout or "") + "\n" + (rl.stderr or ""))
        except (OSError, subprocess.SubprocessError):
            pass
    return {
        "ok": True,
        "host": host,
        "ws_port": p["ws_port"],
        "http_port": p["http_port"],
        "webui_port": p["webui_port"],
        "novnc_port": p["novnc_port"],
        "ws_online": tcp_reachable(host, p["ws_port"]),
        "webui_online": tcp_reachable(host, p["webui_port"]),
        "novnc_online": tcp_reachable(host, p["novnc_port"]),
        "ws_url": protocol_ws_url(cfg),
        "webui_url": f"http://{host}:{p['webui_port']}",
        "novnc_url": f"http://{host}:{p['novnc_port']}/vnc.html?autoconnect=true&resize=scale",
        "vnc_passwd": p["vnc_pw"],
        "ws_token": p["ws_tok"],
        "docker_available": bool(docker_bin),
        "container_name": p["cname"],
        "container_state": container_state,
        "webui_init_pwd": webui_hint_pwd,
        "compose_path": str(snowluma_compose_dir() / "docker-compose.yml"),
        "compose_yaml": snowluma_compose_yaml(cfg),
        "docker_run_cmd": snowluma_docker_run_cmd(cfg),
    }


def _first_free_port(start_port, span=20):
    p = int(start_port)
    for cand in range(p, p + span):
        if not port_open(cand):
            return cand
    return p


def _ensure_snowluma_image_tag(docker_bin, img):
    try:
        chk = subprocess.run([docker_bin, "image", "inspect", img],
                             capture_output=True, text=True, timeout=4, creationflags=CREATE_NO_WINDOW)
        if chk.returncode == 0:
            return
        repo = img.split(":")[0]
        lst = subprocess.run([docker_bin, "images", "--format", "{{.ID}}", repo],
                             capture_output=True, text=True, timeout=4, creationflags=CREATE_NO_WINDOW)
        ids = [x.strip() for x in (lst.stdout or "").splitlines() if x.strip()]
        if ids:
            subprocess.run([docker_bin, "tag", ids[0], img],
                           capture_output=True, text=True, timeout=4, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        pass


def snowluma_docker_action(cfg=None, action="up"):
    cfg = cfg or C.load_app_config()
    docker_bin = shutil.which("docker")
    cname = str(cfg.get("snowluma_container") or "agy-snowluma").strip()
    if action == "up" and docker_bin:
        img = str(cfg.get("snowluma_image") or "motricseven7/snowluma:latest").strip()
        _ensure_snowluma_image_tag(docker_bin, img)
        # 若容器未运行且目标端口已被本机其他进程占用，自动顺延到下一个空闲端口
        st_chk = subprocess.run([docker_bin, "inspect", "-f", "{{.State.Running}}", cname],
                                capture_output=True, text=True, timeout=4, creationflags=CREATE_NO_WINDOW)
        running = (st_chk.returncode == 0 and st_chk.stdout.strip() == "true")
        if not running:
            changed = False
            for k, dft in (("snowluma_novnc_port", 6081), ("snowluma_webui_port", 5099),
                           ("snowluma_http_port", 3000), ("snowluma_ws_port", 3001)):
                cur_p = int(cfg.get(k) or dft)
                if port_open(cur_p):
                    cfg[k] = _first_free_port(cur_p + 1)
                    changed = True
            if changed:
                cfg = C.save_app_config(cfg)
    yml_file = snowluma_write_compose(cfg)
    if action == "write_compose":
        return {"ok": True, "compose_path": yml_file, "message": f"已生成 {yml_file}"}
    if not docker_bin:
        return {"ok": False, "error": "当前环境未检测到 docker 命令"}
    try:
        if action == "up":
            r = subprocess.run([docker_bin, "compose", "-f", yml_file, "up", "-d"],
                               cwd=str(snowluma_compose_dir()), capture_output=True, text=True,
                               timeout=180, creationflags=CREATE_NO_WINDOW)
            if r.returncode != 0:
                return {"ok": False, "error": ((r.stderr or r.stdout or "docker compose up 失败").strip())[:400]}
            return {"ok": True, "message": f"SnowLuma + noVNC 容器已启动（noVNC :{cfg.get('snowluma_novnc_port', 6081)} / WebUI :{cfg.get('snowluma_webui_port', 5099)}）"}
        if action in ("stop", "restart"):
            r = subprocess.run([docker_bin, action, cname], capture_output=True, text=True,
                               timeout=45, creationflags=CREATE_NO_WINDOW)
            verb = "停止" if action == "stop" else "重启"
            return {"ok": r.returncode == 0,
                    "message": f"容器已{verb}" if r.returncode == 0 else (r.stderr or f"{verb}失败")[:200]}
        if action == "logs":
            r = subprocess.run([docker_bin, "logs", "--tail", "80", cname],
                               capture_output=True, text=True, errors="replace", timeout=10,
                               creationflags=CREATE_NO_WINDOW)
            txt = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
            return {"ok": True, "logs": txt[-6000:], "webui_init_pwd": _extract_snowluma_webui_pwd(txt)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Docker 操作超时"}
    except OSError as e:
        return {"ok": False, "error": repr(e)}
    return {"ok": False, "error": f"未知操作: {action}"}


# ---------------- 一键启停 ----------------

def power_on(cfg, on_note=None):
    notes = []

    def _emit(note):
        notes.append(note)
        if on_note:
            try:
                on_note(note)
            except Exception:
                pass

    errors = startup_port_errors(cfg, worker_components(cfg))
    if errors:
        for kind, message in errors:
            _emit({"component": kind, "ok": False, "message": message})
        return notes

    pb = protocol_backend(cfg)
    if pb == "mock":
        ok, msg = ensure_mock(cfg)
        _emit({"component": "mock", "ok": ok, "message": msg})
        if not ok:
            return notes
    elif pb == "snowluma":
        if cfg.get("snowluma_autostart_container"):
            r_up = snowluma_docker_action(cfg, "up")
            _emit({"component": "snowluma", "ok": bool(r_up.get("ok")),
                   "message": r_up.get("message") or r_up.get("error") or ""})
        st = snowluma_status(cfg)
        if st["ws_online"]:
            _emit({"component": "snowluma", "ok": True,
                   "message": f"SnowLuma OneBot WS 已监听（{st['ws_url']}）"})
        elif st["novnc_online"] or st["webui_online"]:
            _emit({"component": "snowluma", "ok": None,
                   "message": f"SnowLuma 正在等待 QQ 登录或 OneBot 配置。请打开 noVNC ({st['novnc_url']}) 扫码，并在 SnowLuma WebUI ({st['webui_url']}) 确认已启用 OneBot WS 3001"})
        else:
            _emit({"component": "snowluma", "ok": None,
                   "message": f"SnowLuma ({st['ws_url']}) 暂未监听——daemon 将在后台自动重连"})
    else:
        ws_url = protocol_ws_url(cfg)
        ws_port = protocol_ws_port(cfg)
        host = urllib.parse.urlsplit(ws_url).hostname or "127.0.0.1"
        if tcp_reachable(host, ws_port, timeout=1.2):
            _emit({"component": "onebot", "ok": True, "message": f"外部 OneBot WS 已在线（{ws_url}）"})
        else:
            _emit({"component": "onebot", "ok": None,
                   "message": f"外部 OneBot WS（{ws_url}）暂未监听——daemon 将在后台自动重连"})

    for kind, start in (("daemon", ensure_daemon), ("agent", ensure_agent)):
        message = start(cfg)
        started = "启动失败" not in message
        _emit({"component": kind, "ok": started, "message": message})
        if not started:
            break
    return notes


def power_off(cfg, include_napcat=True, include_ui=False):
    def _note(component, fn, *args):
        try:
            return {"component": component, "message": fn(*args)}
        except Exception as e:
            return {"component": component, "message": f"停止异常：{e!r}"}

    notes = [_note("agent", stop_agent, cfg), _note("daemon", stop_daemon, cfg)]
    if include_napcat and protocol_backend(cfg) == "mock":
        notes.append(_note("mock", stop_mock, cfg))
    if include_ui:
        notes.append(_note("ui", stop_ui, cfg))
    return notes


# ---------------- 开机自启（Linux systemd --user） ----------------

def _systemd_unit_path():
    return pathlib.Path.home() / ".config" / "systemd" / "user" / "agy-qq-bot.service"


def autostart_enabled():
    if os.name == "nt":
        return False
    return _systemd_unit_path().is_file()


def set_autostart(enable):
    if os.name == "nt":
        return False, "Windows 环境请使用 Docker Desktop 自启或计划任务启动 run_web.py"
    unit = _systemd_unit_path()
    try:
        if enable:
            unit.parent.mkdir(parents=True, exist_ok=True)
            web_entry = os.path.join(os.path.dirname(C.SCRIPTS_DIR), "run_web.py")
            target = web_entry if os.path.isfile(web_entry) else os.path.join(C.SCRIPTS_DIR, "qq_admin_ui.py")
            unit.write_text(
                "[Unit]\nDescription=Web QQBot Console\nAfter=network.target\n\n"
                f"[Service]\nType=simple\nExecStart={sys.executable} {target} --no-browser\nRestart=on-failure\n\n"
                "[Install]\nWantedBy=default.target\n",
                encoding="utf-8",
            )
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=8)
            subprocess.run(["systemctl", "--user", "enable", "agy-qq-bot.service"], capture_output=True, timeout=8)
        else:
            subprocess.run(["systemctl", "--user", "disable", "agy-qq-bot.service"], capture_output=True, timeout=8)
            unit.unlink(missing_ok=True)
    except OSError as e:
        return False, f"写入用户自启配置失败: {e!r}"
    cfg = C.load_app_config()
    cfg["autostart_with_windows"] = enable
    C.save_app_config(cfg)
    return True, ("已开启 Linux systemd 用户级自启" if enable else "已关闭开机自启")


# ---------------- 缓存清理 ----------------

def _recycle(path):
    path = str(path)
    if not os.path.exists(path):
        return 0
    for trash_dir in (
        pathlib.Path.home() / ".local" / "share" / "Trash" / "files",
        C.DATA_ROOT / ".trash",
    ):
        try:
            trash_dir.mkdir(parents=True, exist_ok=True)
            dest = trash_dir / f"{os.path.basename(path)}_{int(time.time() * 1000)}"
            shutil.move(path, str(dest))
            return 0
        except OSError:
            continue
    return -1


def _dir_size(path):
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _cache_kinds():
    d = C.DATA_DIR
    return [
        {"key": "material", "label": "插件素材缓存",
         "desc": "每日热点 / 每日一句 / B 站见闻等当天素材缓存。",
         "paths": [os.path.join(d, n) for n in ("hot_brief.json", "daily_word.json", "bilibili_brief.json")
                   if os.path.isfile(os.path.join(d, n))]},
        {"key": "media_tmp", "label": "消息图片暂存",
         "desc": "聊天中收发图片的临时文件（不含表情包库与 AI 生成图）。",
         "paths": [os.path.join(d, "cache", "images")]},
        {"key": "diag", "label": "诊断包",
         "desc": "排障时生成的一次性诊断压缩包。",
         "paths": sorted(glob.glob(os.path.join(d, "qqbot-diag-*.zip")))},
    ]


def cache_stats():
    out = [{"key": k["key"], "label": k["label"], "desc": k["desc"],
            "size": sum(_dir_size(p) for p in k["paths"])} for k in _cache_kinds()]
    return {"ok": True, "items": out}


def cache_clean(keys):
    valid = {k["key"]: k for k in _cache_kinds()}
    done, freed = [], 0
    for key in [str(x) for x in (keys or [])]:
        kind = valid.get(key)
        if not kind:
            continue
        for p in kind["paths"]:
            if not os.path.exists(p):
                continue
            freed += _dir_size(p)
            if os.path.isdir(p):
                for item in os.listdir(p):
                    _recycle(os.path.join(p, item))
            else:
                _recycle(p)
        done.append(kind["label"])
    return {"ok": True, "cleaned": done, "freed": freed}
