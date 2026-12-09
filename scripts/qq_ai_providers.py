#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_ai_providers.py — 统一多模态 AI 供应商适配层（Google AI Studio 原生 + OpenAI 全兼容）

支持能力：
  1. 对话与视觉理解（Chat + Multimodal Vision + JSON Mode + Thinking 映射）
     - Google AI Studio 原生 Interactions API (/v1beta/interactions，支持 generateContent 自动回退)
     - Google AI Studio OpenAI 兼容层 (/v1beta/openai/chat/completions)
     - 标准 OpenAI 及任意兼容网关 (OpenAI / Ollama / vLLM / OneAPI / NewAPI / DeepSeek / 硅基流动 / 智谱 等)
  2. 图像生成（Text-to-Image）
     - Google AI Studio Nano Banana (gemini-nano-banana-2.1 / gemini-3-pro-image / gemini-3.1-flash-lite-image)
     - OpenAI 兼容 /images/generations（同时支持 b64_json 与 url 返回）
     - 智谱 CogView (cogview-3-flash)
  3. 语音合成（TTS）
     - Google AI Studio Gemini 3.8 Flash TTS (gemini-3.8-flash-tts / gemini-3.8-flash-lite-tts)
     - OpenAI 兼容 /audio/speech（支持 HTTP/HTTPS 与本地网关）
  4. 联网搜索（Web Search Grounding）
     - Google AI Studio Grounding with Google Search (tools=[{"type": "google_search"}])
     - 智谱 web_search + 必应免费搜索兜底
"""

import base64
import http.client
import json
import os
import pathlib
import ssl
import time
import urllib.parse

import qq_common as C

GEMINI_API_REVISION = "2026-05-20"

GEMINI_TTS_VOICES = [
    ("Kore", "Kore（自然明亮 · 推荐）"),
    ("Aoede", "Aoede（柔和温暖）"),
    ("Puck", "Puck（活泼轻快）"),
    ("Charon", "Charon（沉稳知性）"),
    ("Fenrir", "Fenrir（深沉有力）"),
    ("Leda", "Leda（清脆温柔）"),
    ("Orus", "Orus（干练清晰）"),
    ("Zephyr", "Zephyr（轻盈舒缓）"),
]

PROVIDER_DEFAULT_CHAINS = {
    "anthropic": ["claude-sonnet-5-5"],
    "aistudio": ["gemini-4-hydrogen", "gemini-3.5-flash-lite"],
    "gemini": ["gemini-4-hydrogen", "gemini-3.5-flash-lite"],
    "openai": ["gpt-4o-mini", "gpt-4o"],
    "deepseek": ["deepseek-chat"],
    "siliconflow": ["Qwen/Qwen2.5-72B-Instruct", "deepseek-ai/DeepSeek-V3"],
    "openrouter": ["google/gemini-2.5-flash", "openai/gpt-4o-mini"],
    "kimi": ["moonshot-v1-32k"],
    "grok": ["grok-2-latest"],
    "zhipu": ["glm-5.3-flash", "glm-4.7-flash", "glm-4.6"],
}


def make_http_conn(hostname, port, scheme, timeout=45):
    """建立 HTTP/HTTPS 连接，自动支持 app_config.api_proxy 代理隧道。"""
    ctx = ssl.create_default_context()
    try:
        px = str(C.load_app_config().get("api_proxy") or "").strip()
    except Exception:
        px = ""
    # 本机环回地址不走外部代理
    is_local = str(hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
    if px and not is_local:
        if "//" not in px:
            px = "http://" + px
        u = urllib.parse.urlsplit(px)
        phost, pport = u.hostname, u.port or 80
        if phost and u.scheme in ("http", "https"):
            if scheme == "https":
                conn = http.client.HTTPSConnection(phost, pport, timeout=timeout, context=ctx)
                conn.set_tunnel(hostname, port)
            else:
                conn = http.client.HTTPConnection(phost, pport, timeout=timeout)
                conn.set_tunnel(hostname, port)
            return conn
    if scheme == "https":
        return http.client.HTTPSConnection(hostname, port, timeout=timeout, context=ctx)
    return http.client.HTTPConnection(hostname, port, timeout=timeout)


def check_endpoint_url(url_str, allow_local=None):
    """解析并校验 API URL，返回 (scheme, host, port, base_path)。不合法抛 RuntimeError。"""
    raw = str(url_str or "").strip()
    if not raw:
        raise RuntimeError("API 端点为空")
    if "://" not in raw:
        raw = "https://" + raw
    u = urllib.parse.urlsplit(raw)
    scheme = (u.scheme or "https").lower()
    if scheme not in ("http", "https") or not u.hostname:
        raise RuntimeError("API 端点非法：%s" % url_str)
    ok, reason, rip, rerr = C.api_host_check(u.hostname, allow_local=allow_local)
    if not ok:
        if reason == "dns_failed":
            raise RuntimeError(
                "API 主机被拒绝：模型服务的域名 %s 解析失败（%s）。检查网络或 DNS。"
                % (u.hostname, rerr))
        raise RuntimeError(
            "API 主机被拒绝（非公网地址 %s / %s；若需连接本地 Ollama/OneAPI 等网关，请在设置中开启「允许本地/内网 API 地址」）：%s"
            % (rip or "-", reason, u.hostname))
    port = u.port or (443 if scheme == "https" else 80)
    return scheme, u.hostname, port, (u.path or "").rstrip("/")


def load_all_credentials(data_dir=None):
    """读取所有可用凭证条目列表：[{id, label, key, provider, base_url, is_primary}]。
    自动合并 api_keys.json、环境变量（GEMINI_API_KEY / GOOGLE_API_KEY / OPENAI_API_KEY / ZHIPU_API_KEY）与旧文件。
    """
    d_root = pathlib.Path(data_dir or C.DATA_DIR)
    api_keys_path = d_root / "api_keys.json"
    legacy_zhipu = d_root / "zhipu_api_key"
    raw = {}
    try:
        if api_keys_path.is_file():
            raw = json.loads(api_keys_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    entries = raw.get("keys") if isinstance(raw, dict) and isinstance(raw.get("keys"), list) else []
    primary_id = str((raw or {}).get("primary") or "").strip()
    out = []
    seen = set()
    for e in entries:
        if not isinstance(e, dict):
            continue
        kid = str(e.get("id") or "").strip()
        kval = str(e.get("key") or "").strip()
        if not kid or not kval:
            continue
        prov = str(e.get("provider") or "zhipu").strip().lower()
        if prov not in C.API_PROVIDERS and prov != "custom":
            prov = "custom" if e.get("base_url") else "zhipu"
        out.append({
            "id": kid,
            "label": str(e.get("label") or kid)[:30],
            "key": kval,
            "provider": prov,
            "base_url": str(e.get("base_url") or "").strip(),
            "is_primary": (kid == primary_id),
        })
        seen.add((prov, kval))

    # 环境变量补充（不落盘，开箱即用）
    env_specs = [
        ("anthropic", os.environ.get("ANTHROPIC_API_KEY") or "", "ENV_ANTHROPIC"),
        ("aistudio", os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "", "ENV_GEMINI"),
        ("openai", os.environ.get("OPENAI_API_KEY") or "", "ENV_OPENAI"),
        ("deepseek", os.environ.get("DEEPSEEK_API_KEY") or "", "ENV_DEEPSEEK"),
        ("zhipu", os.environ.get("ZHIPU_API_KEY") or "", "ENV_ZHIPU"),
    ]
    for prov, val, eid in env_specs:
        v = str(val or "").strip()
        if v and (prov, v) not in seen:
            out.append({
                "id": eid.lower(),
                "label": eid,
                "key": v,
                "provider": prov,
                "base_url": os.environ.get({
                    "openai": "OPENAI_BASE_URL", "anthropic": "ANTHROPIC_BASE_URL",
                }.get(prov, ""), "").strip(),
                "is_primary": False,
            })
            seen.add((prov, v))

    # 旧版单文件 zhipu_api_key 兼容
    try:
        if legacy_zhipu.is_file():
            zk = legacy_zhipu.read_text(encoding="utf-8").strip()
            if zk and ("zhipu", zk) not in seen:
                out.append({
                    "id": "legacy_zhipu",
                    "label": "智谱主Key",
                    "key": zk,
                    "provider": "zhipu",
                    "base_url": "",
                    "is_primary": False,
                })
    except OSError:
        pass

    if out and not any(x["is_primary"] for x in out):
        out[0]["is_primary"] = True
    return out


def primary_credential(provider=None, data_dir=None):
    """获取主凭证 dict {"key","provider","base_url","id"}。
    provider=None 时返回全局主 Key（不再硬编码只查 zhipu）；
    指定 provider 时优先返回该 provider 的主条目或首个条目。
    """
    creds = load_all_credentials(data_dir=data_dir)
    if not creds:
        return None
    if provider:
        want = str(provider).strip().lower()
        # aistudio 与 gemini 共享同一 Google AI Studio API Key
        equiv = {"aistudio", "gemini"} if want in ("aistudio", "gemini") else {want}
        for c in creds:
            if c["is_primary"] and c["provider"] in equiv:
                return c
        for c in creds:
            if c["provider"] in equiv:
                return c
        return None
    for c in creds:
        if c["is_primary"]:
            return c
    return creds[0]


def default_chain_for_primary(data_dir=None):
    """根据当前主 Key 的供应商返回合理的默认模型链。"""
    pc = primary_credential(data_dir=data_dir)
    if not pc:
        return list(PROVIDER_DEFAULT_CHAINS["aistudio"])
    prov = pc.get("provider") or "aistudio"
    return list(PROVIDER_DEFAULT_CHAINS.get(prov, ["gpt-4o-mini"]))


# ---------------- OpenAI Messages <-> Google AI Studio 原生转换 ----------------

def _parse_data_uri(uri):
    """解析 data:image/png;base64,xxxx → (mime_type, b64_str) 或 (None, None)。"""
    s = str(uri or "").strip()
    if not s.startswith("data:") or ";base64," not in s:
        return None, None
    head, b64 = s.split(";base64,", 1)
    mime = head[5:].strip().lower() or "image/png"
    if mime == "image/jpg":
        mime = "image/jpeg"
    return mime, b64.strip()


def _openai_part_to_interactions_item(part):
    """将 OpenAI message content 块转换为 Google Interactions API content 元素。"""
    if isinstance(part, str):
        return {"type": "text", "text": part} if part else None
    if not isinstance(part, dict):
        return None
    ptype = str(part.get("type") or "")
    if ptype == "text":
        t = str(part.get("text") or "")
        return {"type": "text", "text": t} if t else None
    if ptype == "image_url":
        iu = part.get("image_url")
        url = iu.get("url") if isinstance(iu, dict) else str(iu or "")
        mime, b64 = _parse_data_uri(url)
        if b64:
            return {"type": "image", "data": b64, "mime_type": mime}
        if url.startswith(("http://", "https://")):
            return {"type": "image", "uri": url}
    return None


def openai_messages_to_interactions(messages, model, extra_body=None):
    """将 OpenAI messages + extra_body 转换为 Google AI Studio /v1beta/interactions 请求体。"""
    norm_model = C.normalize_gemini_model(model)
    sys_parts = []
    steps = []
    for m in (messages or []):
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").lower()
        content = m.get("content")
        if role in ("system", "developer"):
            if isinstance(content, str) and content.strip():
                sys_parts.append(content.strip())
            elif isinstance(content, list):
                for p in content:
                    if isinstance(p, dict) and p.get("type") == "text" and p.get("text"):
                        sys_parts.append(str(p["text"]).strip())
            continue
        items = []
        if isinstance(content, str):
            if content:
                items.append({"type": "text", "text": content})
        elif isinstance(content, list):
            for p in content:
                conv = _openai_part_to_interactions_item(p)
                if conv:
                    items.append(conv)
        if not items:
            continue
        if role == "assistant":
            steps.append({"type": "model_output", "content": items})
        else:
            steps.append({"type": "user_input", "content": items})

    if not steps:
        steps = [{"type": "user_input", "content": [{"type": "text", "text": "Hello"}]}]

    payload = {
        "model": norm_model,
        "input": steps if len(steps) > 1 or steps[0]["type"] != "user_input" else steps[0]["content"],
        "store": False,
    }
    if sys_parts:
        payload["system_instruction"] = "\n\n".join(sys_parts)

    extra = dict(extra_body or {})
    gen_cfg = {}
    if "temperature" in extra:
        gen_cfg["temperature"] = float(extra["temperature"])
    else:
        gen_cfg["temperature"] = 0.85
    max_tok = int(extra.get("max_tokens") or extra.get("max_completion_tokens") or 800)
    if norm_model.lower().startswith(("gemini-4", "gemini-3")):
        max_tok = max(max_tok, 1024)
    gen_cfg["max_output_tokens"] = max_tok

    # Thinking 映射：兼容智谱 thinking 字典与 OpenAI reasoning_effort
    # Gemini 3/4 不支持关闭思考，当调用方传 disabled（如速写/门控）时降为 low 档保速度和预算
    th = extra.get("thinking")
    if isinstance(th, dict):
        if th.get("type") == "enabled":
            lvl = str(th.get("level") or "low").lower()
            if lvl in ("minimal", "low", "medium", "high"):
                gen_cfg["thinking_level"] = "low" if lvl == "minimal" else lvl
        elif th.get("type") == "disabled" and norm_model.lower().startswith(("gemini-4", "gemini-3")):
            gen_cfg["thinking_level"] = "low"
    elif extra.get("reasoning_effort"):
        lvl = str(extra["reasoning_effort"]).lower()
        if lvl in ("minimal", "low", "medium", "high"):
            gen_cfg["thinking_level"] = "low" if lvl == "minimal" else lvl

    # Interactions 的结构化输出格式在请求顶层，独立于 generation_config。
    rf = extra.get("response_format")
    if isinstance(rf, dict):
        rft = str(rf.get("type") or "")
        schema_spec = rf.get("json_schema")
        if rft == "json_object" or (rft == "json_schema" and isinstance(schema_spec, dict)):
            response_format = {"type": "text", "mime_type": "application/json"}
            if rft == "json_schema" and schema_spec.get("schema"):
                response_format["schema"] = schema_spec["schema"]
            payload["response_format"] = response_format

    payload["generation_config"] = gen_cfg
    if isinstance(extra.get("tools"), list) and extra["tools"]:
        payload["tools"] = extra["tools"]
    return payload


def _extract_interactions_output(data):
    """从 /v1beta/interactions 响应 JSON 中提取 (text, images_b64, audios_b64, citations, finish_reason, usage)。"""
    texts = []
    images = []
    audios = []
    citations = []
    steps = data.get("steps") if isinstance(data, dict) else None
    if isinstance(steps, list):
        for st in steps:
            if not isinstance(st, dict) or st.get("type") != "model_output":
                continue
            for item in (st.get("content") or []):
                if not isinstance(item, dict):
                    continue
                itype = item.get("type")
                if itype == "text" and item.get("text"):
                    texts.append(str(item["text"]))
                    for ann in (item.get("annotations") or []):
                        if isinstance(ann, dict) and (ann.get("url") or ann.get("uri")):
                            citations.append({
                                "title": str(ann.get("title") or ""),
                                "url": str(ann.get("url") or ann.get("uri") or ""),
                            })
                elif itype == "image" and item.get("data"):
                    images.append((str(item.get("mime_type") or "image/png"), str(item["data"])))
                elif itype == "audio" and item.get("data"):
                    audios.append((str(item.get("mime_type") or "audio/wav"), str(item["data"])))
    # SDK/部分网关兼容字段兜底
    if not texts and isinstance(data.get("output_text"), str) and data["output_text"]:
        texts.append(data["output_text"])
    if not images and isinstance(data.get("output_image"), dict) and data["output_image"].get("data"):
        images.append((str(data["output_image"].get("mime_type") or "image/png"),
                       str(data["output_image"]["data"])))
    if not audios and isinstance(data.get("output_audio"), dict) and data["output_audio"].get("data"):
        audios.append((str(data["output_audio"].get("mime_type") or "audio/wav"),
                       str(data["output_audio"]["data"])))

    raw_usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    in_tok = int(raw_usage.get("input_tokens") or raw_usage.get("prompt_tokens") or 0)
    out_tok = int(raw_usage.get("output_tokens") or raw_usage.get("completion_tokens") or 0)
    tot_tok = int(raw_usage.get("total_tokens") or (in_tok + out_tok))
    status_str = str(data.get("status") or "completed").lower()
    fin = "length" if status_str == "incomplete" else "stop"
    return "".join(texts), images, audios, citations, fin, {
        "prompt_tokens": in_tok,
        "completion_tokens": out_tok,
        "total_tokens": tot_tok,
    }


def _generate_content_fallback(scheme, host, port, prefix, cred, model, messages, extra_body, timeout):
    """兼容仅实现了旧版 /v1beta/models/{model}:generateContent 的第三方 Gemini 反代网关。"""
    norm_model = C.normalize_gemini_model(model)
    sys_parts = []
    contents = []
    for m in (messages or []):
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").lower()
        c = m.get("content")
        if role in ("system", "developer"):
            if isinstance(c, str) and c.strip():
                sys_parts.append(c.strip())
            continue
        parts = []
        if isinstance(c, str) and c:
            parts.append({"text": c})
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and p.get("type") == "text" and p.get("text"):
                    parts.append({"text": str(p["text"])})
                elif isinstance(p, dict) and p.get("type") == "image_url":
                    iu = p.get("image_url")
                    url = iu.get("url") if isinstance(iu, dict) else str(iu or "")
                    mime, b64 = _parse_data_uri(url)
                    if b64:
                        parts.append({"inlineData": {"mimeType": mime, "data": b64}})
        if parts:
            contents.append({"role": "model" if role == "assistant" else "user", "parts": parts})
    extra = dict(extra_body or {})
    gen_cfg = {
        "temperature": float(extra.get("temperature", 0.85)),
        "maxOutputTokens": int(extra.get("max_tokens") or 800),
    }
    rf = extra.get("response_format")
    if isinstance(rf, dict) and rf.get("type") in ("json_object", "json_schema"):
        gen_cfg["responseMimeType"] = "application/json"
    body_obj = {"contents": contents or [{"role": "user", "parts": [{"text": "Hello"}]}],
                "generationConfig": gen_cfg}
    if sys_parts:
        body_obj["systemInstruction"] = {"parts": [{"text": "\n\n".join(sys_parts)}]}
    path = "%s/v1beta/models/%s:generateContent" % (prefix, urllib.parse.quote(norm_model, safe="-._"))
    conn = make_http_conn(host, port, scheme, timeout)
    try:
        conn.request("POST", path, body=json.dumps(body_obj).encode("utf-8"), headers={
            "Content-Type": "application/json",
            "x-goog-api-key": cred,
            "User-Agent": "agy-qq-bot/%s" % C.APP_VERSION,
        })
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        data = json.loads(raw) if raw.strip() else {}
    finally:
        conn.close()
    if resp.status != 200:
        return resp.status, data
    cands = data.get("candidates") or []
    parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
    txt = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and not p.get("thought"))
    fin_raw = str((cands[0].get("finishReason") if cands else "") or "").upper()
    fin = "length" if "MAX_TOKENS" in fin_raw else "stop"
    um = data.get("usageMetadata") or {}
    pt = int(um.get("promptTokenCount") or 0)
    ct = int(um.get("candidatesTokenCount") or 0)
    tt = int(um.get("totalTokenCount") or (pt + ct))
    return 200, {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": txt}, "finish_reason": fin}],
        "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": tt},
    }


def _call_aistudio_native(model, messages, cred, base_url="", timeout=45, extra_body=None):
    """调用 Google AI Studio 原生 Interactions API，返回标准化的 OpenAI 兼容响应结构。"""
    base = str(base_url or "").strip().rstrip("/") or "https://generativelanguage.googleapis.com"
    for suf in ("/v1beta/interactions", "/v1/interactions", "/v1beta", "/v1"):
        if base.endswith(suf):
            base = base[:-len(suf)].rstrip("/")
            break
    scheme, host, port, prefix = check_endpoint_url(base)
    payload = openai_messages_to_interactions(messages, model, extra_body=extra_body)
    path = "%s/v1beta/interactions" % prefix
    conn = make_http_conn(host, port, scheme, timeout)
    try:
        conn.request("POST", path, body=json.dumps(payload).encode("utf-8"), headers={
            "Content-Type": "application/json",
            "x-goog-api-key": cred,
            "Api-Revision": GEMINI_API_REVISION,
            "User-Agent": "agy-qq-bot/%s" % C.APP_VERSION,
        })
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw)
        except ValueError:
            data = {"error": {"message": raw[:240]}}
    finally:
        conn.close()

    # 若用户接入的是旧版第三方反代（无 /v1beta/interactions，返回 404），平滑回退 :generateContent
    if resp.status == 404 and host != "generativelanguage.googleapis.com":
        return _generate_content_fallback(scheme, host, port, prefix, cred, model, messages, extra_body, timeout)

    if resp.status != 200:
        err = data.get("error") if isinstance(data, dict) else None
        if not isinstance(err, dict):
            data = {"error": {"message": str(err or data)[:200]}}
        return resp.status, data

    txt, _imgs, _auds, _cites, fin, usage = _extract_interactions_output(data)
    return 200, {
        "id": data.get("id") or "",
        "model": payload["model"],
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": txt},
            "finish_reason": fin,
        }],
        "usage": usage,
    }


def _sanitize_openai_extra(provider, model, extra_body):
    """按供应商规范化 extra_body，防止智谱专属 `thinking` 字段在 OpenAI / Gemini 报 HTTP 400。"""
    extra = dict(extra_body or {})
    th = extra.pop("thinking", None)
    if provider == "zhipu":
        if th is not None:
            extra["thinking"] = th
        return extra
    if provider == "gemini":
        if isinstance(th, dict):
            if th.get("type") == "enabled":
                lvl = str(th.get("level") or "low").lower()
                if lvl in ("minimal", "low", "medium", "high"):
                    extra["reasoning_effort"] = "low" if lvl == "minimal" else lvl
            elif th.get("type") == "disabled" and str(model or "").lower().startswith(("gemini-4", "gemini-3")):
                extra["reasoning_effort"] = "low"
        if str(model or "").lower().startswith(("gemini-4", "gemini-3")):
            extra["max_tokens"] = max(int(extra.get("max_tokens") or 800), 1024)
        return extra
    # OpenAI o1/o3/o4/gpt-5 等推理模型可映射 reasoning_effort；常规模型直接剥离 thinking
    m_low = str(model or "").lower()
    if isinstance(th, dict) and th.get("type") == "enabled":
        if m_low.startswith(("o1", "o3", "o4", "gpt-5")):
            lvl = str(th.get("level") or "low").lower()
            if lvl in ("low", "medium", "high"):
                extra["reasoning_effort"] = lvl
    return extra


def chat_completion(model, messages, key=None, timeout=45, extra_body=None, session_id=""):
    """统一对话补全入口，签名与返回格式 (status_code, openai_shape_dict) 完全兼容原 glm_chat。"""
    provider, base_url, cred = "aistudio", "", ""
    if isinstance(key, dict):
        cred = str(key.get("key") or "").strip()
        provider = str(key.get("provider") or "zhipu").strip().lower()
        base_url = str(key.get("base_url") or "").strip()
    elif isinstance(key, str) and key.strip():
        cred = key.strip()
        pc = primary_credential()
        provider = pc["provider"] if (pc and pc["key"] == cred) else "zhipu"
        base_url = pc.get("base_url", "") if (pc and pc["key"] == cred) else ""
    else:
        pc = primary_credential()
        if pc:
            cred = pc["key"]
            provider = pc["provider"]
            base_url = pc.get("base_url", "")
    if not cred:
        raise RuntimeError("缺少 API Key：请在 Web 控制台「设置 / 模型与消耗」页录入模型供应商密钥")

    if provider == "anthropic":
        from qq_integrations.anthropic import chat_completion as call_anthropic

        return call_anthropic(model, messages, {"key": cred, "base_url": base_url},
                              timeout=timeout, extra=extra_body)

    if provider == "aistudio":
        return _call_aistudio_native(model, messages, cred, base_url=base_url,
                                     timeout=timeout, extra_body=extra_body)

    if provider == "gemini":
        model = C.normalize_gemini_model(model)

    base, path = C.provider_endpoint(provider, base_url)
    scheme, host, port, prefix = check_endpoint_url(base)
    if prefix and not path.startswith(prefix):
        path = prefix + path

    clean_extra = _sanitize_openai_extra(provider, model, extra_body)
    req_obj = {
        "model": model,
        "messages": messages,
        "temperature": 0.85,
        "max_tokens": 600,
        **clean_extra,
    }
    # OpenAI o1/o3/gpt-5 系列要求 max_completion_tokens
    if provider == "openai" and str(model).lower().startswith(("o1", "o3", "o4", "gpt-5")):
        if "max_tokens" in req_obj and "max_completion_tokens" not in req_obj:
            req_obj["max_completion_tokens"] = req_obj.pop("max_tokens")
        req_obj.pop("temperature", None)

    body = json.dumps(req_obj).encode("utf-8")
    conn = make_http_conn(host, port, scheme, timeout)
    try:
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + cred,
            "User-Agent": "agy-qq-bot/%s" % C.APP_VERSION,
        }
        if C.provider_needs_session(provider) and session_id:
            headers["x-opencode-session"] = session_id
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw)
        except ValueError:
            data = {"error": {"message": raw[:240]}}
        return resp.status, data
    finally:
        conn.close()


# ---------------- 统一生图（Google AI Studio Nano Banana + OpenAI + Zhipu） ----------------

def _save_raw_image(raw_bytes, dest_dir):
    if not raw_bytes or len(raw_bytes) < 32:
        return ""
    ext = ".png"
    if raw_bytes.startswith(b"\xff\xd8"):
        ext = ".jpg"
    elif raw_bytes.startswith(b"RIFF") and b"WEBP" in raw_bytes[:16]:
        ext = ".webp"
    p_dir = pathlib.Path(dest_dir)
    p_dir.mkdir(parents=True, exist_ok=True)
    dest = p_dir / ("gen_%s_%d%s" % (time.strftime("%Y%m%d_%H%M%S"), int(time.time() * 1000) % 1000, ext))
    dest.write_bytes(raw_bytes)
    return str(dest)


def generate_image_aistudio(prompt, api_key, model="", base_url="", dest_dir="", timeout=75):
    """使用 Google AI Studio Nano Banana 模型原生生图。"""
    img_model = str(model or "").strip() or "gemini-nano-banana-2.1"
    if any(img_model.lower().startswith(p) for p in ("gemini-2.5-", "gemini-2.0-", "gemini-1.5-", "gemini-3.1-flash-image")):
        img_model = "gemini-nano-banana-2.1"
    base = str(base_url or "").strip().rstrip("/") or "https://generativelanguage.googleapis.com"
    for suf in ("/v1beta/interactions", "/v1beta/openai", "/v1beta", "/v1"):
        if base.endswith(suf):
            base = base[:-len(suf)].rstrip("/")
            break
    scheme, host, port, prefix = check_endpoint_url(base)
    payload = {
        "model": img_model,
        "input": [{"type": "text", "text": str(prompt)[:500]}],
        "store": False,
    }
    conn = make_http_conn(host, port, scheme, timeout)
    try:
        conn.request("POST", "%s/v1beta/interactions" % prefix,
                     body=json.dumps(payload).encode("utf-8"),
                     headers={
                         "Content-Type": "application/json",
                         "x-goog-api-key": api_key,
                         "Api-Revision": GEMINI_API_REVISION,
                         "User-Agent": "agy-qq-bot/%s" % C.APP_VERSION,
                     })
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        data = json.loads(raw) if raw.strip() else {}
    finally:
        conn.close()
    if resp.status != 200:
        return "", "HTTP %d: %s" % (resp.status, str((data.get("error") or data))[:140])
    _txt, imgs, _auds, _cites, _fin, _u = _extract_interactions_output(data)
    if not imgs:
        return "", "响应中未包含生成的图片数据"
    img_bytes = base64.b64decode(imgs[-1][1])
    saved = _save_raw_image(img_bytes, dest_dir or os.path.join(C.DATA_DIR, "images"))
    return saved, ""


def generate_image_openai(prompt, api_key, model="", base_url="", dest_dir="",
                          download_fn=None, timeout=75):
    """调用标准 OpenAI 兼容 /images/generations 接口（支持 b64_json 与 url）。"""
    b = str(base_url or "").strip().rstrip("/") or "https://api.openai.com/v1"
    for suf in ("/chat/completions", "/images/generations", "/models"):
        if b.endswith(suf):
            b = b[:-len(suf)].rstrip("/")
            break
    if not b.endswith(("/v1", "/v4")):
        b = b + "/v1"
    scheme, host, port, prefix = check_endpoint_url(b)
    img_model = str(model or "").strip() or ("cogview-3-flash" if "bigmodel.cn" in host else "gpt-image-1")
    payload = {"model": img_model, "prompt": str(prompt)[:400], "n": 1}
    conn = make_http_conn(host, port, scheme, timeout)
    try:
        conn.request("POST", "%s/images/generations" % prefix,
                     body=json.dumps(payload).encode("utf-8"),
                     headers={
                         "Content-Type": "application/json",
                         "Authorization": "Bearer " + api_key,
                         "User-Agent": "agy-qq-bot/%s" % C.APP_VERSION,
                     })
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        data = json.loads(raw) if raw.strip() else {}
    finally:
        conn.close()
    if resp.status != 200:
        return "", "HTTP %d: %s" % (resp.status, str((data.get("error") or data))[:140])
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        return "", "images/generations 返回空列表"
    first = items[0] if isinstance(items[0], dict) else {}
    if first.get("b64_json"):
        img_bytes = base64.b64decode(first["b64_json"])
        saved = _save_raw_image(img_bytes, dest_dir or os.path.join(C.DATA_DIR, "images"))
        return saved, ""
    img_url = str(first.get("url") or "").strip()
    if img_url and download_fn:
        target = os.path.join(dest_dir or os.path.join(C.DATA_DIR, "images"),
                              "gen_%s.png" % time.strftime("%Y%m%d_%H%M%S"))
        if download_fn(img_url, target):
            return target, ""
    return "", "未能获取或下载生成图片"


def generate_image_unified(prompt, dest_dir=None, download_fn=None, log_fn=None):
    """统一生图入口：按 app_config.image_provider 自动或指定渠道调用。"""
    cfg = C.load_app_config()
    mode = str(cfg.get("image_provider") or "auto").strip().lower()
    override_model = str(cfg.get("image_model") or "").strip()
    override_base = str(cfg.get("image_base_url") or "").strip()
    override_key = str(cfg.get("image_api_key") or "").strip()
    out_dir = dest_dir or os.path.join(C.DATA_DIR, "images")
    creds = load_all_credentials()

    candidates = []
    if mode in ("aistudio", "gemini"):
        k = override_key or (primary_credential("aistudio") or {}).get("key", "")
        if k:
            candidates.append(("aistudio", k, override_model, override_base))
    elif mode in ("openai", "custom"):
        pc = primary_credential("openai") or primary_credential("custom") or {}
        k = override_key or pc.get("key", "")
        b = override_base or pc.get("base_url", "") or "https://api.openai.com/v1"
        if k:
            candidates.append(("openai", k, override_model, b))
    elif mode == "zhipu":
        pc = primary_credential("zhipu") or {}
        k = override_key or pc.get("key", "")
        if k:
            candidates.append(("openai", k, override_model or "cogview-3-flash",
                               "https://open.bigmodel.cn/api/paas/v4"))
    else:
        # auto：按主 Key 优先 → Google AI Studio → OpenAI/Custom → 智谱
        ordered = sorted(creds, key=lambda x: (0 if x.get("is_primary") else 1))
        for c in ordered:
            p = c["provider"]
            if p in ("aistudio", "gemini"):
                candidates.append(("aistudio", c["key"], override_model, override_base or c.get("base_url", "")))
            elif p in ("openai", "siliconflow", "custom"):
                b = override_base or c.get("base_url", "") or (
                    "https://api.siliconflow.cn/v1" if p == "siliconflow" else "https://api.openai.com/v1")
                m = override_model or ("Kwai-Kolors/Kolors" if p == "siliconflow" else "gpt-image-1")
                candidates.append(("openai", c["key"], m, b))
            elif p == "zhipu":
                candidates.append(("openai", c["key"], override_model or "cogview-3-flash",
                                   "https://open.bigmodel.cn/api/paas/v4"))

    for kind, key, mdl, base in candidates:
        try:
            if kind == "aistudio":
                path, err = generate_image_aistudio(prompt, key, model=mdl, base_url=base, dest_dir=out_dir)
            else:
                path, err = generate_image_openai(prompt, key, model=mdl, base_url=base,
                                                  dest_dir=out_dir, download_fn=download_fn)
            if path:
                return path
            if log_fn and err:
                log_fn("AGENT_DRAW_FAIL provider=%s %s" % (kind, err[:140]))
        except Exception as e:
            if log_fn:
                log_fn("AGENT_DRAW_ERR provider=%s %r" % (kind, e))
    return ""


# ---------------- 统一联网搜索（Google Search Grounding + Zhipu + Bing） ----------------

def search_aistudio_grounding(query, api_key, base_url="", timeout=25):
    """通过 Google AI Studio 原生 google_search 工具执行实时联网检索并提取摘要与来源。"""
    q = str(query or "").strip()[:120]
    if not q or not api_key:
        return ""
    base = str(base_url or "").strip().rstrip("/") or "https://generativelanguage.googleapis.com"
    for suf in ("/v1beta/interactions", "/v1beta/openai", "/v1beta", "/v1"):
        if base.endswith(suf):
            base = base[:-len(suf)].rstrip("/")
            break
    scheme, host, port, prefix = check_endpoint_url(base)
    payload = {
        "model": "gemini-4-hydrogen",
        "input": "请检索以下问题的最新事实并分条简要列出要点（不超过 5 条）：\n" + q,
        "tools": [{"type": "google_search"}],
        "store": False,
        "generation_config": {"max_output_tokens": 500, "temperature": 0.2},
    }
    conn = make_http_conn(host, port, scheme, timeout)
    try:
        conn.request("POST", "%s/v1beta/interactions" % prefix,
                     body=json.dumps(payload).encode("utf-8"),
                     headers={
                         "Content-Type": "application/json",
                         "x-goog-api-key": api_key,
                         "Api-Revision": GEMINI_API_REVISION,
                         "User-Agent": "agy-qq-bot/%s" % C.APP_VERSION,
                     })
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        data = json.loads(raw) if raw.strip() else {}
    finally:
        conn.close()
    if resp.status != 200:
        return ""
    txt, _imgs, _auds, cites, _fin, _u = _extract_interactions_output(data)
    txt = txt.strip()
    if not txt:
        return ""
    if cites:
        seen_u = set()
        src_lines = []
        for c in cites[:4]:
            u = c.get("url") or ""
            if u and u not in seen_u:
                seen_u.add(u)
                src_lines.append("%s (%s)" % (c.get("title") or "来源", urllib.parse.urlsplit(u).netloc or u[:40]))
        if src_lines:
            txt += "\n来源：" + "；".join(src_lines)
    return txt[:900]


# ---------------- Google AI Studio 原生 TTS + OpenAI 兼容 TTS ----------------

def synthesize_gemini_tts(text, api_key="", voice="Kore", model="gemini-3.8-flash-tts",
                          style="", base_url="", timeout=60):
    """使用 Google AI Studio Gemini 3.8 Flash TTS 合成语音，返回 WAV 字节。"""
    key = str(api_key or "").strip()
    if not key:
        pc = primary_credential("aistudio")
        key = pc["key"] if pc else ""
    if not key:
        raise RuntimeError("未找到 Google AI Studio API Key（请在模型管理中配置或在语音设置中填写）")
    tts_model = str(model or "gemini-3.8-flash-tts").strip()
    if tts_model == "gemini-3.1-flash-tts-preview":
        tts_model = "gemini-3.8-flash-tts"
    v_name = str(voice or "Kore").strip()
    base = str(base_url or "").strip().rstrip("/") or "https://generativelanguage.googleapis.com"
    for suf in ("/v1beta/interactions", "/v1beta/openai", "/v1beta", "/v1"):
        if base.endswith(suf):
            base = base[:-len(suf)].rstrip("/")
            break
    scheme, host, port, prefix = check_endpoint_url(base)
    text_block = {"type": "text", "text": str(text)}
    if str(style or "").strip():
        text_block["annotations"] = [{"type": "speech_metadata", "style": str(style).strip()[:80]}]
    payload = {
        "model": tts_model,
        "input": [{"type": "user_input", "content": [text_block]}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": v_name}]},
        "store": False,
    }
    conn = make_http_conn(host, port, scheme, timeout)
    try:
        conn.request("POST", "%s/v1beta/interactions" % prefix,
                     body=json.dumps(payload).encode("utf-8"),
                     headers={
                         "Content-Type": "application/json",
                         "x-goog-api-key": key,
                         "Api-Revision": GEMINI_API_REVISION,
                         "User-Agent": "agy-qq-bot/%s" % C.APP_VERSION,
                     })
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        data = json.loads(raw) if raw.strip() else {}
    finally:
        conn.close()
    if resp.status != 200:
        raise RuntimeError("Gemini TTS HTTP %d: %s" % (resp.status, str((data.get("error") or data))[:180]))
    _txt, _imgs, auds, _cites, _fin, _u = _extract_interactions_output(data)
    if not auds:
        raise RuntimeError("Gemini TTS 未返回音频数据")
    audio_bytes = base64.b64decode(auds[-1][1])
    # Unary 默认返回 WAV；若返回 raw L16 PCM 则补齐 WAV 头
    if audio_bytes[:4] != b"RIFF" and "l16" in auds[-1][0].lower():
        import struct
        n = len(audio_bytes)
        header = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + n, b"WAVE",
                             b"fmt ", 16, 1, 1, 24000, 48000, 2, 16, b"data", n)
        return header + audio_bytes
    return audio_bytes


def post_openai_audio_speech(base_url, key, model, voice, text, timeout=90, audio_format="mp3"):
    """POST <base>/audio/speech → 音频字节（支持 https:// 与本地 http:// OpenAI 兼容 TTS 服务）。"""
    b = str(base_url or "").strip().rstrip("/") or "https://api.openai.com/v1"
    for suf in ("/audio/speech", "/chat/completions"):
        if b.endswith(suf):
            b = b[:-len(suf)].rstrip("/")
            break
    scheme, host, port, prefix = check_endpoint_url(b)
    path = "%s/audio/speech" % prefix
    payload = {"model": str(model or "tts-1"), "input": str(text), "voice": str(voice or "alloy")}
    if audio_format:
        payload["response_format"] = audio_format
    headers = {"Content-Type": "application/json", "User-Agent": "agy-qq-bot/%s" % C.APP_VERSION}
    if str(key or "").strip():
        headers["Authorization"] = "Bearer " + str(key).strip()
    conn = make_http_conn(host, port, scheme, timeout)
    try:
        conn.request("POST", path, body=json.dumps(payload).encode("utf-8"), headers=headers)
        r = conn.getresponse()
        data = r.read()
    finally:
        conn.close()
    if r.status != 200:
        raise RuntimeError("HTTP %d: %s" % (r.status, data[:160].decode("utf-8", "replace")))
    return data
