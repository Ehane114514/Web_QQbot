# 接入 Linux QQ

默认 Compose 使用 MockOneBot，可以不登录 QQ 检查平台。要接入真实 QQ，可使用 NapCat、SnowLuma 或已有的正向 OneBot v11 WebSocket 服务。Windows 请选择 Docker Desktop 的 Linux 容器模式。

## 用 Compose 启停协议端

将 `.env.example` 复制为 `.env`。设置随机的 `QQBOT_ONEBOT_TOKEN`，稍后在协议端的 OneBot 正向 WebSocket 配置中使用相同令牌。NapCat 还需要单独设置 `QQBOT_NAPCAT_WEBUI_TOKEN`，它用于登录 NapCat 管理页面。

在仓库目录选择以下一条命令。后续 `logs`、`stop` 和 `down` 使用相同的 Compose 文件。

```sh
docker compose -f compose.yml -f compose.napcat.yml up -d --build --wait
docker compose -f compose.yml -f compose.snowluma.yml up -d --build --wait
```

| 协议端 | 浏览器入口 | 平台使用的内部 WebSocket |
| --- | --- | --- |
| NapCat | `http://127.0.0.1:6099/webui` | `ws://napcat:3001` |
| SnowLuma | `http://127.0.0.1:5099/` 管理页，`http://127.0.0.1:6081/` noVNC | `ws://snowluma:3001` |

1. NapCat 使用 WebUI 令牌进入管理页，扫码登录 QQ。
2. SnowLuma 在 noVNC 中扫码登录 Linux QQ。可在 `.env` 设置 `QQBOT_SNOWLUMA_VNC_PASSWORD`，也可让镜像生成首次密码并在宿主查看 `docker compose -f compose.yml -f compose.snowluma.yml logs snowluma`。SnowLuma 管理页初始凭据也由镜像提供。应用中的协议端事件摘要省略凭据。
3. 在协议管理页添加或编辑 OneBot v11 **正向 WebSocket 服务端**。让它监听 `0.0.0.0:3001`，路径设为 `/`，Access Token 填写 `QQBOT_ONEBOT_TOKEN` 的值。保存后按协议端提示重启接口。
4. 回到平台检查协议连接和登录账号。Compose 的健康检查确认平台进程就绪，QQ 在线状态另由 OneBot 连接与登录信息决定。

浏览器入口默认绑定 Docker 宿主的回环地址。需要从另一台机器操作时，请使用受控的本地转发。平台通过 Compose 网络访问 3001，无需发布该端口。两种协议端分别使用命名卷保存登录和配置。保留这些卷可在重建容器后继续使用原数据。镜像默认使用上游的 `latest`，部署时可以通过 `QQBOT_NAPCAT_IMAGE`、`QQBOT_SNOWLUMA_IMAGE` 固定已验收的标签或摘要。 [NapCat Compose](https://github.com/NapNeko/NapCat-Docker/blob/main/compose/ws.yml) · [SnowLuma 容器说明](https://github.com/SnowLuma/SnowLuma.Docker.Framework/blob/main/README.md)

## 从平台网页管理协议容器

使用 `compose.runtime.yml` 时，额外设置一个独立的随机 `QQBOT_RUNTIME_TOKEN`。控制器需要访问 Docker socket。它和平台通过独立内部网络通讯，协议容器加入项目的默认网络。控制器仅接受固定镜像模板，按项目及实例标签校验资源。

```sh
docker pull mlikiowa/napcat-docker:latest
docker compose -f compose.yml -f compose.runtime.yml up -d --build --wait
```

上例预拉取 NapCat。如要使用 SnowLuma，先拉取 `motricseven7/snowluma:latest` 或实际配置的镜像版本。进入平台的实例管理，选择协议端并启动。页面提供 Docker 分配的本地登录和管理端口。仍需完成与 Compose 模式相同的扫码及 OneBot 令牌配置，平台固定连接 `ws://qqbot-<instance_id>-onebot:3001`。

切换协议端时，先停止并移除旧协议容器，再启动新的协议端。移除操作保留命名卷。停用整个项目之前，请先在页面停止并移除控制器创建的协议容器。它由控制器管理，Compose 不会自动移除，残留容器可能继续占用项目网络。

每个 Compose 项目部署一套平台和一个控制器。运行多套机器人时，为每套指定独立 Compose 项目名、平台端口、实例 ID 和令牌。固定协议端的部署方式还需要为其指定不同的浏览器端口。

## 接入外部 OneBot 和处理媒体

已经运行 OneBot 时，设置 `QQBOT_PROTOCOL_BACKEND=external_ws`、`QQBOT_ONEBOT_WS_URL` 和同一正向 WebSocket 服务的 `QQBOT_ONEBOT_TOKEN`，使用基础 Compose 启动。容器中的 `127.0.0.1` 是平台自身。远程 OneBot 可使用 `wss://`，校验使用容器中的系统信任证书。

平台默认将图片和语音作为 Base64 发送给外部协议端，单个文件上限 11 MiB。接收图片时，协议端可返回 Base64，或由应用尝试读取可访问的图片 URL。只返回对端容器内路径的结果需要另外配置共享媒体目录。群文件、表情回应和语音等动作是否可用，取决于协议端实现。

交付验收需在测试 QQ 上分别检查扫码、连接、私聊、群聊、图片收发和容器重建后的登录状态。模拟测试可验证 WebSocket 握手、媒体编码、权限和容器生命周期，也应保留实际 QQ 测试结果。
