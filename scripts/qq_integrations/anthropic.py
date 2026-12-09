"""Anthropic Messages transport and the existing bot's Chat Completions mapping."""

import base64
import json
import os


DEFAULT_VERSION = "2023-06-01"


def _content(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [{"type": "text", "text": value}] if value else []
    parts = []
    for part in value:
        if part.get("type") == "text":
            parts.append({"type": "text", "text": part["text"]})
        elif part.get("type") == "image_url":
            url = part["image_url"]["url"]
            if url.startswith("data:"):
                mime, encoding = url[5:].split(",", 1)
                if not mime.endswith(";base64"):
                    raise ValueError("Anthropic image data URI must be base64 encoded")
                base64.b64decode(encoding, validate=True)
                source = {"type": "base64", "media_type": mime[:-7], "data": encoding}
            elif url.startswith(("http://", "https://")):
                source = {"type": "url", "url": url}
            else:
                raise ValueError("unsupported Anthropic image source")
            parts.append({"type": "image", "source": source})
        else:
            raise ValueError("unsupported Anthropic input block")
    return parts


def to_messages(model, messages, extra=None):
    extra = dict(extra or {})
    request = {"model": model, "max_tokens": extra.get("max_tokens") or 600, "messages": []}
    for key in ("temperature", "top_p", "stream"):
        if key in extra:
            request[key] = extra[key]
    if extra.get("stop"):
        request["stop_sequences"] = [extra["stop"]] if isinstance(extra["stop"], str) else extra["stop"]
    system = []
    for message in messages:
        role = message["role"]
        blocks = _content(message.get("content"))
        if role in ("system", "developer"):
            if any(block["type"] != "text" for block in blocks):
                raise ValueError("Anthropic system prompts require text")
            system.extend(blocks)
            continue
        if role == "tool":
            role = "user"
            blocks = [{"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": blocks}]
        elif role == "assistant":
            for call in message.get("tool_calls") or []:
                function = call["function"]
                blocks.append({"type": "tool_use", "id": call["id"], "name": function["name"],
                               "input": json.loads(function["arguments"] or "{}")})
        elif role != "user":
            raise ValueError("unsupported Anthropic message role")
        if not blocks:
            continue
        previous = request["messages"][-1] if request["messages"] else None
        if previous and previous["role"] == role:
            previous["content"].extend(blocks)
        else:
            request["messages"].append({"role": role, "content": blocks})
    if system:
        request["system"] = system
    response_format = extra.get("response_format") or {}
    if response_format.get("type") == "json_schema":
        request["output_config"] = {"format": {"type": "json_schema",
                                               "schema": response_format["json_schema"]["schema"]}}
    elif response_format.get("type") == "json_object":
        request.setdefault("system", []).append(
            {"type": "text", "text": "Respond with a valid JSON object only."})
    elif response_format.get("type") not in (None, "text"):
        raise ValueError("unsupported Anthropic response format")
    if extra.get("tools"):
        request["tools"] = [{
            "name": tool["function"]["name"],
            "description": tool["function"].get("description") or "",
            "input_schema": tool["function"].get("parameters") or {"type": "object"},
        } for tool in extra["tools"]]
        choice = extra.get("tool_choice")
        if isinstance(choice, dict):
            request["tool_choice"] = {"type": "tool", "name": choice["function"]["name"]}
        elif choice:
            request["tool_choice"] = {"type": {"required": "any"}.get(choice, choice)}
        if extra.get("parallel_tool_calls") is False and choice != "none":
            request.setdefault("tool_choice", {"type": "auto"})["disable_parallel_tool_use"] = True
    return request


def to_completion(message):
    blocks = message.get("content") or []
    texts = [block["text"] for block in blocks if block.get("type") == "text"]
    calls = [{"id": block["id"], "type": "function",
              "function": {"name": block["name"], "arguments": json.dumps(block["input"], ensure_ascii=False)}}
             for block in blocks if block.get("type") == "tool_use"]
    assistant = {"role": "assistant", "content": "".join(texts) or None}
    if calls:
        assistant["tool_calls"] = calls
    reason = message.get("stop_reason")
    reason = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length",
              "tool_use": "tool_calls", "refusal": "content_filter"}.get(reason, reason)
    usage = message.get("usage") or {}
    prompt = sum(usage.get(key, 0) or 0 for key in
                 ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    output = usage.get("output_tokens", 0)
    return {"id": message.get("id"), "model": message.get("model"),
            "choices": [{"index": 0, "message": assistant, "finish_reason": reason}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": output,
                      "total_tokens": prompt + output}}


def upstream(payload, credential, timeout=45, version=None, beta=None):
    # Imported at call time so qq_ai_providers can use this module.
    from qq_ai_providers import check_endpoint_url, make_http_conn

    base = (credential.get("base_url") or "https://api.anthropic.com").rstrip("/")
    for suffix in ("/v1/messages", "/v1"):
        if base.endswith(suffix):
            base = base[:-len(suffix)]
            break
    scheme, host, port, prefix = check_endpoint_url(base)
    conn = make_http_conn(host, port, scheme, timeout)
    headers = {"content-type": "application/json", "x-api-key": credential["key"],
               "anthropic-version": version or os.getenv("ANTHROPIC_VERSION") or DEFAULT_VERSION,
               "accept": "text/event-stream" if payload.get("stream") else "application/json"}
    if beta:
        headers["anthropic-beta"] = beta
    try:
        conn.request("POST", prefix + "/v1/messages", json.dumps(payload).encode(), headers)
        return conn, conn.getresponse()
    except BaseException:
        conn.close()
        raise


def read_json(response):
    raw = response.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError("Anthropic response exceeded the size limit")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid Anthropic response")
    return value


def sse_lines(response):
    total = 0
    while line := response.readline(2 * 1024 * 1024 + 1):
        total += len(line)
        if len(line) > 2 * 1024 * 1024 or total > 32 * 1024 * 1024:
            raise ValueError("Anthropic event stream exceeded the size limit")
        yield line


def collect_stream(response):
    message = None
    blocks = {}
    arguments = {}
    finished = False
    data_lines = []
    for raw in sse_lines(response):
        if raw.startswith(b"data:"):
            data_lines.append(raw[5:].lstrip().rstrip(b"\r\n"))
        if raw.strip() or not data_lines:
            continue
        event = json.loads(b"\n".join(data_lines))
        data_lines.clear()
        kind = event["type"]
        if kind == "error":
            return event
        if kind == "message_start":
            message = event["message"]
        elif kind == "content_block_start":
            blocks[event["index"]] = event["content_block"]
        elif kind == "content_block_delta":
            idx = event["index"]
            delta = event["delta"]
            if delta["type"] == "text_delta":
                blocks[idx]["text"] += delta["text"]
            elif delta["type"] == "input_json_delta":
                arguments.setdefault(idx, []).append(delta["partial_json"])
        elif kind == "content_block_stop" and event["index"] in arguments:
            idx = event["index"]
            blocks[idx]["input"] = json.loads("".join(arguments.pop(idx)))
        elif kind == "message_delta" and message:
            message.update(event["delta"])
            message.setdefault("usage", {}).update(event.get("usage") or {})
        elif kind == "message_stop":
            finished = True
            break
    if not message or not finished or arguments:
        raise ValueError("incomplete Anthropic event stream")
    message["content"] = [blocks[i] for i in sorted(blocks)]
    return message


def chat_completion(model, messages, credential, timeout=45, extra=None):
    payload = to_messages(model, messages, extra)
    conn, response = upstream(payload, credential, timeout)
    try:
        data = collect_stream(response) if payload.get("stream") and response.status == 200 else read_json(response)
        if response.status != 200 or not isinstance(data, dict) or data.get("type") == "error":
            return response.status if response.status != 200 else 502, data
        return 200, to_completion(data)
    finally:
        conn.close()
