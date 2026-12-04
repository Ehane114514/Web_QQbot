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
    ui_on = S.port_open(cfg["ui_port"])
    dm_on = S.port_open(cfg["daemon_port"])
    ag_on = S.port_open(cfg["agent_admin_port"])
    pb = S.protocol_backend(cfg)
    ws_port = S.protocol_ws_port(cfg)
    ws_on = S.port_open(ws_port)
    print("=== AGY QQ Bot 服务状态 ===")
    print("  数据目录     : %s" % C.DATA_DIR)
    print("  协议后端     : %s (%s)" % (pb, S.protocol_ws_url(cfg)))
    print("  Web 控制台   : %s (:%d)" % ("运行中" if ui_on else "未运行", cfg["ui_port"]))
    print("  消息守护进程 : %s (:%d)" % ("运行中" if dm_on else "未运行", cfg["daemon_port"]))
    print("  自治大脑     : %s (:%d)" % ("运行中" if ag_on else "未运行", cfg["agent_admin_port"]))
    print("  OneBot 端口  : %s (:%d)" % ("在线" if ws_on else "未监听", ws_port))
    if ui_on:
        print("\n  Web 控制台地址:\n  %s" % _console_url(cfg))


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

    if args.port and 1024 <= args.port <= 65535:
        cfg["ui_port"] = int(args.port)
        cfg = C.save_app_config(cfg)

    if args.status:
        print_status(cfg)
        return 0

    if args.stop:
        notes = S.power_off(cfg, include_napcat=True, include_ui=True)
        for n in notes:
            print("[%s] %s" % (n.get("component"), n.get("message")))
        return 0

    if args.sandbox:
        cfg["protocol_backend"] = "mock"
        cfg = C.save_app_config(cfg)

    ui_msg = S.ensure_ui(cfg)
    print("[ui] %s" % ui_msg)

    if args.start_bot or args.sandbox:
        for step in S.power_on(cfg):
            print("[%s] %s" % (step.get("component"), step.get("message")))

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
        if not S.port_open(cfg["ui_port"]):
            S.ensure_ui(cfg)
    print("\n正在退出前台保活（后台服务如需全停可执行 python3 run_web.py --stop）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
