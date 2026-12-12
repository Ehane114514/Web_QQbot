# Web QQBot

在浏览器里管理 QQ 机器人。Web 控制台负责模型、人设、记忆、群聊和私聊规则；Linux QQ 通过 SnowLuma 或 NapCat 接入。每个 Docker Compose 项目运行一套机器人，有独立的网络和数据卷。平台支持 Linux Docker Engine 和使用 Linux 容器的 Windows Docker Desktop。

## 第一次运行：在沙盒里试聊

在装有 Docker Compose 的机器上执行：

```sh
git clone https://github.com/Ehane114514/Web_QQbot.git
cd Web_QQbot
./start_web.sh docker sandbox   # 自动准备 .env 并启动沙盒容器
./start_web.sh docker token     # 查看随机生成的管理员令牌（也可在 .env 预设 QQBOT_UI_TOKEN）
```

> Windows 用户可在仓库根目录运行 `start_web.bat docker sandbox`（以及 `snowluma` / `napcat` / `down`）。Linux/macOS 还支持 `./start_web.sh docker logs` 与 `./start_web.sh docker down`；如希望固定登录令牌，可在 `.env` 中设置 `QQBOT_UI_TOKEN`（至少 8 位）。

用最后一条命令显示的管理员令牌登录[本机控制台](http://127.0.0.1:39765)。控制台首次进入会自动展示「快速上手引导」，按引导完成以下 3 步即可试聊：
1. 打开 **模型管理** 添加 API Key（支持 Google AI Studio 原生、Anthropic Messages 与 OpenAI 兼容网关）并加入模型；
2. 打开 **设置** 把主人 QQ 设为沙盒测试号（例如 `10001`）；
3. 进入 **沙盒试聊**，点击「查状态」或直接发送消息体验。

日常管理也在同一个控制台中完成。在「人设与风格」调整回复口吻，在「私聊消息」设置私聊范围，在「实例与容器」查看组件状态、启停机器人或审批任务。

打开「对话与能力 → 群聊触发规则」设置全局默认模式。标准模式响应 @机器人或回复机器人，关键词模式还会匹配消息中的关键词，闲聊模式会额外按概率和最短间隔尝试接话。要给某个群单独设置规则，输入群号后编辑并保存。恢复跟随全局会保留该群的暂停和主动发消息设置。群白名单在同一页单独保存。

## 接入真实 QQ

将 [.env.example](.env.example) 复制为仓库根目录的 `.env`，设置随机的 `QQBOT_ONEBOT_TOKEN`。选择下表中的一种协议端，在仓库根目录运行对应命令。需要指定已取得的协议镜像时，可设置 `QQBOT_SNOWLUMA_IMAGE` 或 `QQBOT_NAPCAT_IMAGE`。

| 协议端 | 启动命令 | 首次登录 |
| --- | --- | --- |
| SnowLuma | `./start_web.sh docker snowluma` | 在 [noVNC](http://127.0.0.1:6081/) 登录 Linux QQ，再打开 [SnowLuma 管理页](http://127.0.0.1:5099/)。VNC 密码可通过 `QQBOT_SNOWLUMA_VNC_PASSWORD` 设置。 |
| NapCat | `./start_web.sh docker napcat` | 先在 `.env` 设置独立的 `QQBOT_NAPCAT_WEBUI_TOKEN`，再用它进入 [NapCat WebUI](http://127.0.0.1:6099/webui) 扫码。 |

在协议管理页启用 **OneBot v11 正向 WebSocket 服务端**，监听 `0.0.0.0:3001`，路径为 `/`，Access Token 与 `QQBOT_ONEBOT_TOKEN` 保持一致。平台会通过 Compose 网络连接协议端。回到控制台「状态」，确认 WebSocket 已连接且登录账号正确，再把主人 QQ 改为自己的实际号码，设置私聊白名单，用获准的 QQ 号给机器人发一条消息。

若已有 OneBot 服务，可配置外部 WebSocket 地址。要从网页启停协议容器，可启用独立的运行时控制器。多实例部署时，每套使用不同的 Compose 项目名、实例 ID 和宿主端口。[协议接入与容器管理](docs/runtime.md) · [多实例、备份与迁移](docs/platform.md)

## 从 QQ 把任务交给 Codex 或 Claude Code

在平台设置实际主人 QQ，并按[接入指南](docs/integrations.md)配置任务令牌。宿主 Connector 与平台使用相同的 `QQBOT_CONNECTOR_TOKEN`。在装有相应 CLI 且已登录的宿主机运行 Connector，将工作区 ID（如 `project-a`）绑定到允许访问的本地目录。随后可以在主人私聊中发送：

```text
转交 Codex project-a：概括这个项目的启动步骤
```

在 Web 控制台「实例与容器」审批任务后，匹配的 Connector 会领取任务、运行 CLI 并回传结果。可选 Hook 记录会话开始和结束事件；只读 MCP 提供 `task_list` 和 `task_status`，配套 Skill 说明如何在 Agent 会话中查询进度。[Connector 启动与 Hook 配置](docs/integrations.md) · [任务查询 Skill](skills/web-qqbot-tasks/SKILL.md)

## 模型接口与 Anthropic Messages

| 使用场景 | 配置方式 |
| --- | --- |
| 让 QQ 机器人调用模型 | 在「模型管理」添加凭据，支持 13 类供应商（Google AI Studio 原生/OpenAI 兼容、Anthropic Messages、OpenAI、DeepSeek、硅基流动、OpenRouter、智谱、Kimi、xAI Grok、OpenCode、CommandCode 与自定义 OpenAI 兼容），支持主 Key 切换、反代 Base URL 回显、模型降级链（含清空最后一条）、专用识图模型及默认 Thinking 推理强度。 |
| 让外部客户端调用平台 | 配置 Anthropic 格式的上游、独立网关密钥 `QQBOT_MESSAGES_API_KEY`，并用 `QQBOT_MESSAGES_MODELS` 指定允许的模型。客户端向平台的 `POST /v1/messages` 发送请求，`x-api-key` 使用网关密钥。 |

Messages 网关支持原生 Messages JSON、工具内容块和 SSE 流式回复。开放的端点、支持的请求字段及环境变量见 [Anthropic API 接入说明](docs/integrations.md#anthropic-messages)。

## 项目结构

```text
Web_QQbot/
├── web/                       # 独立零构建静态前端（index.html / style.css / app.js）
├── scripts/                   # 核心服务（qq_admin_ui / qq_bot_agent / qq_daemon / qq_services 等）
├── runtime/                   # 独立协议容器运行时控制器
├── market/                    # 内置扩展插件市场包（含 iframe 沙箱页面）
├── start_web.sh / .bat        # 本机启动与 Docker Compose 一键封装脚本
├── run_web.py                 # 本机单机沙盒与运维 CLI
├── container_entrypoint.py    # 容器前台进程监督入口
└── compose*.yml               # Docker Compose 编排（默认沙盒 / SnowLuma / NapCat / Runtime）
```

## 本机运行与开发验证

也可以直接运行 `python run_web.py --sandbox` 启动本机沙盒，或用 `python run_web.py` 启动本机控制台。Antigravity 用户可从仓库工作区使用[内置插件](.agents/plugins/agy-qq-bot)，或运行 `python install_plugin.py` 安装到用户配置目录。

实机验证覆盖 Windows Docker Desktop 上的 SnowLuma 文本私聊：白名单账号发来的 QQ 消息触发 Google AI Studio 模型，机器人发出回复并取得 OneBot 消息 ID。NapCat 登录、真实图片及语音收发仍待单独验证。

CI 使用 Python 3.12 和 Node.js 22。安装 Node.js 后，端到端测试还会用 `node --check` 校验独立前端 [web/app.js](web/app.js) 的语法。在仓库根目录执行：

```sh
python -m unittest discover -s tests -p "test_*.py" -v
python tests/test_e2e.py
```

[CI 工作流](.github/workflows/ci.yml) 在 Windows 和 Linux 上运行 Python 测试，并在 Linux 上构建镜像、启动沙盒、检查健康状态与管理接口认证。

## 版本说明

### 2026-12-11 代码精简、UI 重构与部署优化

- **移除非 Web 桌面遗留与重复代码**：清理 `qq_app.py`、`qq_napcat_dl.py`、`qq_napcat_runtime.py`、`qq_update.py`（安全解压 `safe_extract_zip` 迁入 `qq_common.py`），并将 `market/` 中重复复制的 `lark_bridge` / `wx_chat_import` / `qq_chat_import` 引擎改为统一重导出。
- **核心模块瘦身**：大幅精简 `qq_services.py`（移除 LLOneBot / 桌面 QQNT 注入 / Windows `hosts` 锁版本，统一令牌管理）；移除 `qq_bot_agent.py` 已废弃的 Prompt/Reply v1 双轨分支并路由表化 `AdminHandler`；路由表化 `qq_daemon.py` 的 `CtlHandler`。仓库总代码净减 8,500+ 行，全量 26 项单测与端到端测试均通过。
- **抽离并现代化 Web UI**：将原本内嵌在 `qq_admin_ui.py` 中的 5,200+ 行前端抽离为独立零构建静态目录 `web/`，重构 4 组分类侧栏、3 步新手引导、聊天气泡沙盒与登录页；「模型管理」补齐全部 13 类供应商、主 Key 切换、反代 URL 回显、Thinking 默认推理配置，并支持删除最后一条模型；完整保留全部插件 iframe 沙箱兼容。
- **简化部署与启动体验**：打通 `QQBOT_UI_TOKEN` 预设管理员令牌，`start_web.sh` / `start_web.bat` 新增 `docker` 一键子命令封装，容器就绪后自动输出访问与令牌提示。

### 2026-12-11 Windows 路径修复

- 启动器以当前工作目录为基准解析相对的 `QQBOT_DATA_DIR`，并把绝对路径传给各服务。子进程切换到脚本目录后仍会使用同一份配置和令牌，避免控制台返回 HTTP 401。
- SnowLuma 的端到端测试按文件身份验证媒体路径映射，避免 Windows 上同一文件的路径大小写不同而误报失败。

## 致谢与许可证

本项目基于从不咕咕的鸽纸的 [Pigeon2333/zcode-qq-bot](https://github.com/Pigeon2333/zcode-qq-bot) 改造，遵循 [PolyForm Noncommercial 1.0.0](LICENSE)。
