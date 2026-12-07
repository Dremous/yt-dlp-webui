# 快速开始与使用

[返回 README](../README.md)

## 特性

### 下载

- **多档输出格式**：默认「最佳格式」（不转码，直接拿站点最高画质）；MP4 另有 4K 到 480p 逐档可选
  与 H.264 兼容版；音频支持 MP3 三档码率，以及 M4A 音频（AAC 直封，Opus 等转码）
- **实时进度**：百分比、速度、剩余时间，每 1.5 秒刷新；音视频分离的站点按两条流的合计进度推进，
  不会在下完视频轨后掉回 0 再走一遍；合并 / 转码阶段单独标出，不再显示成「下载中」
- **并发任务**：默认 3 个同时下载（`MAX_CONCURRENT_DOWNLOADS` 可调，1–10），互不阻塞；超出时排队并显示前方数量
- **输出可控**：`OUTPUT_TEMPLATE` 可改任务目录内的命名与子目录布局，展开后的最终路径强制限制在任务目录内
- **附加选项**：运维者用 `YTDL_OPTIONS` / `YTDL_OPTIONS_PRESETS` 配置全局参数和命名预设，前端只选预设，不能注入任意选项
- **断点续传**：网络中断自动重试并续传（默认 20 次，指数退避）；大文件按块下载，单次断流最多回退到本块起点
  （块内断流还能靠 `.part` 从偏移继续，通常不必重下整块）；失败后重新提交同一链接，
  会把上次没下完的 `.part` 接管过来接着下，不必从 0 再来一遍
- **任务持久化**：任务记录写入 SQLite，容器重启后仍在；重启时没跑完的任务标为失败、进度清零并写明原因，
  点「重试」即可把 `.part` 接管过来继续下；任务库损坏会自动备份重建，路径不可写时降级为本次运行不持久化，
  不会阻塞启动
- **登录 Cookie**：上传 `cookies.txt`，用于私享 / 会员 / 年龄受限内容
- **文件与任务管理**：网页内下载、删除文件；已结束任务可单独删除或一键清理，任务记录最多保留 50 条，
  已结束记录会自动回收；50 条全在排队/下载时新任务返回 429，不会悄悄丢任务；
  `CLEAR_COMPLETED_AFTER` 可定期回收结束记录（只删记录不删文件），`DELETE_FILE_ON_TRASHCAN` 控制手动删除时是否连带删任务目录

| 输出格式 | 产物 |
|---|---|
| 最佳格式（默认） | 不改编码与容器，直接取站点最高画质，可能是 webm / AV1 |
| MP4 视频（最高 mp4 画质） | 不限分辨率，mp4 视频 + m4a 音频合并 |
| MP4 4K / 2K / 1080p / 720p / 480p | 按分辨率上限选流；源更高时降档；源没有 height 元数据时退回站点最佳流，可能高于所选档 |
| MP4 H.264 | 优先 `avc1`，老设备与剪辑软件只认它 |
| MP3 320 / 192 / 128 kbps | 只下音轨后转码 |
| M4A 音频 | 装进 m4a 容器；源是 AAC 时直接复制，Opus 等转码 |

### 国内网络

- **代理配置**：界面里填 HTTP / SOCKS5 地址，一键测试能否连通 YouTube；`socks5://` 自动按 `socks5h://` 处理（域名交给代理端解析）
- **JS 挑战可解**：镜像内置 `deno` 与 `yt-dlp-ejs`，YouTube 的 `n` 参数签名能正常解开
- **失败可诊断**：失败时保留完整 yt-dlp 日志（代理密码自动脱敏），界面直接显示关键错误行，可查看日志末尾并复制复现命令

### 自托管

- **单容器**：多阶段构建（node → deno → python），内置 ffmpeg
- **多架构**：同时构建 `linux/amd64` 与 `linux/arm64`，服务器和 ARM NAS 通用
- **安全设计**：URL 全部走 yt-dlp Python API（无 shell 拼接），文件名做了路径穿越防护与 HTML 转义
- **自动更新**：每次构建拉取 yt-dlp nightly，配合定时重建始终跟随最新开发版
- **日志可落盘**：运行日志默认写到 `/config/webui.log` 并按 10MB × 5 份轮转，`LOG_FILE` / `LOG_LEVEL` / `LOG_CONSOLE` 可调

## 快速开始

不用克隆仓库，一条命令拉起容器（镜像由 GitHub Actions 每周构建）：

```bash
docker run -d --name yt-dlp-webui \
  -p 8080:8080 \
  -v "$PWD/downloads:/downloads" \
  -v "$PWD/config:/config" \
  --add-host=host.docker.internal:host-gateway \
  --restart unless-stopped \
  ghcr.io/dremous/yt-dlp-webui:latest
```

打开 [http://localhost:8080](http://localhost:8080)，粘贴链接即可下载。

> 这条单容器命令不带 PO Token sidecar。YouTube 高画质遇到 `403` 或 bot 校验时，
> 请改用下面的 Docker Compose；compose 会自动启动 `bgutil-provider` 并把地址传给 WebUI。
> 详见 [代理与 Cookie](network.md)。

容器默认时区为 `Asia/Shanghai`；需要其他时区时加 `-e TZ=Asia/Tokyo`（使用 IANA 时区名）。

### 镜像标签

现在只有一个发布变体：`latest`。它内置 BtbN 的 GPL 静态 ffmpeg，CI 每次构建会解析其
最新稳定的 nX.Y 分支，MP4 合并、MP3 转码、PUID/PGID、TZ 与 YouTube EJS 都保留。

需要固定某次构建时，把 `latest` 换成日期标签。日期标签形如
`YYYYMMDD-<短 SHA>`（`DATE-SHORT_SHA`），例如历史构建 `20261116-6b315b5`
（以 GHCR 实际标签为准）：

```text
ghcr.io/dremous/yt-dlp-webui:20261116-6b315b5
```

日期标签用于定位某次构建，但不是永久不可变：同一日期/同一提交重跑仍可能覆盖
对应 tag。需要严格固定镜像时，请使用 digest 引用（`ghcr.io/dremous/yt-dlp-webui@sha256:<digest>`）；
浮动的 `latest` 会随 CI 更新。

原先的 `slim` 标签已停止更新；原 slim 用户请改用 `latest` 或对应日期标签。

| 需要持久化的东西 | 挂载到 | 说明 |
|---|---|---|
| 视频、音频、失败日志 | `./downloads` | 丢掉容器不会丢成品 |
| Cookie 与代理地址 | `./config` | 含登录凭证，注意保密 |

> `--add-host=host.docker.internal:host-gateway` 让容器能访问宿主机上的代理。
> Linux / NAS 原生 Docker 必须加，Docker Desktop 自带可省略。

### 用 Docker Compose

```bash
git clone https://github.com/dremous/yt-dlp-webui.git
cd yt-dlp-webui
docker compose up -d
```

`docker-compose.yml` 已经写好卷映射、环境变量和 `extra_hosts`，适合长期部署。

下载文件默认归属容器内 UID/GID `10001`。要让文件直接归宿主机用户，在项目根目录的
`.env` 里写 `PUID=1000`、`PGID=1000`（改成 `id -u` / `id -g` 的实际值），再
`docker compose up -d`；入口脚本会修正 `./downloads` 和 `./config` 的归属后降权运行。
同一个 `.env` 里还可以用 `TZ=Asia/Shanghai`（默认）或 `TZ=UTC` 等 IANA 时区名调整容器时间。
同时下载数默认 3，可在 `.env` 写 `MAX_CONCURRENT_DOWNLOADS=5`（范围 1–10）。

### 从源码构建镜像

```bash
git clone https://github.com/dremous/yt-dlp-webui.git
cd yt-dlp-webui
docker build -t yt-dlp-webui .
# 再执行上面的 docker run，把最后的镜像名换成 yt-dlp-webui
```

构建会现场编译前端、拉取最新 yt-dlp nightly 与 deno 二进制，耗时几分钟。
默认目标 `latest` 会从 BtbN 的 `latest` release 下载当前 fallback 版本（9.0）的 GPL
静态 ffmpeg/ffprobe；CI 构建则会解析最新的 nX.Y 稳定分支并强制刷新下载。

## 工作原理

<p align="center">
  <img src="../assets/readme/architecture.svg" width="100%"
       alt="下载链路：浏览器 → 容器内 FastAPI 任务队列 → yt-dlp（内置 deno）→ YouTube；产物写入 /downloads 卷，配置写入 /config 卷">
</p>

浏览器只跟 FastAPI 打交道，真正的抓取发生在容器内的 yt-dlp，所以**代理只需要让 yt-dlp 能出网**，
浏览器访问 WebUI 本身不受代理影响。

| 层 | 选型 |
|---|---|
| 前端 | React 18 + HeroUI + Tailwind CSS + Vite |
| 后端 | Python 3.13 + FastAPI + Uvicorn |
| 下载引擎 | yt-dlp（nightly，Python API）+ deno（EJS 挑战求解） |
| 容器 | 多阶段镜像（node 构建前端 → deno 运行时 → python 运行）；latest 内置 BtbN GPL 静态 ffmpeg |
| CI | GitHub Actions 定时构建，推送 GHCR（amd64 + arm64） |
