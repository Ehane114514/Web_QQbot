"""Read the standalone platform task queue via MCP stdio."""

import json
import os
import re
import sys

from .connector import API, Client

TOOLS = [
    {"name": "task_list", "description": "List recent tasks for this platform instance.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "task_status", "description": "Read one task and its event history.",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string",
                      "pattern": "^[a-f0-9]{32}$"}}, "required": ["task_id"], "additionalProperties": False}},
]


def dispatch(req, client):
    if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "invalid request"}}
    if "id" not in req:
        return None
    method = req.get("method")
    params = req.get("params") or {}
    reply = {"jsonrpc": "2.0", "id": req["id"]}
    if method == "initialize":
        version = params.get("protocolVersion")
        if version not in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
            version = "2025-11-25"
        result = {"protocolVersion": version, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "web-qqbot-tasks", "version": "1.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        task_id = (params.get("arguments") or {}).get("task_id", "")
        try:
            if name == "task_list":
                output = client.request(API)
            elif name == "task_status" and isinstance(task_id, str) and re.fullmatch(r"[a-f0-9]{32}", task_id):
                output = client.request(API + "/" + task_id)
            else:
                raise ValueError("unknown tool or invalid task id")
            result = {"content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}]}
        except (OSError, ValueError) as error:
            result = {"isError": True, "content": [{"type": "text", "text": str(error)}]}
    else:
        return {**reply, "error": {"code": -32601, "message": "method not found"}}
    return {**reply, "result": result}


def main():
    client = Client(os.environ.get("QQBOT_PLATFORM_URL", "http://127.0.0.1:39765"),
                    os.environ.get("QQBOT_TASK_READ_TOKEN"))
    for line in sys.stdin.buffer:
        try:
            req = json.loads(line)
        except ValueError:
            req = None
        try:
            response = dispatch(req, client)
        except (ValueError, AttributeError, TypeError):
            response = {"jsonrpc": "2.0", "id": req.get("id") if isinstance(req, dict) else None,
                        "error": {"code": -32602, "message": "invalid parameters"}}
        if response is not None:
            print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main()
