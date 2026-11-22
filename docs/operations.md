# 部署与运维

[返回 README](../README.md)

## 自动构建（GitHub Actions）

工作流位于 `.github/workflows/build-image.yml`，三种触发方式：

| 触发 | 时机 |
|---|---|
| `schedule` | 每周日 00:00 UTC（北京时间周日 08:00） |
| `workflow_dispatch` | 在 Actions 页面手动点击 "Run workflow" |
| `push` | 推送 `main` 分支或打 `v*` 标签 |

构建时从 GitHub `yt-dlp-nightly-builds` 源码安装 `yt-dlp`（模块名仍为 `yt_dlp`，代码零改动），
因此每次构建的镜像都内置最新 nightly。产物推送到 **GHCR**，标签为：

| 变体 | 标签 |
|---|---|
| latest（BtbN GPL 静态 ffmpeg） | `latest`、`DATE`、`DATE-SHORT_SHA` |

当前只构建一个发布变体，CI 使用单一 registry cache tag；缓存 tag 按 ref 区分，
不包含 `DATE` 或 commit SHA。原先的 `slim` 标签已停止更新，原 slim 用户请改用
`latest` 或对应日期标签。`APP_VERSION` 只写在最终元数据阶段
（复制静态 ffmpeg 的 `latest-base` 阶段不含版本号），避免版本号变化额外污染重活。
BtbN 下载阶段会带 `FFMPEG_BUILDS_REFRESH`（run id），这是为了每次构建都重新拉取
最新资产而故意打破缓存；`ffmpeg-static` 因此每次变化，依赖它的 `latest-base` 会随
二进制变化重建，最终层也随之变化。可复用的是 `runtime`、pip、deno、前端等公共层。

### 镜像内的 ffmpeg

- 唯一发布变体 `latest` 使用 BtbN/FFmpeg-Builds 的 GPL 构建
  （`ffmpeg-nX.Y-latest-linux64/arm64-gpl-X.Y.tar.xz`）。
- CI 每次构建会从 BtbN 的 `latest` release 中解析最高版本的 `nX.Y` 稳定分支，
  并通过 `FFMPEG_BUILDS_VERSION` build-arg 传入；Dockerfile 里的 `9.0` 只是本地
  直接构建时的 fallback。
- 构建阶段按 `TARGETARCH` 选择 amd64/arm64 资产，并带 run id 强制刷新，保证真正
  “每次构建重新下载”。
- 同时复制 `ffmpeg`、`ffprobe` 与随包的 `LICENSE.txt`，避免 yt-dlp 的音频探测/
  元数据能力退化；PUID/PGID、TZ、非 root 运行、YouTube EJS 全部保留。

不再使用 Debian apt 的 ffmpeg 变体。BtbN 的 nX.Y 稳定分支有新构建时，下一次 CI 会
重新下载；具体 FFmpeg build 版本以本次构建的 `version.txt` 或 CI 日志为准。代价是
构建结果会随上游资产变化，不再由仓库里的 SHA256 锁定；`LICENSE`、`SOURCE.txt`
和 `version.txt` 会复制到 `/usr/share/doc/ffmpeg/` 便于审计。BtbN GPL 构建的编解码器集合与 Debian 版不完全
相同，且二进制明显更大。CI 对 Release asset 的 digest 校验属于完整性校验，不能替代
对上游发布账户的信任。

### GPL 合规

镜像内 `/usr/share/doc/ffmpeg/` 同时保留：

- `LICENSE`：BtbN 随包提供的 GPL 许可证文本。
- `SOURCE.txt`：从镜像内 `version.txt` 的 git commit 生成的 FFmpeg 源码树地址，
  以及 BtbN 构建脚本地址。
- `version.txt`：实际打包进镜像的 ffmpeg/ffprobe 版本，也是源码 commit 的来源。

对外分发镜像时请保留这些文件；如果采用书面提供源码的方式，需要确保
`SOURCE.txt` 中的地址长期有效。

> 前置设置：GitHub 仓库 `Settings → Packages` 中启用 GHCR；首次使用时需为镜像设置可见性。
> 无需额外密钥——workflow 使用内置的 `GITHUB_TOKEN` 自动完成 GHCR 登录。
> 可选配置 `secrets.WEBHOOK_URL`（飞书 / 企业微信 / 钉钉机器人），构建失败时推送告警。

## 运行日志落盘

`docker logs` 只保留 stdout，容器一删就没了。镜像默认把同一份日志写到
`/config/webui.log`（随 `./config` 卷持久化），并按 10MB × 5 份自动轮转：

```bash
tail -f config/webui.log                                  # 宿主机上直接看
docker exec yt-dlp-webui tail -n 100 /config/webui.log    # 或进容器看
```

```
2026-11-15 19:58:01 INFO     uvicorn.error: Application startup complete.
2026-11-15 19:58:03 INFO     uvicorn.access: 192.168.0.2:1 - "POST /api/download HTTP/1.1" 200
```

- 想留久一点：`LOG_MAX_MB=50 LOG_BACKUPS=10`
- 完全不想落盘：`LOG_FILE=none`
- 只写文件、不要 `docker logs`：`LOG_CONSOLE=0`
- 想看更细：`LOG_LEVEL=DEBUG`
- 日志里每 30 秒一条 `GET /api/formats` 是 Docker 的 HEALTHCHECK 探活，已默认静音（失败时仍会打印）
- 容器入口与本地 `uvicorn app.main:app` 都读同一组 `LOG_*` 变量（文件在本地同样生效）

> 也可以交给 Docker 自己轮转：`--log-opt max-size=10m --log-opt max-file=5`。
> 两者不冲突——文件那份方便拷走，`docker logs` 那份方便 `docker logs -f`。

## SSE 与反向代理

任务页通过 `GET /api/events` 的 SSE 长连接接收变化，连接失败时前端自动退回轮询。
反向代理如果开启了响应缓冲，事件会被攒住，表现为界面进度长时间不动：

- Nginx：对 `/api/events` 关闭 `proxy_buffering`，或透传 `X-Accel-Buffering: no`（服务端已发送该头）；
- Caddy / Traefik：默认不缓冲 SSE，通常无需额外配置；
- 只能配置缓冲大小时，把该路径的超时调大，避免长连接被提前断开。

## 本地开发

```bash
# 1) 后端（Windows 下 /downloads、/config 等默认路径不可用，需显式覆盖）
pip install -r requirements.txt          # 需系统装有 ffmpeg
pip install -U yt-dlp                     # yt-dlp 不在 requirements.txt（镜像内由 Dockerfile 装 nightly）
DOWNLOAD_DIR=/tmp/ytdl-downloads \
COOKIE_FILE=/tmp/ytdl-config/cookies.txt \
PROXY_FILE=/tmp/ytdl-config/proxy.txt \
uvicorn app.main:app --reload --port 8080

# 2) 前端（另开终端，构建产物输出到 app/static）
cd web && npm install && npm run dev      # 开发服务器 http://localhost:5173，代理到 8080

# 3) 单元测试（只用标准库，不需要安装 yt-dlp）
python -m unittest discover -s tests -v
```

改了前端要 `cd web && npm run build` 才会在 `:8080` 生效。

## 配置项

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `DOWNLOAD_DIR` | `/downloads` | 下载文件存放目录 |
| `COOKIE_FILE` | `/config/cookies.txt` | Cookie 文件路径 |
| `PROXY_FILE` | `/config/proxy.txt` | 代理地址文件路径（一行 URL，由界面写入） |
| `POT_PROVIDER_URL` | 空 | bgutil PO Token provider 地址；compose 默认设为 `http://bgutil-provider:4416`，空值表示不显式指定 |
| `BGUTIL_VERSION` | `2.0.2` | compose 中 `bgutil-provider` 镜像版本；需与镜像内插件版本一致 |
| `HTTP_CHUNK_SIZE` | `512M` | 单块大小，支持 `512M` / `1024K` / 字节数；`0` = 不分块 |
| `TASKS_DB` | `<COOKIE_FILE 所在目录>/tasks.db` | 任务记录库（SQLite）路径，默认与 Cookie 同卷；库不可写时删除会写同名 `.deleted` 墓碑 |
| `OUTPUT_TEMPLATE` | `%(title).100B [%(id)s].%(ext)s` | 任务目录内的 yt-dlp 输出模板；禁止绝对路径和 `..`，支持子目录（如 `%(uploader)s/%(title)s.%(ext)s`），最终路径还会被限制在任务目录内 |
| `YTDL_OPTIONS` | 空 | 全局 yt-dlp 选项 JSON，作用于所有任务；受保护键（`outtmpl`、`paths`、`proxy`、`format` 等）会被忽略 |
| `YTDL_OPTIONS_FILE` | 空 | 全局选项 JSON 文件路径；同名键覆盖 `YTDL_OPTIONS`，适合挂载只读配置 |
| `YTDL_OPTIONS_PRESETS` | 空 | 命名预设 JSON，形状 `{"name":{"label":"...","description":"...","options":{...}}}`；前端下拉只展示 label/description |
| `YTDL_OPTIONS_PRESETS_FILE` | 空 | 命名预设 JSON 文件路径；同名预设覆盖 `YTDL_OPTIONS_PRESETS` |
| `DELETE_FILE_ON_TRASHCAN` | `false` | 手动删除任务记录时是否连带删除任务目录（含已下载文件）；默认只删记录，文件保留 |
| `CLEAR_COMPLETED_AFTER` | `0` | 已结束任务记录保留秒数；`0` = 不自动清理。自动清理只删记录，不删磁盘文件 |
| `MAX_CONCURRENT_DOWNLOADS` | `3` | 同时下载的任务数，范围 1–10；非法或越界值自动回退/钳制，超出任务按创建顺序排队 |
| `ACCESS_LOG_QUIET` | `1` | 置 `0` 恢复每条请求的 access log；默认静音成功的 `/api/tasks`、`/api/files` 轮询、`/api/events` SSE 与 `/api/formats` 健康检查 |
| `LOG_FILE` | `/config/webui.log` | 运行日志文件路径；置 `none` 则只走 `docker logs` |
| `LOG_LEVEL` | `INFO` | 日志级别：`DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `LOG_MAX_MB` | `10` | 单个日志文件上限（MB），超出后轮转；`0` = 不轮转 |
| `LOG_BACKUPS` | `5` | 保留的历史日志文件个数 |
| `LOG_CONSOLE` | `1` | 置 `0` 则只写文件，不再打印到 `docker logs` |
| `PORT` | `8080` | 容器内监听端口；健康检查与 compose 端口映射会跟随该变量 |
| `TZ` | `Asia/Shanghai` | 容器内本地时区（IANA 名称）；影响日志时间戳与任务库损坏备份文件名 |
| `PUID` | `10001` | 容器内进程与挂载目录的 UID；设为宿主机用户（如 `1000`）可避免下载文件归属错位 |
| `PGID` | `10001` | 容器内进程与挂载目录的 GID；通常与 `PUID` 一起设置 |
| `WEBUI_ALLOWED_HOSTS` | 空 | 额外放行的 Host（逗号分隔，如自定义域名）；localhost、私网 IP、`host.docker.internal` 默认放行 |

### 输出模板与路径约束

`OUTPUT_TEMPLATE` 只能写任务目录内的**相对模板**。绝对路径或以 `..` 开头的组件会回退到
默认模板并记一条 warning；模板展开后的最终路径还会经过一次 `realpath` 校验，任何试图
写到任务目录之外（包括符号链接）的输出都会被拒绝。默认模板保持“标题 [id].扩展名”，
因此一个任务一个目录、文件名稳定且不会因标题里的斜杠互相覆盖。

### 全局 yt-dlp 选项与命名预设

`YTDL_OPTIONS` / `YTDL_OPTIONS_PRESETS` 适合放站点通用的选项（如 `retries`、限速、
`writesubtitles`），不必改代码。`YTDL_OPTIONS_FILE` 与 `YTDL_OPTIONS_PRESETS_FILE`
可挂载到 `/config` 下，文件内容按同名键覆盖环境变量，便于把配置纳入版本管理。

服务端会强制忽略会破坏内部实现的键（`outtmpl`、`paths`、`proxy`、`cookiefile`、
`logger`、hooks、`extractor_args`、`format`、`merge_output_format`、`exec` 等），
因此全局选项不能越权改写输出路径、代理或 Cookie。前端只能选择预设 id，不能提交任意
选项；`POST /api/download` 的 `preset` 不存在时返回 400。

### 结束任务保留策略

`CLEAR_COMPLETED_AFTER` 大于 0 时，后台线程按该秒数定期清理**已结束**的任务记录
（`finished` / `failed` / `cancelled`），不会碰正在下载或排队的任务。

自动清理**只删记录、不删磁盘文件**：已完成的视频、失败日志、`.part` 残片都还在
`DOWNLOAD_DIR` 里，需要空间时由用户手动删文件或设 `DELETE_FILE_ON_TRASHCAN=true`。
手动删除任务或点“清理已结束”时，该开关决定是否连带 `rmtree` 任务目录；默认 `false`
与 MeTube 一致，避免误删已下载的视频。

对外端口默认 8080，可用 `PORT` 覆盖；容器内监听、健康检查与 compose 映射会一起跟随。

`TZ` 默认 `Asia/Shanghai`，可改为 `UTC`、`Asia/Tokyo` 等 IANA 时区名。它影响服务端日志
时间戳和任务库损坏时的备份文件名；文件列表里的下载时间由浏览器按本地时区格式化。
入口脚本会检查 `/usr/share/zoneinfo`，非法时区名会拒绝启动，避免静默回退成 UTC。

`PUID` / `PGID` 默认为 `10001:10001`。如果宿主机用户 UID/GID 是 `1000`，在 `.env` 或
compose 环境里设置 `PUID=1000`、`PGID=1000`，重启容器后入口脚本会先递归修正
`/downloads`、`/config` 与 `/home/app` 的归属，再以该 UID/GID 启动 uvicorn。
只接受 1-2147483647 的整数；设为 `0` 或非数字会拒绝启动，避免意外回到 root。
用 `docker run --user` 直接指定用户时，入口脚本不会执行 chown，需要自行保证挂载目录可写。

`docker-compose.yml` 的 `BIND_ADDR` 控制宿主机绑定网卡，默认 `0.0.0.0` 以保持现有局域网访问；
建议设为具体 LAN IP（如 `192.168.1.10`）以避开 VPN/公网网卡，设为 `127.0.0.1` 则只允许本机访问。
自定义域名访问时还要把域名写入 `WEBUI_ALLOWED_HOSTS`，否则 Host 校验会返回 400。

`PORT` 必须是 1-65535 的整数。`docker run` 下非法值（如 `abc`）会让应用回退到 8080，健康检查也走同一回退；`docker compose` 会在解析端口映射时直接报错（fail-fast），不会启动出“应用监听 8080、映射却是 abc:abc”的不一致容器。
