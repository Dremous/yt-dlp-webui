"""yt-dlp WebUI - FastAPI 后端入口。

功能：
- POST /api/download  提交下载任务
- GET  /api/formats   可用输出格式
- GET  /api/tasks     任务列表（轮询兜底；含 queue_position）
- GET  /api/events    任务变化 SSE 事件流
- GET  /api/tasks/{task_id}/diagnostics  失败任务日志与复现命令
- DELETE /api/tasks/{task_id}  删除一个已结束的任务记录
- POST /api/tasks/cleanup      清理全部已结束的任务记录
- GET  /api/files     已下载文件列表
- GET  /files/{filename:path}  下载文件（相对路径，含任务子目录）
- DELETE /api/files/{filename:path} 删除文件
- POST /api/cookies   导入 Cookie（cookies.txt）
- GET  /api/cookies/status  查询 Cookie 状态
- DELETE /api/cookies 清除 Cookie
- GET  /api/proxy     查询代理状态
- PUT  /api/proxy     保存代理地址
- DELETE /api/proxy   清除代理
- POST /api/proxy/test 探测代理能否连通 YouTube
- GET  /api/about     应用信息（版本 / ffmpeg 版本 / yt-dlp 版本 / 作者）
- 静态前端挂载在 /
"""

import json
import logging
import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Optional

import yt_dlp
from fastapi import FastAPI, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .downloader import (
    DEFAULT_FORMAT,
    FORMATS,
    DownloadManager,
    QueueFullError,
    is_temp_name,
    normalize_proxy,
)
from .accesslog import install as install_access_log_filter
from .logconfig import setup_logging
from .security import LanGuardMiddleware
from .store import TaskStore
from .tasklog import redact
from .ytdl_options import public_preset_list

# 镜像标签版本：Docker 构建时由 workflow 注入（DATE-SHORT_SHA），本地开发回退为 dev
APP_VERSION = os.environ.get("APP_VERSION", "dev")

# 前端轮询会把 access log 刷满（1.5 秒一条 /api/tasks）。
# 默认只静音成功的轮询请求，4xx/5xx 照旧打印；排查时可设 ACCESS_LOG_QUIET=0 恢复全量。
install_access_log_filter(
    disabled=os.environ.get("ACCESS_LOG_QUIET", "1").lower() in ("0", "false", "off", "no")
)

# 容器走 app.serve，本地开发用 uvicorn app.main:app；两个入口都读同一组 LOG_* 变量。
# setup_logging 幂等，serve 里已经调过也不会重复挂 handler。
setup_logging()

# ---------------------------------------------------------------------------
# 下载目录、Cookie 文件与代理配置（容器内可通过环境变量覆盖）
# ---------------------------------------------------------------------------
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/downloads"))
COOKIE_FILE = Path(os.environ.get("COOKIE_FILE", "/config/cookies.txt"))
PROXY_FILE = Path(os.environ.get("PROXY_FILE", "/config/proxy.txt"))
# PO Token sidecar 地址；不配置时保持 yt-dlp 原有行为。compose 会指向 bgutil-provider。
POT_PROVIDER_URL = os.environ.get("POT_PROVIDER_URL", "")
# 任务记录库：默认与 Cookie 同卷（配置卷小且必须持久），可用 TASKS_DB 单独指定
TASKS_DB = os.environ.get("TASKS_DB") or str(Path(COOKIE_FILE).parent / "tasks.db")
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

manager = DownloadManager(
    DOWNLOAD_DIR,
    COOKIE_FILE,
    PROXY_FILE,
    store=TaskStore(TASKS_DB),
    pot_provider_url=POT_PROVIDER_URL,
)

# 代理连通性探测目标：Google 的 204 探针端点，无正文、开销极小；
# 且它与 YouTube 同属被墙域名，能真实反映「这个代理到底能不能出去看 YouTube」。
PROXY_TEST_URL = "https://www.youtube.com/generate_204"
PROXY_TEST_TIMEOUT = 10  # 单位：秒。国内配代理时超时太短容易误报失败

app = FastAPI(title="yt-dlp WebUI", version="1.0.0")
app.add_middleware(LanGuardMiddleware)
log = logging.getLogger(__name__)


class DownloadRequest(BaseModel):
    url: str = Field(..., max_length=2048, description="视频 / 音频 URL")
    format: str = Field(
        DEFAULT_FORMAT,
        description="输出格式的预设 id，取值见 GET /api/formats（如 best / mp4 / mp4_1080 / mp3 / m4a）",
    )
    preset: Optional[str] = Field(
        None,
        max_length=32,
        description="可选的命名 yt-dlp 附加预设 id，取值见 GET /api/presets",
    )


class ProxyRequest(BaseModel):
    url: str = Field(..., max_length=2048,
                     description="代理地址，如 http://host.docker.internal:7890")


class ProxyTestRequest(BaseModel):
    url: Optional[str] = Field(None, max_length=2048,
                               description="待测代理；省略时测试当前已保存的代理")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@app.get("/api/formats")
def get_formats():
    return [{"id": k, "label": v["label"]} for k, v in FORMATS.items()]


@app.get("/api/presets")
def get_presets():
    """命名 yt-dlp 附加预设；选项本身不下发，避免前端构造任意参数。"""
    return public_preset_list()


@app.post("/api/download")
def start_download(req: DownloadRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL 不能为空")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="请输入合法的 http(s) 链接")
    if req.format not in FORMATS:
        raise HTTPException(status_code=400, detail=f"不支持的格式：{req.format}")
    try:
        task = manager.submit(url, req.format, preset=req.preset)
    except QueueFullError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"task_id": task.id}


@app.get("/api/tasks")
def list_tasks(limit: int = Query(30, ge=1, le=50)):
    return _tasks_payload(limit)


# SSE 每次最多推送的任务数；与 /api/tasks 默认一致，避免前端首次连接拿到
# 超出列表页展示范围的数据。
SSE_TASK_LIMIT = 30
SSE_KEEPALIVE_SECONDS = 15
SSE_MIN_INTERVAL_SECONDS = 0.5


def _tasks_payload(limit: int = 30) -> dict:
    """任务列表和 SSE 共用的一份响应形状，避免两个接口字段漂移。"""
    # ended 是全量计数：前端用它决定「清理已结束」按钮是否出现，
    # 只数 limit 之内的任务会漏掉列表之外的可清理项。
    return {
        "total": manager.count(),
        "ended": manager.count_ended(),
        "tasks": manager.snapshot(limit),
    }


def _sse_event(event: str, payload: dict) -> str:
    """把 JSON 编码成 SSE 帧；ensure_ascii=False 保留中文任务标题。"""
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n"


@app.get("/api/events")
def task_events(limit: int = Query(SSE_TASK_LIMIT, ge=1, le=50)):
    """任务变化的事件流。

    采用 SSE 而不是 WebSocket：浏览器原生 EventSource 自动重连，服务端仍然
    是普通 HTTP，反代只需关掉缓冲。每次任务状态/进度变化唤醒一次，生成器
    自带 0.5 秒节流，避免 yt-dlp 每个 chunk 都推一帧。
    """
    def generate():
        last_payload = None
        while True:
            seq = manager.event_seq
            payload = _sse_event("tasks", _tasks_payload(limit))
            if payload != last_payload:
                yield payload
                last_payload = payload
                # 进度回调可能非常密集；把 0.5 秒内的变化合并成下一帧。
                time.sleep(SSE_MIN_INTERVAL_SECONDS)
            else:
                # 没有变化时发注释心跳，防止代理/浏览器把长连接判死。
                yield ": keep-alive\n\n"
            manager.wait_for_event(seq, timeout=SSE_KEEPALIVE_SECONDS)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # nginx 默认会缓冲代理响应，SSE 会被攒住；显式关闭。
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/tasks/{task_id}/cancel")
def cancel_task(task_id: str):
    try:
        manager.cancel(task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="任务不存在") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "id": task_id}


@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: str):
    """删除一个已结束的任务记录；失败/取消的任务会连带清理任务目录。"""
    try:
        result = manager.remove_task(task_id)
    except KeyError:
        # from None：KeyError 的文本是内部任务 ID，不该出现在异常链里
        raise HTTPException(status_code=404, detail="任务不存在") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, **result}


@app.post("/api/tasks/cleanup")
def cleanup_tasks():
    """清理全部已结束的任务记录，返回实际删除的数量。"""
    return {"ok": True, "removed": manager.remove_finished()}


@app.get("/api/tasks/{task_id}/diagnostics")
def task_diagnostics(task_id: str, tail: int = Query(200, ge=1, le=1000)):
    """失败任务诊断：yt-dlp 日志末尾 + 可复制的复现命令。"""
    try:
        return manager.diagnostics(task_id, max_lines=tail)
    except KeyError:
        raise HTTPException(status_code=404, detail="任务不存在") from None


# 任务目录名是 uuid4().hex[:8]；只在文件列表展示层去掉这个前缀，
# 实际路径仍保留任务目录，断点续传、取消清理和下载链接都不受影响。
_TASK_DIR_PREFIX_RE = re.compile(r"^[0-9a-f]{8}/", re.IGNORECASE)


def _display_file_name(name: str) -> str:
    return _TASK_DIR_PREFIX_RE.sub("", name, count=1)


@app.get("/api/files")
def list_files():
    files = []
    # 用 absolute() 而不是 resolve()：DOWNLOAD_DIR 是符号链接时，rglob 返回的
    # 路径仍带链接前缀，拿 resolve() 后的真实路径做 relative_to 会抛 ValueError。
    root = DOWNLOAD_DIR.absolute()
    # 递归扫描（每个任务在独立子目录中），返回相对路径；排除 .part / .part-FragN 等临时文件
    scanned = []
    try:
        it = DOWNLOAD_DIR.rglob("*")
        for p in it:
            if not p.is_file() or is_temp_name(p.name):
                continue
            try:
                st = p.stat()
                name = p.absolute().relative_to(root).as_posix()
            except (OSError, ValueError):
                continue  # 扫描期间文件被并发删除 / 路径异常，跳过而非报错
            scanned.append((name, st.st_mtime, st.st_size))
    except OSError:
        pass  # rglob 遍历中目录被并发删除，整体容错
    scanned.sort(key=lambda x: x[1], reverse=True)
    for name, mtime, size in scanned:
        files.append({
            "name": name,
            # 文件名展示去掉 <task_id>/ 前缀；name 仍保留完整相对路径供下载/删除。
            "display_name": _display_file_name(name),
            "size": size,
            "mtime": int(mtime),
        })
    return files


def _resolve_in_downloads(filename: str) -> Path:
    """把用户提供的相对路径解析到下载目录内，杜绝路径穿越。

    filename 里的 NUL 会让 os.path.realpath 抛 ValueError（而不是 OSError），
    必须一起拦住，否则会变成 500；对客户端来说这只是不存在的文件。
    """
    root = DOWNLOAD_DIR.resolve()
    try:
        path = (DOWNLOAD_DIR / filename).resolve()
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="文件不存在") from None
    if not path.is_relative_to(root):
        raise HTTPException(status_code=404, detail="文件不存在")
    return path


@app.get("/files/{filename:path}")
def get_file(filename: str):
    path = _resolve_in_downloads(filename)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(path, filename=path.name)


@app.delete("/api/files/{filename:path}")
def delete_file(filename: str):
    path = _resolve_in_downloads(filename)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    try:
        path.unlink()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="文件不存在") from None
    except OSError:
        # 异常文本可能包含服务器绝对路径；控制台留完整堆栈，客户端只给通用提示。
        log.exception("删除文件失败：%s", path)
        raise HTTPException(status_code=500, detail="删除文件失败，请查看服务端日志") from None
    # 若父目录是任务子目录且已空，一并清理；并发删除时失败不影响主操作
    root = DOWNLOAD_DIR.resolve()
    parent = path.parent
    try:
        if parent != root and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass
    return {"ok": True, "deleted": path.name}


# ---------------------------------------------------------------------------
# Cookie 导入 / 状态 / 清除
# ---------------------------------------------------------------------------
MAX_COOKIE_BYTES = 5 * 1024 * 1024
_COOKIE_READ_CHUNK = 64 * 1024
_NETSCAPE_HEADER = "# Netscape HTTP Cookie File"
_HTTPONLY_PREFIX = "#HttpOnly_"
_NETSCAPE_FIELD_COUNT = 7


def _cookie_text(value, label: str, *, allow_empty: bool = False) -> str:
    """把 JSON Cookie 字段规范成可安全写入制表符分隔文件的文本。"""
    if value is None:
        raise HTTPException(status_code=400, detail=f"Cookie JSON 的 {label} 不能为空")
    if not isinstance(value, str):
        value = str(value)
    if any(ch in value for ch in ("\t", "\r", "\n")):
        raise HTTPException(
            status_code=400,
            detail=f"Cookie JSON 的 {label} 不能包含制表符或换行",
        )
    if not allow_empty and not value.strip():
        raise HTTPException(status_code=400, detail=f"Cookie JSON 的 {label} 不能为空")
    return value


def _cookie_flag(value, label: str, *, default: bool = False) -> bool:
    """解析浏览器 JSON 的布尔字段，兼容 true/false 与常见字符串写法。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes", "on"):
            return True
        if normalized in ("false", "0", "no", "off", ""):
            return False
    raise HTTPException(
        status_code=400,
        detail=f"Cookie JSON 的 {label} 需为布尔值",
    )


def _cookie_expiry(item: dict) -> str:
    """把浏览器 JSON 的到期时间转成 Netscape 的秒级整数；会话 Cookie 写 0。"""
    raw = item.get("expirationDate")
    if raw in (None, ""):
        raw = item.get("expires")
    if raw in (None, ""):
        return "0"
    try:
        expires = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(
            status_code=400,
            detail="Cookie JSON 的 expirationDate 不是有效时间",
        ) from None
    return str(expires) if expires > 0 else "0"


def _json_cookies_to_netscape(parsed: list) -> str:
    """把浏览器 JSON Cookie 转成 yt-dlp 可读取的 Netscape cookies.txt。

    浏览器扩展常见字段是 domain / hostOnly / path / secure / expirationDate /
    name / value / httpOnly；不同扩展可能多带 sameSite 等字段，这里忽略。
    """
    lines = []
    for index, item in enumerate(parsed, 1):
        if not isinstance(item, dict):
            raise HTTPException(
                status_code=400,
                detail=f"Cookie JSON 第 {index} 项不是对象",
            )

        domain = _cookie_text(item.get("domain"), f"第 {index} 项 domain").strip()
        if not domain or "/" in domain or " " in domain:
            raise HTTPException(
                status_code=400,
                detail=f"Cookie JSON 第 {index} 项 domain 无效",
            )

        host_only = _cookie_flag(item.get("hostOnly"), f"第 {index} 项 hostOnly")
        include_subdomains = _cookie_flag(
            item.get("includeSubdomains"), f"第 {index} 项 includeSubdomains"
        )
        if host_only:
            domain = domain.lstrip(".")
            include_subdomains = False
        elif include_subdomains or domain.startswith("."):
            include_subdomains = True
            if not domain.startswith("."):
                domain = "." + domain
        if not domain.strip("."):
            raise HTTPException(
                status_code=400,
                detail=f"Cookie JSON 第 {index} 项 domain 无效",
            )

        path = _cookie_text(
            item.get("path") or "/", f"第 {index} 项 path", allow_empty=True
        ) or "/"
        if not path.startswith("/"):
            path = "/" + path

        secure = _cookie_flag(item.get("secure"), f"第 {index} 项 secure")
        http_only = _cookie_flag(item.get("httpOnly"), f"第 {index} 项 httpOnly")
        name = _cookie_text(item.get("name"), f"第 {index} 项 name")
        value = _cookie_text(
            item.get("value"), f"第 {index} 项 value", allow_empty=True
        )

        domain_field = f"{_HTTPONLY_PREFIX}{domain}" if http_only else domain
        lines.append(
            "\t".join([
                domain_field,
                "TRUE" if include_subdomains else "FALSE",
                path,
                "TRUE" if secure else "FALSE",
                _cookie_expiry(item),
                name,
                value,
            ])
        )

    if not lines:
        raise HTTPException(status_code=400, detail="Cookie JSON 没有可导入的项")
    return (
        f"{_NETSCAPE_HEADER}\n"
        "# Converted from browser JSON by yt-dlp WebUI\n"
        "\n"
        + "\n".join(lines)
        + "\n"
    )


def _validate_netscape_cookie_text(text: str) -> None:
    """按 yt-dlp 的 Netscape 解析规则校验 Cookie 文件。"""
    lines = text.splitlines()
    if not lines or not lines[0].lstrip().startswith(_NETSCAPE_HEADER):
        raise HTTPException(
            status_code=400,
            detail="Cookie 文件缺少 Netscape HTTP Cookie File 头",
        )

    for line in lines[1:]:
        if not line.strip():
            continue
        # #HttpOnly_ 是 Netscape 的 HttpOnly Cookie 数据行，不是注释。
        if line.startswith(_HTTPONLY_PREFIX):
            line = line[len(_HTTPONLY_PREFIX):]
        elif line.lstrip().startswith("#"):
            continue

        fields = line.split("\t")
        if len(fields) != _NETSCAPE_FIELD_COUNT:
            raise HTTPException(
                status_code=400,
                detail="Netscape 格式错误：每行应有 7 个制表符分隔字段",
            )
        if fields[4] and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", fields[4]):
            raise HTTPException(
                status_code=400,
                detail="Netscape 格式错误：expires 字段必须是数字或空值",
            )



async def _read_cookie_upload(file: UploadFile) -> bytes:
    """读取 Cookie 内容，最多 MAX_COOKIE_BYTES。

    Starlette 的 multipart 解析器在写入临时文件时维护 UploadFile.size，先看它
    可以在把文件读进内存前拒绝超大上传；size 不可用时按块读取，最多只多读 1
    字节用于判断超限，不会一次把整个文件读进内存。
    """
    size = getattr(file, "size", None)
    if size is not None and size > MAX_COOKIE_BYTES:
        raise HTTPException(status_code=413, detail="Cookie 文件过大（上限 5MB）")

    chunks = []
    total = 0
    while True:
        # 多读 1 字节用于判断是否超限；这是唯一超出上限的内存占用
        chunk = await file.read(min(_COOKIE_READ_CHUNK, MAX_COOKIE_BYTES + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_COOKIE_BYTES:
            raise HTTPException(status_code=413, detail="Cookie 文件过大（上限 5MB）")
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/api/cookies")
async def upload_cookie(file: UploadFile):
    content = await _read_cookie_upload(file)
    if not content:
        raise HTTPException(status_code=400, detail="文件内容为空")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Cookie 文件必须是 UTF-8 文本")
    normalized = text.lstrip("\ufeff \t\r\n")

    # Netscape 格式：以头部注释开头，每行数据需为 7 个制表符分隔字段。
    if normalized.startswith(_NETSCAPE_HEADER):
        _validate_netscape_cookie_text(normalized)
        content = normalized.encode("utf-8")
    # JSON 格式：接受浏览器扩展导出，转换成 yt-dlp 真正能读取的 Netscape。
    elif normalized.startswith(("{", "[")):
        try:
            parsed = json.loads(text.lstrip("\ufeff"))
        except ValueError:
            raise HTTPException(status_code=400, detail="Cookie JSON 解析失败")
        if isinstance(parsed, dict):
            if isinstance(parsed.get("cookies"), list):
                parsed = parsed["cookies"]
            else:
                parsed = [parsed]
        if not isinstance(parsed, list) or not parsed:
            raise HTTPException(status_code=400, detail="Cookie JSON 需为非空数组")
        converted = _json_cookies_to_netscape(parsed)
        _validate_netscape_cookie_text(converted)
        content = converted.encode("utf-8")
    else:
        raise HTTPException(
            status_code=400,
            detail="无法识别的 Cookie 格式：需为 Netscape cookies.txt 或浏览器 JSON",
        )

    manager.save_cookie(content)
    return {"ok": True}


@app.get("/api/cookies/status")
def cookie_status():
    return manager.cookie_info()


@app.delete("/api/cookies")
def delete_cookie():
    manager.remove_cookie()
    return {"ok": True, "deleted": True}


# ---------------------------------------------------------------------------
# 网络代理：状态 / 保存 / 清除 / 连通性测试
# ---------------------------------------------------------------------------
def _localhost_hint(proxy: str) -> Optional[str]:
    """容器内填 127.0.0.1 是最常见的误配：那指向容器自己，而不是宿主机。

    仅当自身确实运行在容器中时才提示；直接跑在宿主机上时，127.0.0.1 可能是对的。
    """
    if not Path("/.dockerenv").exists():
        return None
    host = (urllib.parse.urlparse(proxy).hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return None
    return (
        "检测到地址是 127.0.0.1：当前运行在容器内，它指向容器自身而不是宿主机。"
        "若代理装在宿主机，请改成 host.docker.internal（或代理所在机器的局域网 IP）"
    )


def _humanize_proxy_error(exc: Exception) -> str:
    """把底层网络异常翻译成能照着排查的中文提示。

    yt-dlp 的异常可能带完整代理 URL（含账号密码），所有分支先统一脱敏。
    """
    msg = redact(str(exc))
    lower = msg.lower()
    if "connection refused" in lower:
        return "连接被拒绝：代理地址/端口不对，或宿主机代理未在该端口监听"
    if "timed out" in lower or "timeout" in lower:
        return ("连接超时：代理无响应。Linux/NAS 上请确认代理已开启「允许局域网」"
                "（Clash 的 allow-lan），并已放行防火墙端口")
    if "socks" in lower or "pysocks" in lower:
        return f"SOCKS 代理不可用：{msg[:200]}"
    if "certificate" in lower or "ssl" in lower:
        return f"TLS/证书校验失败：{msg[:200]}"
    return msg[:300] or exc.__class__.__name__


def _probe_proxy(proxy: str) -> dict:
    """带着代理向 YouTube 发一次轻量请求，返回结构化结果。

    刻意不抛异常：前端需要区分「代理不通」和「代理配错」，
    把原因显示在界面上，比抛出 500 有用得多。
    """
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": PROXY_TEST_TIMEOUT,
        "proxy": proxy,  # 与真实下载走同一条 yt-dlp 请求链路
    }
    started = time.monotonic()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            with ydl.urlopen(PROXY_TEST_URL) as resp:
                status = resp.status
    except Exception as exc:  # noqa: BLE001 - 任意网络/代理异常都要反馈给前端
        return {"ok": False, "error": _humanize_proxy_error(exc),
                "target": PROXY_TEST_URL}
    latency_ms = int((time.monotonic() - started) * 1000)
    if status != 204:
        return {"ok": False, "error": f"目标返回 HTTP {status}",
                "target": PROXY_TEST_URL}
    return {"ok": True, "latency_ms": latency_ms, "target": PROXY_TEST_URL}


@app.get("/api/proxy")
def proxy_status():
    return manager.proxy_status()


@app.put("/api/proxy")
def save_proxy(req: ProxyRequest):
    try:
        url = manager.save_proxy(req.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # 保存成功后只回显脱敏地址，代理密码不进入前端状态。
    status = manager.proxy_status()
    result = {
        "ok": True,
        "url": status["url"],
        "has_credentials": status["has_credentials"],
    }
    hint = _localhost_hint(url)
    if hint:
        result["hint"] = hint  # 保存时就把提示给出，不必等到测试
    return result


@app.delete("/api/proxy")
def delete_proxy():
    manager.remove_proxy()
    return {"ok": True, "deleted": True}


@app.post("/api/proxy/test")
def test_proxy(req: Optional[ProxyTestRequest] = None):
    """探测代理能否连通 YouTube。

    优先测试请求里传入的地址（还没保存也能先试），没传则测试当前已保存的代理。
    """
    if req is not None and req.url:
        try:
            url = normalize_proxy(req.url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    else:
        url = manager.proxy
        if not url:
            raise HTTPException(status_code=400, detail="尚未配置代理，请先填写代理地址")
    result = _probe_proxy(url)
    hint = _localhost_hint(url)
    if hint:
        result["hint"] = hint
    return result


# ---------------------------------------------------------------------------
# 应用信息（「关于」界面数据来源）
# ---------------------------------------------------------------------------
def parse_ffmpeg_version(output: str) -> str:
    """从 `ffmpeg -version` 输出中提取构建版本号。

    第一行形如：
    ffmpeg version n9.0.2-57-gd838f9f9ae-20261115 Copyright (c) ...
    只取 version 与 Copyright 之间的构建标识；解析失败时返回“不可用”。
    """
    for line in output.splitlines():
        line = line.strip()
        prefix = "ffmpeg version "
        if not line.startswith(prefix):
            continue
        version = line[len(prefix):]
        if " Copyright " in version:
            version = version.split(" Copyright ", 1)[0]
        return version.strip() or "不可用"
    return "不可用"


def _ffmpeg_version() -> str:
    """运行 ffmpeg 读取实际构建版本；本地未安装时返回“不可用”。"""
    try:
        result = subprocess.run(
            ["ffmpeg", "-version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "不可用"
    if result.returncode != 0:
        return "不可用"
    return parse_ffmpeg_version(result.stdout or "")


@app.get("/api/about")
def about():
    return {
        "name": "yt-dlp WebUI",
        "version": APP_VERSION,                    # 镜像标签版本（如 20261016-abc1234）
        "ffmpeg_version": _ffmpeg_version(),       # slim/latest 内的实际 ffmpeg 构建版本
        "yt_dlp_version": yt_dlp.version.__version__,
        "output_template": manager.output_template,
        "clear_completed_after": manager.clear_completed_after,
        "delete_file_on_trashcan": manager.delete_file_on_trashcan,
        "author": "Dremous",
        "repo": "https://github.com/Dremous/yt-dlp-webui",
    }


# ---------------------------------------------------------------------------
# 静态前端
# ---------------------------------------------------------------------------
STATIC_DIR = Path(__file__).resolve().parent / "static"
# app/static 在 .gitignore 里，干净 clone 本地开发时还不存在；先建空目录，
# 让 uvicorn 能起来（前端未构建时 / 返回 404，构建后即可用）。只读部署
# 下 mkdir 失败也不影响启动，交给 check_dir=False 处理。
try:
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True, check_dir=False), name="static")
