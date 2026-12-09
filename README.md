# Web QQBot — 独立 Web 与 Docker 平台

本次重构增加 Docker 平台运行模式、Web 登录会话、受限协议容器管理、通用 Agent 任务队列，以及 Anthropic Messages 适配。现有机器人、人设、记忆和沙盒功能继续复用。

## Docker 快速开始

安装 Docker Engine（Linux）或 Docker Desktop 的 Linux 容器模式（Windows），在本仓库目录执行：

```sh
docker compose up -d --build --wait
docker compose exec -T app cat /data/ui_token
```

打开 `http://127.0.0.1:39765`，使用第二条命令在本机显示的管理员令牌登录。该令牌用于首次浏览器会话认证，请勿分享。默认运行 Mock 沙盒；接入真实 QQ 需要按协议部署文档配置并扫码。

- [平台部署、数据迁移与恢复](docs/platform.md)
- [NapCat / SnowLuma 与运行时控制器](docs/runtime.md)
- [Codex / Claude Code、MCP / Skill 与 Anthropic API](docs/integrations.md)

每个 Compose 项目运行一套完整机器人；部署多套时使用不同项目名、实例 ID、Web 端口和独立数据卷。页面中的协议容器管理控制当前机器人对应的协议端。

```sh
python -m unittest discover -s tests -p "test_*.py" -v
python tests/test_e2e.py
```

仓库附带 Windows/Linux 测试与 Docker 构建工作流。具体实机验收状态以交付报告为准；Mock 测试不代表真实 QQ 登录或付费模型已验证。

---

## 旧版使用说明

以下保留原有本机启动、Antigravity 插件和功能介绍；Docker 平台部署优先参考上面的新文档。

# AGY QQ Bot — 跨平台 Web 应用 & Antigravity 插件版 AI QQ 机器人

基于 [Pigeon2333/zcode-qq-bot](https://github.com/Pigeon2333/zcode-qq-bot) 深度移植与增强的跨平台（Linux / macOS / Windows）自治 QQ 机器人。既可作为**零外部依赖的独立 Web 应用**直接在浏览器运行管理，也可作为 **Google Antigravity 插件**通过侧栏面板与 MCP 工具双向协同。

---

## 核心特性

1. **原生独立 Web 应用 + 在线沙盒试聊**
   - 无需安装桌面 GUI 依赖（零第三方强制依赖，Python 3 标准库即可运行），一条命令启动完整 Web 管理控制台。
   - 内置 **「沙盒试聊」** 页面与 `MockOneBot` 模拟协议端：未登录真实 QQ 前即可在浏览器内直接测试私聊、群聊 `@`、主人遥控指令、人设切换、长期记忆、生图与工具调用。
2. **原生 Google AI Studio + OpenAI 全栈兼容**
   - **Google AI Studio 原生接口 (`aistudio`)**：直连 `/v1beta/interactions`，原生支持 `gemini-4-hydrogen` / `gemini-4-neon` / `gemini-4-carbon` / `gemini-3.5-flash-lite` 对话与多模态识图、`gemini-nano-banana-2.1` 生图、`gemini-3.8-flash-tts` 表现力语音合成、以及 `google_search` 实时联网增强（Grounding）。
   - **Google AI Studio OpenAI 兼容层 (`gemini`)**：直连 `/v1beta/openai/chat/completions`。
   - **完整 OpenAI 兼容生态 (`openai` / `deepseek` / `siliconflow` / `openrouter` / `custom`)**：支持 `/chat/completions`、`/images/generations`（`b64_json` & `url`）、`/audio/speech`，并支持开启**本地/局域网网关接入**（如 Ollama `http://127.0.0.1:11434/v1`、vLLM、OneAPI、NewAPI、CLIProxyAPI）。
3. **完整继承原版拟人化与自治能力**
   - 多人设卡片与按群/好友独立路由、群聊氛围自进化学习、按话题检索的长期记忆流。
   - 多模型降级链、按用途选模型（回复 / 接话门控 / 意图判定 / 记忆提炼）、三层表情包库与表情回应。
   - 工具循环（网页正文读取、定时任务、群管禁言/撤回/公告、任务沙箱、设备操控动态授权码）及扩展插件市场（热榜速览、群签到、风格学习、聊天记录导入、B 站订阅等）。
4. **Google Antigravity 双向联动（可选插件模式）**
   - **MCP 客户端桥**：自动发现并复用本机 `~/.gemini/config/` 已安装的 Antigravity MCP 服务。
   - **MCP 服务端 & SEP-1865 侧栏面板**：内置 `.agents/plugins/agy-qq-bot` 工作区插件，提供 `open_qq_console`、`qq_power`、`qq_status`、`qq_send`、`qq_inject`、`qq_inbox_list`、`qq_task_done` 等 15 个 MCP 工具；QQ 里发「`转交Antigravity：<任务>`」即可投递至收件箱并自动拉起后台会话。

---

## 快速开始

### 1. 作为独立 Web 应用启动（推荐）

```bash
cd /home/atsuki/.gemini/antigravity/scratch/agy-qq-bot

# 模式 A：一键启动 Web 控制台 + 内置沙盒模拟器 + 机器人核心（免 QQ 即刻在浏览器对话）
python3 run_web.py --sandbox

# 模式 B：仅启动 Web 控制台（在网页上配置好 Key 与协议后端后再点启动）
python3 run_web.py

# 后台常驻启动 / 查看状态 / 全部停止
python3 run_web.py --sandbox --daemonize
python3 run_web.py --status
python3 run_web.py --stop
```

终端会输出带安全令牌的控制台链接（形如 `http://127.0.0.1:39765/?tk=...`）：
1. 打开 **设置 → 模型与消耗**，选择 `Google AI Studio（原生）` 或 `OpenAI` / `自定义 OpenAI 兼容`，填入 API Key（也可直接设置环境变量 `GEMINI_API_KEY` 或 `OPENAI_API_KEY`）。
2. 打开左侧 **沙盒试聊**，即可立即与机器人对话测试！

### 2. 接入真实 QQ（推荐：VNC + SnowLuma 远程桌面协议容器）

本项目已原生内置 **VNC + SnowLuma (`TomyJan/SnowLuma`)** 协议后端（Linux 默认启用），完美解决容器内 Linux QQ 扫码登录与跨容器图片/语音收发问题：

1. 打开 Web 控制台左侧 **「框架管理」**，可见 **🖥 VNC + SnowLuma 协议控制台** 卡片。
2. 点击卡片内 **「一键拉起容器 (`compose up -d`)」**（或点「仅生成 compose 文件」后在终端启动 `~/.agy-qq-bot/snowluma/docker-compose.yml`；也支持填写远程服务器 IP 连接远端已部署的 VNC + SnowLuma 实例）。
3. 点击 **「🖥 打开 noVNC 远程桌面（扫码登录 QQ）」**（默认 `:6081`），粘贴卡片上生成的 VNC 密码，在浏览器远程桌面中扫码登录 Linux QQ。
4. 点击 **「⚙ 打开 SnowLuma WebUI (`:5099`)」**（卡片可从容器日志自动提取初始密码），确认开启 OneBot v11 正向 WebSocket Server（端口 `3001`，Access Token 粘贴卡片复制的 Token）。
5. 机器人会自动连通 `ws://<host>:3001`，且生图、表情包与 TTS 语音会自动走标准 `base64://` 跨容器传输，无需担心宿主机与容器路径不一致。

（此外在「框架管理」中也保留了通用外部 OneBot v11 模式，兼容 Lagrange、NapCat Docker 等任意 OneBot v11 实现。）

### 3. 在 Antigravity 中作为插件使用

- **工作区自动发现**：在 Antigravity 中将本项目目录 `/home/atsuki/.gemini/antigravity/scratch/agy-qq-bot` 设为当前活跃工作区，内置的 `.agents/plugins/agy-qq-bot` 插件会自动生效。
- **全局安装（可选）**：若希望在任意工作区使用，执行 `python3 install_plugin.py` 即可安装至 `~/.gemini/config/plugins/agy-qq-bot`。

---

## 目录结构

```text
agy-qq-bot/
├── run_web.py                 # 独立 Web 应用一键启动器与运维 CLI
├── install_plugin.py          # 可选：安装为全局 Antigravity 插件辅助脚本
├── scripts/
│   ├── qq_ai_providers.py     # Google AI Studio 原生 + OpenAI 全栈多模态适配层
│   ├── qq_admin_ui.py         # Web 管理控制台 + 在线沙盒试聊 (:39765)
│   ├── qq_daemon.py           # OneBot v11 WebSocket 消息管道 (:39763)
│   ├── qq_bot_agent.py        # 自治 Agent 大脑（模型链/记忆/人设/工具循环, :39764）
│   ├── qq_services.py         # 跨平台进程生命周期与多协议后端管理
│   ├── qq_tts.py              # 多引擎语音合成（Gemini 3.8 TTS / OpenAI / Edge / GSV）
│   ├── qq_mcp.py              # MCP 客户端桥（自动发现 Antigravity 已装 MCP 服务）
│   ├── qq_mcp_server.py       # Antigravity MCP 服务器 + SEP-1865 面板资源
│   └── mock_onebot.py         # 内置 OneBot v11 模拟服务端（免 QQ 联调）
├── .agents/plugins/agy-qq-bot/# Antigravity 原生插件包（plugin.json / MCP / Skill / Rules）
├── market/                    # 内置扩展插件市场包
└── tests/                     # 端到端自动化验证脚本
```

---

## 致谢与许可证

本项目基于 [Pigeon2333/zcode-qq-bot](https://github.com/Pigeon2333/zcode-qq-bot)（作者：从不咕咕的鸽纸）改造开发，遵循原项目 [PolyForm Noncommercial 1.0.0](./LICENSE) 许可证（允许个人学习、研究、修改与非商业分发，保留许可证声明；禁止商业用途）。
