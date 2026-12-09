"""Record a supported Agent lifecycle event for the local connector."""

import json
import os
from pathlib import Path
import sys


def main():
    filename = os.environ.get("QQBOT_AGENT_HOOK_FILE")
    if not filename:
        return
    try:
        event = json.loads(sys.stdin.buffer.read(128 * 1024 + 1))
        name = event.get("hook_event_name")
        if name not in ("SessionStart", "Stop", "SessionEnd"):
            return
        session = str(event.get("session_id") or "")[:256]
        with Path(filename).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": name, "session_id": session}) + "\n")
    except (OSError, ValueError, AttributeError):
        return


if __name__ == "__main__":
    main()
