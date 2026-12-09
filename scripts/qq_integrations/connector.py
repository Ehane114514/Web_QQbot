"""Host runner for approved tasks. See docs/integrations.md."""

import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.parse import urlsplit


API = "/api/v1/tasks"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, url, token):
        address = urlsplit(url)
        if (not address.hostname or address.username or address.password or address.query or address.fragment
                or address.scheme != "https" and
                (address.scheme != "http" or address.hostname not in {"127.0.0.1", "localhost", "::1"})):
            raise ValueError("use HTTPS or an HTTP loopback platform URL")
        if not token:
            raise ValueError("task credential is required")
        self.url = url.rstrip("/")
        self.token = token
        self.opener = build_opener(NoRedirect)

    def request(self, path, data=None):
        raw = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
        req = Request(self.url + path, data=raw, headers={
            "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        with self.opener.open(req, timeout=10) as response:
            return json.load(response)


def _command(agent, executable, prefix, directory, result, edit=False):
    if agent == "codex":
        return [executable, *prefix, "exec", "--sandbox", "workspace-write" if edit else "read-only",
                "--cd", str(directory), "--output-last-message", str(result), "-"]
    if agent == "claude":
        tools = "Read,Grep,Glob,Edit,Write" if edit else "Read,Grep,Glob"
        return [executable, *prefix, "--print", "--output-format", "json",
                "--tools", tools]
    raise ValueError("unsupported Agent: " + agent)


def executable_path(value):
    found = shutil.which(value)
    if found is None:
        raise ValueError("Agent executable not found")
    binary = Path(found).resolve(strict=True)
    if os.name == "nt" and binary.suffix.lower() != ".exe":
        raise ValueError("Windows requires a native .exe or node.exe with --launcher-arg pointing to a CLI script")
    return str(binary)


def _result(agent, answer, stdout):
    source = answer if agent == "codex" else stdout
    with source.open("rb") as handle:
        output = handle.read(1024 * 1024 + 1)
    if len(output) > 1024 * 1024:
        raise ValueError("Agent output exceeded size limit")
    text = output.decode("utf-8", "replace")
    if agent == "claude":
        parsed = json.loads(text)
        if parsed.get("is_error") or not isinstance(parsed.get("result"), str):
            raise ValueError("Claude Code did not return a successful result")
        text = parsed["result"]
    return text[:32000]


def _stop_tree(process):
    if os.name == "nt":
        if process.poll() is None:
            system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
            try:
                subprocess.run([str(system_root / "System32" / "taskkill.exe"),
                                "/PID", str(process.pid), "/T", "/F"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=5,
                               creationflags=subprocess.CREATE_NO_WINDOW, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if process.poll() is None:
                process.kill()
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run_once(client, *, worker, agent, workspace_id, directory, executable,
             prefix=(), instance="default", timeout=600, edit=False, popen=subprocess.Popen):
    claim = client.request(API + "/claim", {"worker": worker, "agent": agent,
                           "workspace_id": workspace_id, "instance_id": instance})["task"]
    if claim is None:
        return False
    route = API + "/" + claim["id"]
    fence = {"worker": worker, "run_id": claim["run_id"], "instance_id": instance}
    client.request(route + "/start", fence)
    action, result = "fail", "Agent execution failed"
    with tempfile.TemporaryDirectory(prefix="qqbot-agent-") as temporary:
        folder = Path(temporary)
        answer = folder / "answer"
        output = folder / "stdout"
        prompt_file = folder / "prompt"
        hook_file = folder / "hook.jsonl"
        environment = os.environ.copy()
        for name in ("QQBOT_CONNECTOR_TOKEN", "QQBOT_TASK_ADMIN_TOKEN", "QQBOT_TASK_READ_TOKEN", "QQBOT_MESSAGES_API_KEY",
                     "QQBOT_PLATFORM_MCP_TOKEN", "QQBOT_RUNTIME_TOKEN"):
            environment.pop(name, None)
        environment["QQBOT_AGENT_HOOK_FILE"] = str(hook_file)
        prompt_file.write_text(claim["payload"], encoding="utf-8")
        try:
            with output.open("wb") as log, prompt_file.open("rb") as prompt:
                args = _command(agent, executable, prefix, directory, answer, edit)
                with popen(args, cwd=directory, stdin=prompt, stdout=log, stderr=subprocess.DEVNULL,
                           env=environment, shell=False, start_new_session=os.name != "nt") as process:
                    deadline = time.monotonic() + timeout
                    try:
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError("Agent execution timed out")
                            try:
                                code = process.wait(timeout=min(20, remaining))
                                break
                            except subprocess.TimeoutExpired:
                                state = client.request(route + "/renew", fence)["task"]["status"]
                                if state == "cancel_requested":
                                    code = None
                                    break
                    finally:
                        if process.poll() is None:
                            _stop_tree(process)
                if code is None:
                    result = "Agent execution cancelled"
                elif code == 0:
                    result = _result(agent, answer, output)
                    action = "complete"
                else:
                    result = "Agent exited with status " + str(code)
        except HTTPError:
            # A lease or permission error makes execution state uncertain.
            raise
        except TimeoutError:
            result = "Agent execution timed out"
        except (OSError, ValueError):
            result = "Agent could not run or return a valid result"

        if hook_file.is_file():
            with hook_file.open("rb") as stream:
                for raw in stream.read(65536).splitlines()[:50]:
                    try:
                        event = json.loads(raw)
                        if event.get("event") not in ("SessionStart", "Stop", "SessionEnd"):
                            continue
                        client.request(route + "/event", {**fence, "detail": event})
                    except (ValueError, OSError, AttributeError):
                        break
    if action == "complete":
        state = client.request(route + "/renew", fence)["task"]["status"]
        if state == "cancel_requested":
            action, result = "fail", "Cancellation recorded after Agent exited"
    for attempt in range(3):
        try:
            client.request(route + "/" + action, {**fence, "result": result})
            break
        except HTTPError:
            raise
        except OSError:
            if attempt == 2:
                raise
            time.sleep(1 + attempt)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("QQBOT_PLATFORM_URL", "http://127.0.0.1:39765"))
    parser.add_argument("--worker", required=True)
    parser.add_argument("--instance", default=os.environ.get("QQBOT_INSTANCE_ID", "default"))
    parser.add_argument("--agent", choices=("codex", "claude"), required=True)
    parser.add_argument("--workspace-id", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--executable")
    parser.add_argument("--launcher-arg", action="append", default=[])
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--workspace-write", action="store_true",
                        help="enable editing in the configured workspace")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    client = Client(args.url, os.environ.get("QQBOT_CONNECTOR_TOKEN"))
    executable = executable_path(args.executable or args.agent)
    directory = args.directory.resolve(strict=True)
    if not directory.is_dir() or args.timeout < 1:
        parser.error("a valid workspace directory and positive timeout are required")
    delay = 1
    while True:
        try:
            worked = run_once(client, worker=args.worker, agent=args.agent,
                              workspace_id=args.workspace_id, directory=directory,
                              executable=executable, prefix=args.launcher_arg, instance=args.instance,
                              timeout=args.timeout, edit=args.workspace_write)
            delay = 1 if worked else min(delay + 1, 10)
        except HTTPError as error:
            if args.once or error.code in (401, 403):
                raise SystemExit(f"task API returned {error.code}") from None
            delay = min(delay * 2, 30)
        except OSError:
            if args.once:
                raise SystemExit("task API unavailable") from None
            delay = min(delay * 2, 30)
        if args.once:
            return
        time.sleep(delay)


if __name__ == "__main__":
    main()
