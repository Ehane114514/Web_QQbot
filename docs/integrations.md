# 宿主 Agent 与 Anthropic 接入

## QQ 转交任务

1. 在平台的 `.env` 设置三个不同的随机值：`QQBOT_TASK_ADMIN_TOKEN`、`QQBOT_CONNECTOR_TOKEN` 和 `QQBOT_TASK_READ_TOKEN`。应用 Compose 配置。只有使用只读 MCP 时才需要配置读令牌。Web 管理登录使用独立令牌。
2. 在平台配置主人 QQ。通过主人私聊发送 `转交 Codex project-a：概括该项目的启动步骤` 或 `转交 Claude project-a：列出 README 未说明的配置`。工作区 ID 由宿主 Connector 配置，任务中的名字必须匹配。
3. 在平台实例管理页面查看任务并审批。审批后，等待匹配的 Connector 领取。`Agent任务 <任务ID>` 可以在主人私聊查询进度和结果。
4. Connector 回传终态后，平台会尝试向仍为当前主人的发起人发送一条私聊回执。发送未获确认时保留任务结果和审计记录，可使用查询命令查看。

## 启动 Codex 或 Claude Code Connector

在装好 Python 3.12 和目标 Agent CLI、已经完成 CLI 登录的宿主机上，从本仓库的 `scripts` 目录执行。先在运行 Connector 的环境中设置 `QQBOT_CONNECTOR_TOKEN`。同机可使用默认平台地址 `http://127.0.0.1:39765`，远程连接通过 `--url https://...` 指定。

```sh
python -m qq_integrations.connector --worker codex-host --agent codex --workspace-id project-a --directory /absolute/project-a
python -m qq_integrations.connector --worker claude-host --agent claude --workspace-id project-a --directory /absolute/project-a
```

Windows PowerShell 使用同样的命令，将目录换成例如 `'D:/work/project-a'`。如果 PATH 上的 Agent 由 npm 批处理脚本提供，使用原生客户端可执行文件，或指定 `--executable node.exe --launcher-arg 'C:/absolute/path/to/cli.js'`。每个 Connector 绑定一个 Agent、实例和工作区。不同平台实例可通过 `--instance` 选择。加 `--once` 只尝试领取一次。

Connector 将任务文本作为标准输入交给 `codex exec` 或 `claude --print`。Codex 默认使用只读沙盒，Claude Code 默认限制为 Read、Grep、Glob 工具。仅为允许修改的工作区添加 `--workspace-write`，并保留各客户端自身的权限设置。通过 CLI 起的新会话单独运行，现有交互会话可继续使用。 [Codex CLI](https://developers.openai.com/codex/cli/reference/) · [Claude Code CLI](https://code.claude.com/docs/en/cli-reference)

启动前的租约丢失允许重新领取。已经启动的任务在租约到期后会标记 `uncertain`，保留运行标识，等待核对。平台取消运行中的任务后，Connector 会在下次续租检测取消并尝试终止进程树。Linux 使用新进程组，Windows 在主进程尚在运行时使用系统进程树终止命令。已经脱离进程组或进程树的工作需要宿主侧处理。

### 可选的生命周期 Hook

将下面片段合并到受信项目的 Codex `.codex/hooks.json` 或 Claude Code `.claude/settings.json`，替换两个示例绝对路径。Codex 首次加载时按客户端提示审核 Hook，Claude Code 的项目设置需要当前项目获得信任。保留项目已有条目。若 Windows 路径包含空格，保留双引号并在 JSON 中转义。

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "\"/absolute/python\" \"/absolute/Web_QQbot/scripts/qq_integrations/hook.py\""
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "\"/absolute/python\" \"/absolute/Web_QQbot/scripts/qq_integrations/hook.py\""
          }
        ]
      }
    ]
  }
}
```

Hook 只把事件名和会话 ID 写入 Connector 为当前运行提供的临时文件。Connector 收集并使用当前运行租约上传事件，最终状态以客户端退出和成功读取结果为准。 [Codex Hooks](https://developers.openai.com/codex/hooks/) · [Claude Code Hooks](https://code.claude.com/docs/en/hooks)

### 交互式只读 MCP 和 Skill

在启动交互式客户端的环境中设置 `QQBOT_TASK_READ_TOKEN`。同机省略 `QQBOT_PLATFORM_URL` 即访问默认地址。在 Codex 配置中合并：

```toml
[mcp_servers.web_qqbot_tasks]
command = "/absolute/python"
args = ["-m", "qq_integrations.mcp"]
env_vars = ["QQBOT_TASK_READ_TOKEN", "QQBOT_PLATFORM_URL"]

[mcp_servers.web_qqbot_tasks.env]
PYTHONPATH = "/absolute/Web_QQbot/scripts"
```

Claude Code 项目的 `.mcp.json` 将同一路径写入 `env.PYTHONPATH`，并让 CLI 从父进程继承凭据。避免把令牌写入项目文件。

```json
{
  "mcpServers": {
    "web-qqbot-tasks": {
      "type": "stdio",
      "command": "/absolute/python",
      "args": ["-m", "qq_integrations.mcp"],
      "env": {
        "PYTHONPATH": "/absolute/Web_QQbot/scripts"
      }
    }
  }
}
```

将 [web-qqbot-tasks Skill](../skills/web-qqbot-tasks/SKILL.md) 所在目录复制到目标项目的 `.agents/skills/`（Codex）或 `.claude/skills/`（Claude Code）。MCP 提供 `task_list` 和 `task_status`。审批与取消由 Web 页面或管理员 API 执行。

## API 权限

| 凭据 | 用途 |
|---|---|
| `QQBOT_TASK_ADMIN_TOKEN` | 创建、读取、批准、取消任务 |
| `QQBOT_CONNECTOR_TOKEN` | 领取任务，并用 worker ID 与随机运行标识回传本次执行 |
| `QQBOT_TASK_READ_TOKEN` | 读取任务列表、任务内容和事件 |
| `QQBOT_MESSAGES_API_KEY` | 单独访问 Messages 网关 |

任务路由位于 `/api/v1/tasks`。可对其 POST `agent`、`workspace_id`、`payload`、`idempotency_key` 创建待审批任务。对 `/{id}/approve` 或 `/{id}/cancel` POST 空 JSON 对象执行审批或取消。使用 `Authorization: Bearer <token>`。负责人通过 `GET /api/v1/tasks/{id}` 查阅事件。

## Anthropic Messages

| 用法 | 设置 | 兼容范围 |
|---|---|---|
| 机器人调用 Anthropic | 供应商选 Anthropic 并填写 Key，可设置 `ANTHROPIC_API_KEY`、`ANTHROPIC_BASE_URL` 与 `ANTHROPIC_VERSION` | 文本、图片、工具调用及工具结果、结束原因、用量。内部回复接口在请求 stream 时收集上游增量，再返回既有的完整对话响应对象 |
| 外部应用访问平台 | 设置 `QQBOT_MESSAGES_API_KEY` 与逗号分隔的 `QQBOT_MESSAGES_MODELS`，并配置 Anthropic 上游 | `POST /v1/messages` 转发原生 Messages JSON，支持模型白名单、API 错误、工具内容块、原生 SSE 增量转发 |

外部客户端的 Base URL 指向平台地址，`x-api-key` 使用网关密钥。`anthropic-version` 支持日期格式并转发给上游。在 SSE 模式中，平台收到上游的事件行后立即转发并刷新；反向代理也需要关闭该路径的响应缓冲。HTTP 连接关闭后会释放上游连接。Beta 头和未知顶层字段返回 400。此网关只开放 `POST /v1/messages`，令牌计数、模型目录、批处理与文件接口尚未实现。思考、缓存和结构化输出由所选上游模型决定。 [Messages API](https://platform.claude.com/docs/en/api/http/messages/create) · [消息流](https://platform.claude.com/docs/en/build-with-claude/streaming)
