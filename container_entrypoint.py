#!/usr/bin/env python3
"""Supervise the existing local service stack as a foreground container."""

import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
import time

SCRIPTS = Path(__file__).resolve().parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import qq_common as C
import qq_platform as P
import qq_services as S


class Supervisor:
    def __init__(self):
        self.children = {}
        self.stop = Event()

    def start(self, name, script, args):
        log_dir = Path(C.logs_dir())
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{name}.log"
        if log_path.exists() and log_path.stat().st_size > 20 * 1024 * 1024:
            log_path.replace(log_dir / f"{name}.log.old")
        # The web service publishes startup errors to Docker; existing UI log
        # readers still use the persistent worker log files.
        with log_path.open("ab") as log:
            self.children[name] = subprocess.Popen(
                [sys.executable, "-u", str(SCRIPTS / script), *args],
                cwd=SCRIPTS,
                env=dict(os.environ, QQBOT_DATA_DIR=C.DATA_DIR),
                stdout=None if name == "ui" else log,
                stderr=subprocess.STDOUT,
                start_new_session=(os.name != "nt"),
            )

    def _signal(self, proc, sig):
        try:
            if os.name == "nt":
                if proc.poll() is None:
                    proc.terminate() if sig == signal.SIGINT else proc.kill()
            else:
                os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass

    def stop_children(self, names):
        processes = [self.children.pop(name) for name in names if name in self.children]
        for proc in processes:
            self._signal(proc, signal.SIGINT)
        deadline = time.monotonic() + 8
        for proc in processes:
            try:
                proc.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                self._signal(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
                proc.wait()
        # Descendants that inherited a service process group can survive their
        # parent. Terminate those groups before returning to an idle state.
        if os.name != "nt":
            for proc in processes:
                self._signal(proc, signal.SIGKILL)

    def start_workers(self, cfg):
        if S.protocol_backend(cfg) == "mock":
            self.start("mock", "mock_onebot.py",
                       ["--ws-port", str(cfg["mock_ws_port"]), "--api-port", str(cfg["mock_api_port"])])
        ws_token = os.environ.get("QQBOT_ONEBOT_TOKEN") or S.ensure_ws_token()
        self.start("daemon", "qq_daemon.py", [
            "--port", str(cfg["daemon_port"]), "--ws-url", S.protocol_ws_url(cfg),
            "--ws-token", ws_token, "--ctl-token", S.ensure_ctl_token(),
        ])
        self.start("agent", "qq_bot_agent.py", [
            "--port", str(cfg["daemon_port"]), "--admin-port", str(cfg["agent_admin_port"]),
        ])

    def run(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: self.stop.set())
        C.DATA_ROOT.mkdir(parents=True, exist_ok=True)
        S.ensure_ui_token()
        cfg = C.load_app_config()
        ports = {name: int(cfg[key]) for name, key in (
            ("ui", "ui_port"), ("daemon", "daemon_port"),
            ("agent", "agent_admin_port"), ("mock", "mock_api_port"),
        )}
        self.start("ui", "qq_admin_ui.py", [
            "--bind", os.environ.get("QQBOT_UI_BIND", "127.0.0.1"),
            "--port", str(ports["ui"]), "--daemon-port", str(ports["daemon"]),
            "--agent-port", str(ports["agent"]),
        ])
        generation = None
        announced_ready = False
        try:
            while not self.stop.is_set():
                command = P.read_json(P.DESIRED_PATH, {"running": True, "generation": "initial"})
                if command["generation"] != generation:
                    self.stop_children(("agent", "daemon", "mock"))
                    cfg = C.load_app_config()
                    if command["running"] and not self.stop.is_set():
                        self.start_workers(cfg)
                    generation = command["generation"]

                components = {}
                unexpected_exit = False
                for name, proc in self.children.items():
                    exit_code = proc.poll()
                    if exit_code is None:
                        components[name] = {"state": "ready" if S.port_open(ports[name]) else "starting"}
                    else:
                        components[name] = {"state": "exited", "exit_code": exit_code}
                        unexpected_exit = True
                is_ready = (not unexpected_exit and all(item["state"] == "ready" for item in components.values()))
                P.write_json(P.STATUS_PATH, {
                    "components": components, "ready": is_ready,
                    "desired_running": bool(command["running"]), "generation": generation,
                    "backend": S.protocol_backend(cfg), "updated_at": time.time(),
                })
                if is_ready and not announced_ready:
                    announced_ready = True
                    print(
                        f"Web QQBot ready on port {ports['ui']} (backend={S.protocol_backend(cfg)}, "
                        f"data_dir={C.DATA_DIR}). Read admin token from {C.DATA_DIR}/ui_token or set QQBOT_UI_TOKEN.",
                        flush=True,
                    )
                if unexpected_exit:
                    print("One QQBot service exited unexpectedly. Check the instance logs.", file=sys.stderr)
                    return 1
                self.stop.wait(0.5)
            return 0
        finally:
            self.stop_children(("ui", "agent", "daemon", "mock"))


if __name__ == "__main__":
    if not C.PLATFORM_MODE:
        sys.exit("Set QQBOT_PLATFORM_MODE=1 to use the platform entrypoint.")
    sys.exit(Supervisor().run())
