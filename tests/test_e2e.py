#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端自动化验证测试套件：
1. 全量 Python 模块 AST + 导入检查 + 前端内嵌 JS 语法编译检查
2. 本地模拟 Google AI Studio (/v1beta/interactions) 与 OpenAI (/v1/*) 双网关测试：
   - 对话补全 + 多模态图片 Base64 转换 + JSON 结构化模式
   - Nano Banana 生图 (gemini-nano-banana-2.1) 与 OpenAI b64_json 生图
   - Gemini 3.8 Flash TTS 与 OpenAI /v1/audio/speech 语音合成
   - Google Search Grounding 实时检索
3. 独立数据目录拉起完整服务栈 (Web UI + MockOneBot + Daemon + Agent)：
   - Web API 添加本地 AI Studio / OpenAI Key
   - Web 沙盒 (/api/sandbox/send -> daemon -> agent -> mock AI Studio -> /api/sandbox/history) 真实对话闭环
4. MCP Server (qq_mcp_server.py) JSON-RPC 握手、工具列表、状态查询与 SEP-1865 面板读取测试
"""

import ast
import base64
import glob
import http.client
import http.server
import json
import os
import pathlib
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

# 1x1 合法 PNG 字节
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


def make_tiny_wav():
    pcm = b"\x00\x00" * 2400
    n = len(pcm)
    hdr = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + n, b"WAVE",
                      b"fmt ", 16, 1, 1, 24000, 48000, 2, 16, b"data", n)
    return hdr + pcm


TINY_WAV = make_tiny_wav()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class MockAIGatewayHandler(http.server.BaseHTTPRequestHandler):
    requests_log = []

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        body = json.loads(raw) if raw.strip() else {}
        self.__class__.requests_log.append((self.path, dict(self.headers), body))

        # 1) Google AI Studio Native /v1beta/interactions
        if self.path.endswith("/v1beta/interactions"):
            gen_cfg = body.get("generation_config") or {}
            misplaced = next((field for field in (
                "thinking_config", "response_mime_type", "response_schema"
            ) if field in gen_cfg), None)
            if misplaced:
                data = json.dumps({"error": {"message": (
                    f"Unknown parameter '{misplaced}' at 'generation_config'."
                )}}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            model = str(body.get("model") or "")
            rf = body.get("response_format") or {}
            tools = body.get("tools") or []
            if "banana" in model or "image" in model:
                resp = {
                    "id": "int_img_1",
                    "status": "completed",
                    "steps": [{
                        "type": "model_output",
                        "content": [{
                            "type": "image",
                            "mime_type": "image/png",
                            "data": base64.b64encode(TINY_PNG).decode("ascii"),
                        }],
                    }],
                    "usage": {"input_tokens": 12, "output_tokens": 256, "total_tokens": 268},
                }
            elif rf.get("type") == "audio" or "tts" in model:
                resp = {
                    "id": "int_tts_1",
                    "status": "completed",
                    "steps": [{
                        "type": "model_output",
                        "content": [{
                            "type": "audio",
                            "mime_type": "audio/wav",
                            "data": base64.b64encode(TINY_WAV).decode("ascii"),
                        }],
                    }],
                    "usage": {"input_tokens": 10, "output_tokens": 50, "total_tokens": 60},
                }
            elif any(isinstance(t, dict) and t.get("type") == "google_search" for t in tools):
                resp = {
                    "id": "int_search_1",
                    "status": "completed",
                    "steps": [{
                        "type": "model_output",
                        "content": [{
                            "type": "text",
                            "text": "- 今日快讯：Gemini 4 与 Antigravity 生态运行正常",
                            "annotations": [{"title": "Google AI Blog", "url": "https://blog.google/ai"}],
                        }],
                    }],
                    "usage": {"input_tokens": 20, "output_tokens": 30, "total_tokens": 50},
                }
            else:
                if rf.get("type") == "text" and rf.get("mime_type") == "application/json":
                    out_txt = json.dumps({"reply": "你好呀！我是接入了 Google AI Studio 的机器人～", "react": ""}, ensure_ascii=False)
                else:
                    out_txt = "你好呀！我是接入了 Google AI Studio 的机器人～"
                resp = {
                    "id": "int_chat_1",
                    "status": "completed",
                    "steps": [{
                        "type": "model_output",
                        "content": [{"type": "text", "text": out_txt}],
                    }],
                    "usage": {"input_tokens": 42, "output_tokens": 18, "total_tokens": 60},
                }
            data = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        # 2) OpenAI /chat/completions
        if self.path.endswith("/chat/completions"):
            rf = body.get("response_format") or {}
            if isinstance(rf, dict) and rf.get("type") in ("json_object", "json_schema"):
                txt = json.dumps({"reply": "这是来自 OpenAI 兼容接口的回复！"}, ensure_ascii=False)
            else:
                txt = "这是来自 OpenAI 兼容接口的回复！"
            resp = {
                "id": "chatcmpl_1",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": txt}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 25, "completion_tokens": 12, "total_tokens": 37},
            }
            data = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        # 3) OpenAI /images/generations
        if self.path.endswith("/images/generations"):
            resp = {"data": [{"b64_json": base64.b64encode(TINY_PNG).decode("ascii")}]}
            data = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        # 4) OpenAI /audio/speech
        if self.path.endswith("/audio/speech"):
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(TINY_WAV)))
            self.end_headers()
            self.wfile.write(TINY_WAV)
            return

        self.send_response(404)
        self.end_headers()


def step1_syntax_and_js():
    print("[1/4] 校验全部 Python AST 与 Web 控制台内嵌 JS 语法...")
    py_files = (
        [str(ROOT / "run_web.py"), str(ROOT / "install_plugin.py")]
        + glob.glob(str(SCRIPTS / "*.py"))
        + glob.glob(str(SCRIPTS / "plugins" / "*" / "*.py"))
    )
    for pf in sorted(py_files):
        src = pathlib.Path(pf).read_text(encoding="utf-8")
        ast.parse(src, filename=pf)
    print("  ✓ %d 个 Python 文件 AST 解析通过" % len(py_files))

    # 提取 qq_admin_ui.py 的 PAGE 里的 <script> 做语法编译检查（若系统装有 node）
    node_bin = shutil.which("node")
    if node_bin:
        ui_src = (SCRIPTS / "qq_admin_ui.py").read_text(encoding="utf-8")
        m = re.search(r"<script>([\s\S]*?)</script>", ui_src)
        assert m, "未找到内嵌 <script>"
        js_code = m.group(1).replace("__UITOKEN__", "0" * 32)
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
            tf.write(js_code)
            tf_path = tf.name
        try:
            r = subprocess.run(
                [node_bin, "-e", f"const fs=require('fs'); new Function(fs.readFileSync({json.dumps(tf_path)},'utf8'));"],
                capture_output=True, text=True, encoding="utf-8", timeout=10,
            )
            assert r.returncode == 0, "前端 JS 语法错误: " + (r.stderr or r.stdout)
            print("  ✓ Web 控制台内嵌 JavaScript 语法通过 node 编译校验")
        finally:
            os.unlink(tf_path)


def step2_ai_providers_unit(gw_url):
    print("[2/4] 验证 Google AI Studio 原生接口与 OpenAI 兼容多模态层...")
    import qq_ai_providers as AI
    import qq_common as C

    assert C.normalize_gemini_model("gemini-2.5-flash") == "gemini-4-hydrogen"
    assert C.normalize_gemini_model("gemini-4-neon") == "gemini-4-neon"

    # Google AI Studio 原生 Chat + Vision
    uri = "data:image/jpg;base64," + base64.b64encode(TINY_PNG).decode("ascii")
    msgs = [
        {"role": "system", "content": "你是测试助手"},
        {"role": "user", "content": [
            {"type": "text", "text": "看看这张图"},
            {"type": "image_url", "image_url": {"url": uri}},
        ]},
    ]
    st, data = AI.chat_completion(
        "gemini-4-hydrogen", msgs,
        key={"key": "test_gemini_key", "provider": "aistudio", "base_url": gw_url},
        extra_body={"thinking": {"type": "disabled"}, "max_tokens": 200},
    )
    assert st == 200 and "Google AI Studio" in data["choices"][0]["message"]["content"], data
    print("  ✓ Google AI Studio 原生对话 + 多模态图片 (image/jpg->image/jpeg) 通过")

    # 覆盖真实 QQ 回复的推理选项及 JSON 输出约定，校验经过 HTTP 发送的请求。
    schema = {"type": "object", "properties": {"reply": {"type": "string"}},
              "required": ["reply"]}
    for level, response_format in (
        ("high", {"type": "json_object"}),
        ("low", {"type": "json_schema", "json_schema": {"name": "reply", "schema": schema}}),
    ):
        status, result = AI.chat_completion(
            "gemini-4-hydrogen", [{"role": "user", "content": "请用 JSON 回复"}],
            key={"key": "test_gemini_key", "provider": "aistudio", "base_url": gw_url},
            extra_body={"thinking": {"type": "enabled", "level": level},
                        "response_format": response_format},
        )
        assert status == 200, result
        reply = json.loads(result["choices"][0]["message"]["content"])
        assert "Google AI Studio" in reply["reply"], reply
        path, _, request = MockAIGatewayHandler.requests_log[-1]
        assert path == "/v1beta/interactions", path
        assert request["generation_config"]["thinking_level"] == level, request
        assert request["response_format"]["type"] == "text", request
        assert request["response_format"]["mime_type"] == "application/json", request
        if response_format["type"] == "json_schema":
            assert request["response_format"]["schema"] == schema, request
    print("  ✓ Google AI Studio 原生推理参数和结构化回复请求格式通过")

    # Google AI Studio 原生生图
    with tempfile.TemporaryDirectory() as td:
        img_p, err = AI.generate_image_aistudio("一只橘猫", "test_gemini_key", base_url=gw_url, dest_dir=td)
        assert img_p and os.path.isfile(img_p), err
        print("  ✓ Google AI Studio Nano Banana 2.1 生图通过 -> %s" % os.path.basename(img_p))

        # Google AI Studio TTS
        wav_b = AI.synthesize_gemini_tts("你好世界", api_key="test_gemini_key", voice="Kore",
                                         style="cheerful", base_url=gw_url)
        assert wav_b[:4] == b"RIFF" and len(wav_b) > 100
        print("  ✓ Google AI Studio Gemini 3.8 Flash TTS 合成通过 (%d bytes)" % len(wav_b))

        # Google Search Grounding
        sr = AI.search_aistudio_grounding("今日AI新闻", "test_gemini_key", base_url=gw_url)
        assert "今日快讯" in sr and "blog.google" in sr, sr
        print("  ✓ Google AI Studio Search Grounding 检索通过")

        # OpenAI Chat + Image + TTS
        st2, data2 = AI.chat_completion(
            "gpt-4o-mini", [{"role": "user", "content": "hi"}],
            key={"key": "sk-test", "provider": "custom", "base_url": gw_url + "/v1"},
            extra_body={"thinking": {"type": "enabled", "level": "low"}},
        )
        assert st2 == 200 and "OpenAI" in data2["choices"][0]["message"]["content"], data2
        # 确保智谱专属 thinking 字段已从 OpenAI 请求体剥离
        last_openai_body = MockAIGatewayHandler.requests_log[-1][2]
        assert "thinking" not in last_openai_body, last_openai_body

        img_p2, err2 = AI.generate_image_openai("cyber cat", "sk-test", base_url=gw_url + "/v1", dest_dir=td)
        assert img_p2 and os.path.isfile(img_p2), err2
        aud_b2 = AI.post_openai_audio_speech(gw_url + "/v1", "sk-test", "tts-1", "nova", "hello")
        assert aud_b2[:4] == b"RIFF"
        print("  ✓ OpenAI 兼容 Chat / Images (b64_json) / Audio Speech 全链路通过")


def step3_full_stack_sandbox_and_mcp(gw_url):
    print("[3/4] 启动隔离沙盒环境验证 Web 控制台 + Daemon + Agent 对话闭环...")
    td = tempfile.mkdtemp(prefix="agy_qqbot_e2e_")
    ui_port = free_port()
    dm_port = free_port()
    ag_port = free_port()
    mk_ws = free_port()
    mk_api = free_port()

    cfg = {
        "protocol_backend": "mock",
        "ui_port": ui_port,
        "daemon_port": dm_port,
        "agent_admin_port": ag_port,
        "mock_ws_port": mk_ws,
        "mock_api_port": mk_api,
        "allow_local_api": True,
        "owner_qq": "10001",
        "bot_qq": "888888",
        "zcode_bridge_enabled": True,
        "zcode_handoff_enabled": True,
        "zcode_notify_enabled": True,
    }
    pathlib.Path(td, "app_config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    pathlib.Path(td, "model_chain.json").write_text(
        json.dumps({"models": ["gemini-4-hydrogen"]}), encoding="utf-8"
    )
    env = dict(os.environ, QQBOT_DATA_DIR=td, PYTHONIOENCODING="utf-8")

    try:
        r = subprocess.run(
            [sys.executable, str(ROOT / "run_web.py"), "--sandbox", "--daemonize", "--no-browser"],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=35,
        )
        assert r.returncode == 0, r.stdout + "\n" + r.stderr
        ui_token = pathlib.Path(td, "ui_token").read_text(encoding="utf-8").strip()
        assert len(ui_token) >= 24

        def ui_req(method, path, body=None):
            c = http.client.HTTPConnection("127.0.0.1", ui_port, timeout=10)
            hdrs = {"X-UI-Token": ui_token}
            payload = None
            if body is not None:
                hdrs["Content-Type"] = "application/json"
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            c.request(method, path, body=payload, headers=hdrs)
            resp = c.getresponse()
            raw = resp.read().decode("utf-8", "replace")
            c.close()
            return resp.status, json.loads(raw)

        # 通过 Web API 添加 Google AI Studio Key（指向本地 Mock 网关）
        code, res = ui_req("POST", "/api/keys/add", {
            "label": "MockAIStudio",
            "provider": "aistudio",
            "base_url": gw_url,
            "key": "AIzaSyMockKeyForIntegrationTest",
        })
        assert code == 200 and res.get("ok"), res

        # 1) 在沙盒发送主人指令「状态」
        code, res = ui_req("POST", "/api/sandbox/send", {
            "chat_type": "private",
            "chat_id": "10001",
            "user_id": "10001",
            "nickname": "主人",
            "text": "状态",
        })
        assert code == 200 and res.get("ok"), res

        # 轮询沙盒历史等待机器人回复「管道：运行」
        bot_replied_cmd = False
        for _ in range(25):
            time.sleep(0.4)
            _, h = ui_req("GET", "/api/sandbox/history?chat_type=private&chat_id=10001")
            items = h.get("items") or []
            if any(x.get("is_bot") and "管道：" in str(x.get("text") or "") for x in items):
                bot_replied_cmd = True
                break
        assert bot_replied_cmd, f"主人指令未收到回复: {items}"
        print("  ✓ Web 沙盒主人指令闭环通过")

        # 2) 在沙盒发送普通群聊 @ 消息，验证经过 Agent -> Google AI Studio -> MockOneBot -> 历史回显
        code, res = ui_req("POST", "/api/sandbox/send", {
            "chat_type": "group",
            "chat_id": "999999",
            "user_id": "20002",
            "nickname": "群友小王",
            "text": "你好呀，今天心情怎么样？",
            "at_bot": True,
        })
        assert code == 200 and res.get("ok"), res

        bot_replied_llm = False
        for _ in range(30):
            time.sleep(0.5)
            _, h = ui_req("GET", "/api/sandbox/history?chat_type=group&chat_id=999999")
            items = h.get("items") or []
            if any(x.get("is_bot") and "Google AI Studio" in str(x.get("text") or "") for x in items):
                bot_replied_llm = True
                break
        assert bot_replied_llm, f"群聊 LLM 回复未到达: {items}"
        print("  ✓ Web 沙盒群聊 @ 机器人 -> Google AI Studio 模型回复闭环通过")

        # 3) 验证 VNC + SnowLuma 协议管理 API 与跨容器 Base64 媒体转换
        code, sl_st = ui_req("GET", "/api/snowluma/status")
        assert code == 200 and sl_st.get("ok"), sl_st
        assert "6081" in sl_st["novnc_url"] and "5099" in sl_st["webui_url"]
        code, sl_wr = ui_req("POST", "/api/snowluma/action", {"action": "write_compose"})
        assert code == 200 and sl_wr.get("ok") and os.path.isfile(sl_wr["compose_path"]), sl_wr
        compose_txt = pathlib.Path(sl_wr["compose_path"]).read_text(encoding="utf-8")
        assert "VNC_PASSWD:" in compose_txt and "SYS_PTRACE" in compose_txt and ":6081" in compose_txt

        # 验证 SnowLuma 模式下图片自动编码为 base64:// 以及容器路径映射
        os.environ["QQBOT_DATA_DIR"] = td
        import importlib
        import qq_common as _C_t
        import qq_daemon as _D_t
        importlib.reload(_C_t)
        importlib.reload(_D_t)
        _, _ = ui_req("POST", "/api/app-config", {"protocol_backend": "snowluma", "onebot_media_mode": "auto"})
        dummy_img = pathlib.Path(td, "snowluma", "data", "test_pic.png")
        dummy_img.parent.mkdir(parents=True, exist_ok=True)
        dummy_img.write_bytes(TINY_PNG)
        dummy_daemon = _D_t.Daemon.__new__(_D_t.Daemon)
        b64_uri = dummy_daemon._encode_media_uri(str(dummy_img))
        assert b64_uri.startswith("base64://"), b64_uri
        mapped = dummy_daemon._resolve_container_path("/app/data/test_pic.png")
        assert mapped and os.path.samefile(mapped, dummy_img), mapped
        _, _ = ui_req("POST", "/api/app-config", {"protocol_backend": "mock"})
        print("  ✓ VNC + SnowLuma 容器编排生成、容器路径映射与 Base64 媒体通道校验通过")

        # [4/4] 测试 MCP Server (qq_mcp_server.py)
        print("[4/4] 验证 Antigravity MCP 服务器与 SEP-1865 面板资源...")
        mcp_reqs = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "open_qq_console", "arguments": {}}}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "ui://qq-bot/panel.html"}}),
        ]) + "\n"
        mr = subprocess.run(
            [sys.executable, str(SCRIPTS / "qq_mcp_server.py")],
            input=mcp_reqs, env=env, capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        assert mr.returncode == 0, mr.stderr
        resps = [json.loads(ln) for ln in mr.stdout.splitlines() if ln.strip()]
        assert len(resps) == 4, resps
        tool_names = {t["name"] for t in resps[1]["result"]["tools"]}
        assert {"open_qq_console", "qq_power", "qq_inbox_list", "qq_status", "qq_send"}.issubset(tool_names)
        open_res = json.loads(resps[2]["result"]["content"][0]["text"])
        assert open_res["ok"] and f":{ui_port}/?tk=" in open_res["web_url"]
        panel_contents = resps[3]["result"]["contents"][0]
        assert panel_contents["mimeType"] == "text/html;profile=mcp-app"
        assert "ui/initialize" in panel_contents["text"] and ui_token in panel_contents["text"]
        print("  ✓ MCP 工具集与 SEP-1865 侧栏面板 HTML 注入校验通过")

    except Exception:
        for lf in ("daemon.log", "agent.log", "ui.log", "mock_onebot.log"):
            lp = pathlib.Path(td, "logs", lf)
            if lp.is_file():
                print(f"\n--- {lf} ---\n" + lp.read_text(encoding="utf-8", errors="replace")[-2000:])
        raise
    finally:
        subprocess.run([sys.executable, str(ROOT / "run_web.py"), "--stop"],
                       env=env, capture_output=True, timeout=20)
        shutil.rmtree(td, ignore_errors=True)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    step1_syntax_and_js()
    gw_port = free_port()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", gw_port), MockAIGatewayHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        gw_url = f"http://127.0.0.1:{gw_port}"
        step2_ai_providers_unit(gw_url)
        step3_full_stack_sandbox_and_mcp(gw_url)
    finally:
        srv.shutdown()
    print("\nALL E2E TESTS PASSED!")


if __name__ == "__main__":
    main()
