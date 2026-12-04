---
name: agy-qq-bot
description: 管理、调试与联动 AGY QQ 机器人（独立 Web 应用 + Antigravity MCP 插件）。当用户要求启动/停止 QQ 机器人、配置 Google AI Studio 或 OpenAI 模型、管理人设与长期记忆、在沙盒测试对话、部署 Docker NapCat、或处理 QQ 转交收件箱任务时激活本技能。
---

# AGY QQ Bot — Web 应用与 Antigravity 联动技能

本项目既可作为**独立跨平台 Web 应用**运行（浏览器直接访问控制台），也可在 **Google Antigravity** 中通过 MCP 工具与侧栏面板双向协同。

## 1. 快速启动（独立 Web 应用模式）

在项目根目录执行：

```bash
python3 run_web.py
```

- 自动初始化 `~/.agy-qq-bot/` 数据目录与安全访问令牌，并打印带免密令牌的完整浏览器访问链接（默认 `http://127.0.0.1:39765/?tk=<token>`）。
- 附加参数：
  - `python3 run_web.py --start-bot`：同时启动 Web 控制台 + 消息守护进程 (`daemon`) + 自治大脑 (`agent`)。
  - `python3 run_web.py --sandbox`：一键启用内置 `MockOneBot` 沙盒模拟服务端（无需登录真实 QQ 即可在 Web 控制台「沙盒对话测试」页完整体验聊天、识图、生图、记忆、工具循环与群管）。

## 2. MCP 工具一览（Antigravity 直控机器人）

启用本插件后可直接调用以下 MCP 工具：

- `open_qq_console`：在 Antigravity 侧栏打开可视化控制台，并返回独立浏览器 URL。
- `qq_power(action="start"|"stop"|"status")`：一键启停机器人服务或查看状态。
- `qq_inbox_list` / `qq_task_done(task_file, result)`：读取主人从 QQ 发来的「转交Antigravity：<任务>」待办清单，完成后回传结果至主人 QQ。
- `qq_status` / `qq_logs`：查看在线状态、模型健康度、统计与脱敏运行日志。
- `qq_send` / `qq_notify` / `qq_inject`：发送真实消息、向主人发 `[Antigravity]` 通知、或向沙盒注入模拟消息。
- `qq_persona_list` / `qq_persona_switch` / `qq_memory_add` / `qq_config_get` / `qq_config_set` / `qq_sticker_add`：动态调整人设、记忆、配置与表情包。

## 3. 模型与多模态接口支持

- **Google AI Studio（原生 Gemini API，`provider="aistudio"`）**：
  - 对话/视觉/结构化 JSON：`gemini-4-hydrogen`（推荐主力）、`gemini-4-neon`、`gemini-4-carbon`、`gemini-3.5-flash-lite`
  - 原生生图：`gemini-nano-banana-2.1`、`gemini-3-pro-image`
  - 原生语音合成（TTS）：`gemini-3.8-flash-tts`（`Kore`、`Aoede`、`Puck` 等音色 + 语气引导）
  - 实时联网检索：`tools=[{"type": "google_search"}]` Grounding
- **Google AI Studio（OpenAI 兼容格式，`provider="gemini"`）**：`/v1beta/openai/chat/completions`
- **OpenAI 及任意兼容网关（`openai` / `deepseek` / `siliconflow` / `openrouter` / `custom`）**：
  - 支持公网及本机/局域网网关（如 Ollama `http://127.0.0.1:11434/v1`、vLLM、OneAPI、NewAPI、CLIProxyAPI），覆盖 `/chat/completions`、`/images/generations` 与 `/audio/speech`。

## 4. Linux / Docker 接入真实 QQ（NapCat OneBot v11）

Linux 环境下推荐使用「外部 OneBot v11」模式配合 NapCat Docker：

```bash
docker run -d --name napcat \
  -p 3001:3001 -p 6099:6099 \
  --restart always \
  mlikiowa/napcat-docker:latest
```

打开 `http://127.0.0.1:6099/webui` 扫码登录机器人 QQ，并在 Network 中新建 WebSocket Server（监听 `3001` 端口，Token 与 `~/.agy-qq-bot/ws_token` 一致），`daemon` 即会自动连接上线。
