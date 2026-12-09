# Web QQBot 容器部署

适用于 Linux Docker Engine 和运行 Linux 容器的 Windows Docker Desktop。以下命令从仓库根目录执行。

## 初始化和管理实例

1. 运行 `docker compose up -d --build --wait`。默认使用 MockOneBot，不需要 QQ 账号。
2. 用 `docker compose exec -T app cat /data/ui_token` 在本机读取管理员口令，打开 [管理台](http://127.0.0.1:39765) 并登录。请妥善保管口令。浏览器登录会话在八小时后过期。
3. 在「沙盒试聊」发送测试消息。测试模型回复需要配置自己的模型凭据；现有内置命令可以在无凭据时运行。
4. 在「实例与容器」查看组件状态，启动、停止或重启机器人，在任务区域查看目标工作区、审批任务、取消执行和查看结果。只有实际运行了宿主 Connector，已批准的任务才会被领取。

容器通过一个前台监督进程运行原有 Web、消息守护和机器人进程。Web 端口默认仅映射到 `127.0.0.1`。若需从另一台机器访问，可使用 HTTPS 反向代理并设置 `QQBOT_SECURE_COOKIE=1`；代理应保留浏览器请求的 Host，并把 `/v1/messages` 的 SSE 作为流转发。

`/health/live` 表示 Web 服务在线，`/health/ready` 表示当前启用的本地组件已监听。QQ 扫码或外部 OneBot 连线情况应查看框架状态。机器人停止时，管理页面仍可用。

每个 Compose 项目对应一套完整机器人。部署第二套时，分别设置项目名、实例 ID、端口与协议凭据。例如创建 `second.env`：

```dotenv
COMPOSE_PROJECT_NAME=qqbot-second
QQBOT_INSTANCE_ID=second
QQBOT_WEB_PORT=39766
```

运行 `docker compose --env-file second.env up -d --build --wait`，再把 `--env-file second.env` 应用到该实例的后续 Compose 命令。项目独立创建网络和数据卷。浏览器会话名包含实例 ID，同一地址不同端口应使用不同 ID。Web 页面只管理当前项目。

## 接入实际 QQ

选择一种方式，并在启动前把相应凭据写入部署采用的 env 文件。项目根目录的 `.env.example` 列出了配置字段。

| 方式 | 启动命令 | 首次配置 |
| --- | --- | --- |
| NapCat | `docker compose -f compose.yml -f compose.napcat.yml up -d --build --wait` | 打开宿主机 `127.0.0.1:6099/webui`，扫码后配置 OneBot v11 正向 WebSocket，确认监听 `0.0.0.0:3001`，令牌与 `QQBOT_ONEBOT_TOKEN` 一致。 |
| SnowLuma | `docker compose -f compose.yml -f compose.snowluma.yml up -d --build --wait` | 打开宿主机 `127.0.0.1:6081` 完成 Linux QQ 登录，再到 `127.0.0.1:5099` 配置相同的 WebSocket 监听地址和令牌。 |
| 已有 OneBot | `docker compose up -d --build --wait` | 设置 `QQBOT_PROTOCOL_BACKEND=external_ws`、容器可访问的 `QQBOT_ONEBOT_WS_URL` 和 `QQBOT_ONEBOT_TOKEN`。容器自身的 `127.0.0.1` 不指向宿主机。 |
| Web 托管 | `docker compose -f compose.yml -f compose.runtime.yml up -d --build --wait` | 设置运行时令牌、OneBot 令牌和所选镜像的登录凭据，先在宿主拉取所选协议镜像，再在「实例与容器」启动协议容器并完成网页登录。 |

各方式的 Compose 参数应用于后续维护命令。Web 托管模式通过独立控制器使用 Docker socket，控制器是拥有 Docker 访问权限的组件。管理台本身不挂载 socket。此模式每个项目托管一个协议容器，支持查看、启动、停止、重启、读日志与移除。移除保留协议卷。若要切换实现，先从页面移除旧协议容器，再选择另一实现启动。运行时控制器使用的 WebUI 地址绑定在 Docker 宿主机本地，远程访问可在本机建立端口转发。

## 备份、迁移和恢复

逻辑快照包含受支持的配置、人设、记忆、插件数据和媒体路径。快照排除已知凭据文件与敏感配置字段，但其中仍可能有私人聊天内容、人物信息和插件数据。请按原数据的访问范围保管。

从旧安装迁移时，先停止旧机器人，保留旧目录，再导出一份新目录。路径参数可替换为你实际使用的数据目录：

```text
python platform_migrate.py export "/path/to/old-data" "./qqbot-snapshot"
```

目标项目没有旧数据时，在启动服务前导入逻辑快照。已有平台数据时，先另行备份、停止服务，然后在恢复命令末尾追加 `--replace`，以替换快照列出的路径。

在 Linux 或已接入 Docker Desktop 的 WSL 中，通过标准输入传入导出的快照。容器以平台用户身份在私有临时目录中解包，宿主文件仍保持原有权限。请使用自己刚导出的快照目录。

```sh
docker compose build app
docker compose stop app
tar -C ./qqbot-snapshot -cf - . | docker compose run --rm --no-deps -T app sh -c '
  set -eu
  umask 077
  snapshot_dir=$(mktemp -d)
  tar -xf - -C "$snapshot_dir"
  python platform_migrate.py restore "$snapshot_dir" /data "$@"
' sh
docker compose up -d --wait
```

覆盖已有数据时，将管道命令末尾的 `' sh` 改为 `' sh --replace`。

从 Windows PowerShell 恢复时，可将 Docker Desktop 已共享的 Windows 快照目录只读挂载。若快照存放在 WSL 的 Linux 文件系统中，请从 WSL 执行上面的管道命令。

```powershell
docker compose build app
docker compose stop app
docker compose run --rm --no-deps -v "${PWD}/qqbot-snapshot:/snapshot:ro" app python platform_migrate.py restore /snapshot /data
docker compose up -d --wait
```

管理员会话和 Agent 任务 SQLite 库、QQ 登录卷、存放在名单之外的数据及大模型文件由对应实例单独维护。逻辑恢复完成后，在管理台或部署环境中重新配置模型密钥与协议令牌。逻辑快照恢复只覆盖清单中指定的路径，当前目标配置中的凭据继续保留。音色索引指向备份中已有的音频，缺失的音色需重新导入。

页面「设置」提供手动备份及快照列表。要从该列表恢复，先在「实例与容器」停止机器人并等待状态更新；恢复完成后再启动。升级前可停机导出一份离线快照：

```text
docker compose stop app
docker compose run --rm --no-deps app python platform_migrate.py export /data /data/pre-upgrade
docker compose cp app:/data/pre-upgrade ./pre-upgrade
```

导出要求目标目录尚不存在。将日期附到目录名可保留多个独立快照。需要保存 QQ 登录及任务数据库时，停机后另行复制相应卷，并限制其访问权限。

## 升级与回滚

先停机备份，记录旧镜像标签和所用 Compose 文件，再构建新镜像。若当前使用默认镜像名，构建前可把现有镜像另存为本机标签：

```text
docker image tag web-qqbot:local web-qqbot:before-upgrade
docker compose up -d --build --wait
```

若升级失败，停止服务，按需在停机状态恢复升级前快照。在部署环境文件中把 `QQBOT_IMAGE` 改为所保留的镜像标签，并运行 `docker compose up -d --no-build --wait`。正常停止或重建时保留命名卷。

基线测试覆盖 Docker 上的 MockOneBot 启动和本地 HTTP 会话，以及离线迁移与工作区任务审批。真实 QQ 扫码、图片及语音收发依赖选用镜像及测试账号，需要在部署环境逐项验证。
