#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""run_web.py — AGY QQ Bot 独立 Web 应用一键启动器与运维 CLI

用法：
  python3 run_web.py                  # 启动 Web 控制台（前台保活，自动输出带免密令牌 URL）
  python3 run_web.py --start-bot      # 启动 Web 控制台 + daemon + agent
  python3 run_web.py --sandbox        # 切换为内置 Web 沙盒模式并一键启动全部组件（免 QQ 即刻试聊）
  python3 run_web.py --daemonize      # 后台启动并立即退出，打印访问链接
  python3 run_web.py --stop           # 优雅停止全部组件（含管理台）
  python3 run_web.py --status         # 查看各组件运行与监听状态
"""

import argparse
import os
import signal
import sys
import time
import urllib.parse
import webbrowser

ROOT_DIR = os.path.dirname(os.path.realpath(__file__))
SCRIPTS_DIR = os.path.join(ROOT_DIR, "scripts")
sys.path.insert(0, SCRIPTS_DIR)

import qq_common as C
import qq_services as S


def _console_url(cfg):
    port = int(cfg.get("ui_port") or 39765)
    tk = S.ensure_ui_token()
    return "http://127.0.0.1:%d/?tk=%s" % (port, urllib.parse.quote(tk, safe=""))


def print_status(cfg):
    pb = S.protocol_backend(cfg)
    components = {"ui": "Web 控制台", "daemon": "消息守护进程", "agent": "自治大脑"}
    if pb == "mock":
        components["mock"] = "OneBot 沙盒"
    errors = S.startup_port_errors(cfg, components)
    conflicts = {kind for kind, _ in errors}
    print("=== AGY QQ Bot 服务状态 ===")
    print("  数据目录     : %s" % C.DATA_DIR)
    ws_url = S.protocol_ws_url(cfg)
    print("  协议后端     : %s (%s)" % (pb, ws_url))
    active = {}
    for kind, label in components.items():
        active[kind] = kind not in conflicts and bool(S.service_pid(kind, cfg))
        messages = [message for component, message in errors if component == kind]
        state = "；".join(messages) if messages else ("运行中" if active[kind] else "未运行")
        ports = " / ".join(f":{port}" for port in S.service_ports(kind, cfg))
        print(f"  {label} : {state} ({ports})")
    if pb != "mock":
        ws_port = S.protocol_ws_port(cfg)
        host = urllib.parse.urlsplit(ws_url).hostname or "127.0.0.1"
        reachable = S.tcp_reachable(host, ws_port)
        print("  OneBot 端口  : %s (%s:%d)" % ("可连接" if reachable else "暂不可连接", host, ws_port))
    if active["ui"]:
        print("\n  Web 控制台地址:\n  %s" % _console_url(cfg))
    return int(bool(errors))


def main():
    for _st in (sys.stdout, sys.stderr):
        try:
            if _st and hasattr(_st, "reconfigure"):
                _st.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="AGY QQ Bot Web 应用启动器")
    ap.add_argument("--port", type=int, default=0, help="覆盖 Web 控制台端口（默认 39765）")
    ap.add_argument("--start-bot", action="store_true", help="同时启动 daemon 与 agent")
    ap.add_argument("--sandbox", action="store_true", help="使用内置 MockOneBot 沙盒模式并启动全部服务")
    ap.add_argument("--daemonize", action="store_true", help="后台启动后立即返回终端")
    ap.add_argument("--no-browser", action="store_true", help="启动时不自动拉起系统浏览器")
    ap.add_argument("--stop", action="store_true", help="停止全部正在运行的组件")
    ap.add_argument("--status", action="store_true", help="查看当前运行状态")
    args = ap.parse_args()

    C.DATA_ROOT.mkdir(parents=True, exist_ok=True)
    S.ensure_ui_token()
    S.ensure_ctl_token()
    S.ensure_ws_token()
    cfg = C.load_app_config()

    override_port = 1024 <= args.port <= 65535
    if override_port:
        cfg["ui_port"] = args.port

    if args.status:
        return print_status(cfg)

    if args.stop:
        notes = S.power_off(cfg, include_napcat=True, include_ui=True)
        for n in notes:
            print("[%s] %s" % (n.get("component"), n.get("message")))
        return int(any("停止失败" in n.get("message", "") or "停止异常" in n.get("message", "") for n in notes))

    if args.sandbox:
        cfg["protocol_backend"] = "mock"

    components = ("ui",)
    if args.start_bot or args.sandbox:
        components += S.worker_components(cfg)
    errors = S.startup_port_errors(cfg, components)
    if errors:
        for component, error in errors:
            print(f"[{component}] {error}", file=sys.stderr)
        return 1

    if override_port or args.sandbox:
        cfg = C.save_app_config(cfg)

    ui_msg = S.ensure_ui(cfg)
    print("[ui] %s" % ui_msg)
    if "启动失败" in ui_msg:
        return 1

    if args.start_bot or args.sandbox:
        failed = False
        for step in S.power_on(cfg):
            print("[%s] %s" % (step.get("component"), step.get("message")))
            failed |= step.get("ok") is False
        if failed:
            return 1

    url = _console_url(cfg)
    print("\n============================================================")
    print("  AGY QQ Bot Web 控制台已就绪：")
    print("  %s" % url)
    print("  沙盒试聊直达：%s&tab=sandbox" % url)
    print("============================================================\n")

    has_gui = (
        os.name == "nt"
        or sys.platform == "darwin"
        or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    )
    if not args.no_browser and not args.daemonize and has_gui:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    if args.daemonize:
        return 0

    print("按 Ctrl+C 停止前台保活（使用 --stop 可关闭全部后台进程）…", flush=True)
    stop_ev = False

    def _sig(_s, _f):
        nonlocal stop_ev
        stop_ev = True

    signal.signal(signal.SIGINT, _sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _sig)
    while not stop_ev:
        time.sleep(1.5)
        if not S.service_pid("ui", cfg):
            ui_msg = S.ensure_ui(cfg)
            print("[ui] %s" % ui_msg)
            if "启动失败" in ui_msg:
                return 1
    print("\n正在退出前台保活（后台服务如需全停可执行 python3 run_web.py --stop）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
