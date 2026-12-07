"""下载管理器：基于 yt-dlp 的 Python API 实现后台下载任务。

设计要点：
- 所有 URL 都通过 yt-dlp 的 Python API 传递（绝不使用 shell 拼接），避免命令注入。
- 每个任务写入自己的子目录，产物按任务隔离，消除并发误判。
- 用信号量限制最大并发，用上限清理完成任务，防止线程/内存无限增长。
- Cookie 与代理都以「文件持久化 + 内存缓存」的方式提供，改完立即对新任务生效。
"""

import logging
import os
import re
import shlex
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional

import yt_dlp

from .cookie_meta import parse_cookie_metadata
from .store import TaskStore
from .tasklog import TaskLogger, read_log_tail, redact
from .ytdl_options import (
    load_ytdl_options,
    load_ytdl_presets,
    merge_ytdl_options,
)

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 输出格式预设
# ---------------------------------------------------------------------------
# 每个预设就是一段 yt-dlp opts，前端下拉框完全由 /api/formats 驱动——加一档只改这里，
# 前端不用动。
#
# 视频预设的通用写法：
# - `bv` + `ba` 分别取最好的纯视频流与纯音频流再合并。YouTube 的高分辨率是音视频分离的，
#   只写 bv 会得到无声视频；`/b` 兜住「只有合并流」的站点（哔哩哔哩、部分自建站）。
# - 先试 mp4 + m4a 的组合，再退化到任意编码，最后退化到单一流：某档分辨率只有 AV1/VP9
#   时，前一条匹配不到也不会整单失败。
# - merge_output_format=mp4 保证成品是 .mp4，而不是 ffmpeg 默认挑的 .mkv/.webm。
# 音频预设统一 bestaudio + FFmpegExtractAudio：MP3 按 preferredquality 转码；
# m4a 档把音频装进 m4a 容器——源是 AAC 时 ffmpeg 直接 copy（无损），Opus 等才转码，
# 否则产物会沿用源的 .mp4/.webm 扩展名，与“M4A 音频”的档位名不符。
def _mp3_options(quality: str) -> dict:
    """MP3 预设：只下音轨，再按指定码率转码。"""
    return {
        "format": "bestaudio/best",
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": quality,
            }
        ],
    }


def _video_options(max_height: Optional[int] = None,
                   prefer_avc: bool = False) -> dict:
    """MP4 视频预设：按分辨率上限选流，并尽量凑成 mp4 + m4a。

    分辨率上限是“优先目标”而不是硬约束：直链 / 自建站常常没有 height 元数据，
    此时 `b[height<=N]` 会全部失配；链尾的 `/b` 兜底到站点最佳流，保证任务能完成。
    代价是这类源可能高于所选档位——对 WebUI 来说，“能下”比“精确卡分辨率”更重要。
    """
    if prefer_avc:
        # avc1 = H.264：老设备、剪辑软件、部分播放器只认它。YouTube 的 H.264 最高到 1080p
        chain = (
            "bv[vcodec^=avc1]+ba[ext=m4a]"
            "/bv[ext=mp4]+ba[ext=m4a]"
            "/b[ext=mp4]/b"
        )
    else:
        cap = f"[height<={max_height}]" if max_height else ""
        chain = (
            f"bv{cap}[ext=mp4]+ba[ext=m4a]"
            f"/bv{cap}+ba"
            f"/b{cap}"
            "/b"
        )
    return {"format": chain, "merge_output_format": "mp4"}


# 默认档位：界面预选、API 未传 format 时都用它。改默认只改这一处（前端另有硬编码
# 兜底值，见 web/src/components/DownloadForm.jsx）。
DEFAULT_FORMAT = "best"

# yt-dlp 的 postprocessor hook 会带 `postprocessor` 名称（pp_key()，如
# Merger / ExtractAudio），用它把泛化的“合并 / 转码中”细分成用户能看懂的具体
# 阶段。未知后处理器一律回退到“后期处理中”，避免把元数据整理等步骤误报成转码。
POSTPROCESSOR_STAGE_LABELS = {
    "Merger": "合并中",
    "ExtractAudio": "转码中",
    "VideoConvertor": "转码中",
    "VideoRemuxer": "转码中",
    "SubtitlesConvertor": "转码中",
    "ThumbnailsConvertor": "转码中",
}
POSTPROCESSOR_STAGE_FALLBACK = "后期处理中"

FORMATS: Dict[str, dict] = {
    # ---- 视频 ----
    # 默认档：不转码，直接拿站点给的最高画质（可能是 webm / AV1）
    "best": {
        "label": "最佳格式（默认，保留原始编码）",
        "options": {
            "format": "bestvideo+bestaudio/best",
        },
    },
    "mp4": {
        "label": "MP4 视频（最高 mp4 画质）",
        "options": {
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "merge_output_format": "mp4",
        },
    },
    "mp4_2160": {"label": "MP4 4K（2160p）", "options": _video_options(2160)},
    "mp4_1440": {"label": "MP4 2K（1440p）", "options": _video_options(1440)},
    "mp4_1080": {"label": "MP4 1080p", "options": _video_options(1080)},
    "mp4_720": {"label": "MP4 720p", "options": _video_options(720)},
    "mp4_480": {"label": "MP4 480p（省流量）", "options": _video_options(480)},
    "mp4_avc": {
        "label": "MP4 H.264（老设备 / 剪辑软件兼容）",
        "options": _video_options(prefer_avc=True),
    },
    # ---- 音频 ----
    "mp3": {"label": "MP3 音频（192kbps）", "options": _mp3_options("192")},
    "mp3_320": {"label": "MP3 音频（320kbps 高品质）", "options": _mp3_options("320")},
    "mp3_128": {"label": "MP3 音频（128kbps 省空间）", "options": _mp3_options("128")},
    "m4a": {
        "label": "M4A 音频（AAC 直封，Opus 等转码）",
        "options": {
            "format": "bestaudio[ext=m4a]/bestaudio/best",
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "m4a",
                    "preferredquality": "192",
                }
            ],
        },
    },
}

# 资源上限（防止无限增长 / 无节制并发）
MAX_CONCURRENT_DEFAULT = 3  # 默认最大并发下载数；YouTube 对同 IP 的并发很敏感
MAX_CONCURRENT_LIMIT = 10   # 防止误配成几十个任务同时抢代理/带宽
MAX_TASKS = 50              # 内存中保留的最大任务记录数（防脚本刷任务；满了拒绝新任务而不是取消排队中的）


def _resolve_max_concurrent(value: Optional[int] = None) -> int:
    """读取最大并发数：显式参数优先，其次环境变量，最后回退默认值。

    非法值不抛异常：这是容器启动路径，配置写错不能让 WebUI 起不来；
    统一钳制到 1..MAX_CONCURRENT_LIMIT，并在日志里留下线索。
    """
    raw = value if value is not None else os.environ.get(
        "MAX_CONCURRENT_DOWNLOADS", MAX_CONCURRENT_DEFAULT
    )
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        log.warning("MAX_CONCURRENT_DOWNLOADS=%r 不是整数，使用默认 %d",
                    raw, MAX_CONCURRENT_DEFAULT)
        parsed = MAX_CONCURRENT_DEFAULT
    if parsed < 1 or parsed > MAX_CONCURRENT_LIMIT:
        log.warning(
            "MAX_CONCURRENT_DOWNLOADS=%r 超出范围 1..%d，已自动钳制",
            raw, MAX_CONCURRENT_LIMIT,
        )
        parsed = max(1, min(parsed, MAX_CONCURRENT_LIMIT))
    return parsed


def _parse_size(raw: str) -> int:
    """解析 `512M` / `1024K` / 纯字节的配置值；0、空串、负数、写错一律当「不分块」。"""
    raw = (raw or "").strip().lower()
    if raw in ("", "0", "off", "none"):
        return 0
    unit = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}.get(raw[-1:], 1)
    num = raw[:-1] if raw[-1:] in ("k", "m", "g") else raw
    try:
        value = int(float(num) * unit)
    except (ValueError, OverflowError):
        # 写错或数值超出范围（inf）都退回单连接：这是模块级常量，
        # 抛在 import 阶段等于容器起不来
        return 0
    return value if value > 0 else 0


# 单块大小（字节），0 = 不分块、一条连接直下。
# yt-dlp 的 http 下载器每块结束时会主动换连接（NextFragment，且不消耗重试次数），
# 所以块越小连接越密、越容易被服务端按频次限流；块越大则单次失败重下的越多。
# 默认 512M：20GB 的文件约 38 次请求，单次断流最多损失 512MB。
HTTP_CHUNK_SIZE = _parse_size(os.environ.get("HTTP_CHUNK_SIZE", "512M"))

# 下载中可能残留的临时/中间文件后缀，不视作最终产物（列表扫描时同样过滤）
# 注意：.log 是失败时留下的排查日志，必须排除，否则会被当成下载好的成品返回给前端
TMP_SUFFIXES = (
    ".part", ".ytdl", ".tmp", ".temp", ".webp",
    ".jpg", ".png", ".description", ".info.json", ".log",
)

# HLS/DASH 分片下载时，yt-dlp 会把分片临时文件写成 `.part-FragN`；
# 它不以 `.part` 结尾，只靠 endswith(TMP_SUFFIXES) 会漏掉。
_PART_FRAG_RE = re.compile(r"\.(?:part|ytdl)-Frag\d+$")


def is_temp_name(name: str) -> bool:
    """判断文件名是否是下载中的临时/中间产物（含 `.part-FragN`）。"""
    return name.endswith(TMP_SUFFIXES) or bool(_PART_FRAG_RE.search(name))


# 失败时保留在任务子目录里的 yt-dlp 详细日志文件名
LOG_NAME = "yt-dlp.log"
# 失败时打印到容器日志（docker logs）的末段行数
LOG_TAIL_LINES = 30

# 已结束的任务状态：只有这些状态允许从列表删除，进行中的必须先取消
ENDED_STATES = ("finished", "failed", "cancelled")

# 结束任务保留策略默认值：
# - 不自动清理记录（CLEAR_COMPLETED_AFTER=0）
# - 手动删除记录时不删磁盘文件（DELETE_FILE_ON_TRASHCAN=false）
DEFAULT_CLEAR_COMPLETED_AFTER = 0
DEFAULT_DELETE_FILE_ON_TRASHCAN = False


def _resolve_clear_after(value: Optional[int] = None) -> int:
    """解析结束任务保留秒数；非整数或负数按 0（不自动清理）处理。"""
    raw = value if value is not None else os.environ.get("CLEAR_COMPLETED_AFTER", "")
    if raw in (None, ""):
        return DEFAULT_CLEAR_COMPLETED_AFTER
    try:
        seconds = int(float(raw))
    except (TypeError, ValueError):
        log.warning("CLEAR_COMPLETED_AFTER=%r 不是整数，使用默认 0", raw)
        return DEFAULT_CLEAR_COMPLETED_AFTER
    if seconds < 0:
        log.warning("CLEAR_COMPLETED_AFTER=%r 不能为负数，使用默认 0", raw)
        return DEFAULT_CLEAR_COMPLETED_AFTER
    return seconds


def _resolve_delete_file_on_trashcan(value: Optional[bool] = None) -> bool:
    """解析删除任务时是否连带删除任务目录；只接受常见 true 值。"""
    if value is not None:
        return bool(value)
    raw = os.environ.get("DELETE_FILE_ON_TRASHCAN", "").strip().lower()
    return raw in ("1", "true", "yes", "on")

# 重启后给中断任务的说明：.part 还在，点重试即可续传
RESTART_ERROR = "服务重启导致任务中断，点「重试」可继续（已下载的部分会尽量续传）"

# 允许的代理协议：socks5h 表示由代理端解析域名，容器/远程代理场景更省事
ALLOWED_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")


def normalize_proxy(url: str) -> str:
    """校验并规范化代理地址；非法时抛出 ValueError（中文提示，直接反馈给前端）。

    允许省略协议，如只填 `host.docker.internal:7890`，缺省按 http:// 处理。

    `socks5://` 会被升级成 `socks5h://`：两者唯一的差别是域名由谁解析——
    socks5 由客户端在本地解析（PySocks 默认 rdns=False），容器里的 DNS 往往拿到
    被污染或离代理很远的 googlevideo 记录，连上去容易被对端直接 RST；
    socks5h 把主机名交给代理端解析，与代理出口的地理位置一致，才是容器场景该用的。
    输入仍接受 socks5（老配置不必手改），落盘与运行时一律用 socks5h。
    """
    raw = (url or "").strip()
    if not raw:
        raise ValueError("代理地址不能为空")
    if "://" not in raw:
        raw = "http://" + raw  # 只填 host:port 时按 http 代理处理
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ALLOWED_PROXY_SCHEMES:
        raise ValueError("代理协议仅支持 http / https / socks5 / socks5h")
    if not parsed.hostname:
        raise ValueError("代理地址缺少主机名")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("代理端口不合法（应为 0-65535 的整数）")
    if port is None:
        raise ValueError("代理地址必须带端口，例如 http://host.docker.internal:7890")
    # 只改协议头，保留 userinfo / 主机 / 端口原样
    if parsed.scheme == "socks5":
        raw = "socks5h://" + raw.split("://", 1)[1]
    return raw


def mask_proxy_url(url: str) -> tuple[str, bool]:
    """把代理 URL 中的 userinfo 换成 ***，返回 (展示地址, 是否含凭证)。

    代理状态接口必须使用这个函数：页面只需要知道“配了哪个主机/端口”，
    不需要把 user:password 再回传给浏览器。真实地址仍只保存在 0600 的配置文件里。
    """
    parsed = urllib.parse.urlparse(url)
    has_credentials = bool(parsed.username or parsed.password)
    if not has_credentials:
        return url, False
    host = parsed.hostname or ""
    if ":" in host:  # IPv6 放进 netloc 时需要方括号
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"***@{host}"
    if port is not None:
        netloc += f":{port}"
    return parsed._replace(netloc=netloc).geturl(), True


class DownloadCancelled(Exception):
    """下载被用户主动取消时抛出的内部信号。"""

    pass


class QueueFullError(Exception):
    """任务记录已达上限，且没有可回收的已结束记录。"""

    pass


# 任务目录内的默认文件名。任务目录本身仍是隔离边界，模板只控制目录内布局；
# 用户可通过 OUTPUT_TEMPLATE 改成 `%(uploader)s/%(title)s.%(ext)s` 等。
DEFAULT_OUTPUT_TEMPLATE = "%(title).100B [%(id)s].%(ext)s"


class OutputPathError(Exception):
    """yt-dlp 解析出的输出路径越出任务目录时抛出。"""


def _resolve_output_template(value: Optional[str] = None) -> str:
    """读取输出模板；空值/绝对路径/显式 `..` 组件一律回退默认。

    模板展开后的 `..` 无法在字符串阶段预判（`%(title)s` 可能来自站点元数据），
    运行时的 ConfinedYoutubeDL 会再按 realpath 检查一次。
    """
    raw = value if value is not None else os.environ.get("OUTPUT_TEMPLATE", "")
    raw = (raw or "").strip()
    if not raw:
        return DEFAULT_OUTPUT_TEMPLATE
    if os.path.isabs(raw) or ".." in PurePosixPath(raw).parts:
        log.warning("OUTPUT_TEMPLATE=%r 不允许绝对路径或 .. 组件，使用默认模板", raw)
        return DEFAULT_OUTPUT_TEMPLATE
    return raw


def _is_within_directory(base: Path, target: Path) -> bool:
    """target 是否在 base 内（含 base 本身），用 commonpath 避免前缀误判。"""
    try:
        real_base = os.path.realpath(str(base))
        real_target = os.path.realpath(str(target))
        return os.path.commonpath([real_base, real_target]) == real_base
    except (OSError, ValueError):
        return False


def _validate_output_path(filename: str, allowed_root: Path) -> str:
    """校验 yt-dlp 即将写入的路径；`-` 表示 stdout，不按文件路径处理。"""
    if not filename or filename == "-":
        return filename
    if not _is_within_directory(allowed_root, Path(filename)):
        raise OutputPathError(
            f"拒绝写入任务目录之外：{filename}"
        )
    return filename


def _make_confined_ydl_class(allowed_root: Path, base_cls=None):
    """生成一个在 prepare_filename 阶段校验输出路径的 YoutubeDL 子类。

    所有主文件、字幕、缩略图、章节文件都会经过 prepare_filename，因此只在这一处
    校验即可覆盖模板展开后的路径；不能只检查 OUTPUT_TEMPLATE 字符串，因为
    `%(title)s` 等站点元数据在展开前看不到 `..`。
    """
    base = base_cls or yt_dlp.YoutubeDL

    class ConfinedYoutubeDL(base):
        def prepare_filename(self, *args, **kwargs):
            filename = super().prepare_filename(*args, **kwargs)
            return _validate_output_path(filename, allowed_root)

    return ConfinedYoutubeDL


class DownloadTask:
    """单个下载任务的状态。"""

    def __init__(self, task_id: str, url: str, fmt: str,
                 preset: Optional[str] = None):
        self.id = task_id
        self.url = url
        self.format = fmt
        self.preset = preset
        self.status = "queued"          # queued / downloading / finished / failed / cancelled
        self.progress: float = 0.0      # 0 ~ 100
        self.speed: Optional[str] = None
        self.eta: Optional[str] = None
        self.stage: Optional[str] = None  # 下载结束后的后期处理阶段（合并中 / 转码中 / 后期处理中）
        self.title: Optional[str] = None
        self.filename: Optional[str] = None  # 相对下载目录的路径（含任务子目录前缀）
        self.error: Optional[str] = None
        self.created: float = time.time()
        # 结束时间：用于 CLEAR_COMPLETED_AFTER 自动回收记录；运行中为 None。
        self.ended_at: Optional[float] = None
        # 多流任务（视频轨 + 音频轨）的运行时进度；只用于展示，不写入 SQLite。
        # kind: video / audio / combined；combined 表示站点只给了一条合流。
        self.streams: Dict[str, dict] = {}
        self.current_stream: Optional[str] = None
        # 多流（视频轨 + 音频轨）是分两次下载的：已下完的流字节数累计在这里，
        # 作为跨流进度的分子；总大小只从 requested_formats 求一次，免得每帧重算
        self._stream_done: float = 0.0
        self._grand_total: Optional[float] = None
        # 上次落盘时的进度，用来做 1% 节流，避免每帧都写 SQLite
        self._persisted_progress: float = 0.0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "url": self.url,
            "format": self.format,
            "preset": self.preset,
            "status": self.status,
            "progress": round(self.progress, 1),
            "stage": self.stage,
            "speed": self.speed,
            "eta": self.eta,
            "title": self.title,
            "filename": self.filename,
            "error": self.error,
            "created": self.created,
            "ended_at": self.ended_at,
            "current_stream": self.current_stream,
            # 排队位置由 DownloadManager.snapshot 按当前队列实时计算；
            # 单独放在任务对象上只会过期，这里保留字段是为了 API 形状稳定。
            "queue_position": None,
            "streams": [
                dict(self.streams[kind])
                for kind in ("video", "audio", "combined")
                if kind in self.streams
            ],
        }


class DownloadManager:
    """管理并发下载任务，每个任务跑在独立后台线程中。

    cookie_file：可选。指向 Netscape 格式的 cookies.txt，
    若文件存在则自动附加到 yt-dlp 的 cookiefile 选项，用于登录/绕过限制。
    proxy_file：可选。指向保存代理地址的文本文件（一行 URL），
    若存在则让 yt-dlp 的出站请求走该代理，用于国内访问 YouTube 等被墙站点。
    store：可选。任务记录的持久化后端（见 app/store.py）。传入时启动即恢复历史任务。
    pot_provider_url：可选。bgutil PO Token HTTP provider 的地址；配置后交给
    yt-dlp 的 youtubepot-bgutilhttp provider，用于缓解 YouTube 的 bot 校验/403。
    output_template：可选。任务目录内的输出模板；默认保持 `标题 [id].ext`。
    """

    def __init__(self, download_dir: Path, cookie_file: Optional[str] = None,
                 proxy_file: Optional[str] = None, store: Optional[TaskStore] = None,
                 pot_provider_url: Optional[str] = None,
                 max_concurrent: Optional[int] = None,
                 output_template: Optional[str] = None,
                 clear_completed_after: Optional[int] = None,
                 delete_file_on_trashcan: Optional[bool] = None):
        self.download_dir = Path(download_dir)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.output_template = _resolve_output_template(output_template)
        self.clear_completed_after = _resolve_clear_after(clear_completed_after)
        self.delete_file_on_trashcan = _resolve_delete_file_on_trashcan(
            delete_file_on_trashcan
        )
        self.cookie_file = Path(cookie_file) if cookie_file else None
        self.proxy_file = Path(proxy_file) if proxy_file else None
        # 空字符串表示不启用 provider；去掉尾部斜杠，避免拼出 //get_pot。
        self.pot_provider_url = (pot_provider_url or "").strip().rstrip("/") or None
        self.tasks: Dict[str, DownloadTask] = {}
        self._lock = threading.Lock()
        self.max_concurrent = _resolve_max_concurrent(max_concurrent)
        self._slots = threading.BoundedSemaphore(self.max_concurrent)
        # SSE 事件唤醒：任务状态一变就递增 seq，事件循环不必忙轮询。
        self._events = threading.Condition()
        self._event_seq = 0
        self._proxy: Optional[str] = None  # 当前生效的代理地址（None = 直连）
        self._store = store
        # 正在删除的任务：remove_task 删库成功到删内存之间，persist 不能再 INSERT
        self._deleting: set = set()
        self._load_proxy()
        if self._store is not None:
            self._restore_tasks()
        # 只清理已经结束的记录，不动磁盘文件；关闭（0）时不启动线程。
        if self.clear_completed_after > 0:
            threading.Thread(
                target=self._retention_loop, name="task-retention", daemon=True
            ).start()

    # ------------------------------------------------------------------
    # 实时事件（SSE）
    # ------------------------------------------------------------------
    def _notify(self) -> None:
        """唤醒所有等待中的事件流；只递增版本号，不携带任务数据。"""
        with self._events:
            self._event_seq += 1
            self._events.notify_all()

    @property
    def event_seq(self) -> int:
        with self._events:
            return self._event_seq

    def wait_for_event(self, last_seq: int, timeout: float = 1.0) -> int:
        """等版本号变化或超时，返回当前版本号。

        SSE 生成器先取 seq 再生成快照；如果快照生成期间状态又变了，wait 会
        立刻返回，不会漏掉这次变化。
        """
        with self._events:
            if self._event_seq == last_seq:
                self._events.wait(timeout)
            return self._event_seq

    # ------------------------------------------------------------------
    # Cookie 支持
    # ------------------------------------------------------------------
    def cookie_ready(self) -> bool:
        """是否存在可用的 Cookie 文件。"""
        return self.cookie_file is not None and self.cookie_file.is_file()

    def save_cookie(self, data: bytes) -> None:
        """保存 Cookie 文件内容（供后端上传接口调用），并收紧文件权限。

        采用「临时文件 + 原子替换」写入，避免并发下载读取到写了一半的 cookie；
        临时文件名由 mkstemp 唯一生成，并发上传不会互相覆盖同一个 .tmp。
        """
        if self.cookie_file is None:
            raise ValueError("未配置 COOKIE_FILE，无法保存 Cookie")
        self._atomic_write(self.cookie_file, data, binary=True)

    def _atomic_write(self, path: Path, data, *, binary: bool) -> None:
        """写入同目录临时文件后原子替换；失败时清理临时文件。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
        tmp = Path(tmp_name)
        try:
            if binary:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
            else:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(data)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def remove_cookie(self) -> None:
        """删除已保存的 Cookie 文件。"""
        if self.cookie_file is not None and self.cookie_file.exists():
            self.cookie_file.unlink()

    def cookie_info(self) -> dict:
        """返回 Cookie 状态信息，包含条数与过期提醒。

        Cookie 值只在下载时交给 yt-dlp，接口和前端都不需要读取；这里只统计
        expires 字段，避免把登录凭证通过 /api/cookies/status 回传。
        """
        if not self.cookie_ready():
            return {"active": False}
        try:
            text = self.cookie_file.read_text(encoding="utf-8", errors="replace")
            readable = True
        except OSError:
            text = ""
            readable = False

        meta = parse_cookie_metadata(text)
        return {
            "active": True,
            "name": self.cookie_file.name,
            "updated": int(self.cookie_file.stat().st_mtime),
            "size": self.cookie_file.stat().st_size,
            "readable": readable,
            **meta,
        }

    def _pot_extractor_args(self) -> Optional[dict]:
        """返回 bgutil HTTP provider 的 yt-dlp extractor_args；未配置时返回 None。"""
        if not self.pot_provider_url:
            return None
        return {
            "youtubepot-bgutilhttp": {
                "base_url": [self.pot_provider_url],
            }
        }

    # ------------------------------------------------------------------
    # 代理支持
    # ------------------------------------------------------------------
    @property
    def proxy(self) -> Optional[str]:
        """当前生效的代理地址（None 表示直连）。读时加锁，避免与保存操作竞争。"""
        with self._lock:
            return self._proxy

    def proxy_status(self) -> dict:
        """返回代理状态，供前端展示。

        只返回主机/端口等展示信息；userinfo 用 *** 替换，避免接口把代理密码
        原样回传给浏览器。需要修改凭证时，前端应要求重新输入完整地址。
        """
        proxy = self.proxy
        if not proxy:
            return {"active": False, "url": None, "has_credentials": False}
        display_url, has_credentials = mask_proxy_url(proxy)
        return {
            "active": True,
            "url": display_url,
            "has_credentials": has_credentials,
        }

    def save_proxy(self, url: str) -> str:
        """保存代理地址并立即生效，返回规范化后的地址。

        与 save_cookie 同策略：先校验再「临时文件 + 原子替换」写入，
        避免并发下载读到写了一半的内容；代理常含账号密码，权限收为 0600。
        """
        if self.proxy_file is None:
            raise ValueError("未配置 PROXY_FILE，无法保存代理")
        proxy = normalize_proxy(url)  # 非法地址在落盘前就拒绝
        # 写文件与更新内存必须在同一临界区：否则两个并发保存可能一个写盘
        # 成功、另一个更新内存成功，重启后代理会从当前值“变”成另一个值。
        with self._lock:
            self._atomic_write(self.proxy_file, proxy + "\n", binary=False)
            self._proxy = proxy  # 立即对后续任务生效，无需重启容器
        return proxy

    def remove_proxy(self) -> None:
        """删除已保存的代理配置并恢复直连。"""
        with self._lock:
            if self.proxy_file is not None and self.proxy_file.exists():
                self.proxy_file.unlink()
            self._proxy = None

    def _load_proxy(self) -> None:
        """启动时从磁盘恢复代理配置（容器重启后依然生效）。"""
        if self.proxy_file is None or not self.proxy_file.is_file():
            return
        try:
            raw = self.proxy_file.read_text(encoding="utf-8").strip()
        except OSError:
            return  # 文件不可读时按未配置处理，不阻塞服务启动
        if not raw:
            return
        try:
            self._proxy = normalize_proxy(raw)
        except ValueError:
            self._proxy = None  # 手工改坏的文件忽略掉，视为未配置

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def submit(self, url: str, fmt: str, preset: Optional[str] = None) -> DownloadTask:
        if preset:
            if preset not in load_ytdl_presets():
                raise ValueError("附加选项不存在")
        task = DownloadTask(uuid.uuid4().hex[:8], url, fmt, preset=preset)
        with self._lock:
            if not self._trim_tasks():
                raise QueueFullError(
                    f"任务队列已满（上限 {MAX_TASKS} 条），请先清理已结束任务"
                )
            self.tasks[task.id] = task
        self.persist(task)
        threading.Thread(target=self._run, args=(task,), daemon=True).start()
        self._notify()
        return task

    def snapshot(self, limit: Optional[int] = None) -> List[dict]:
        """返回所有任务的可序列化快照（按创建时间倒序）。limit 可限制返回条数。

        `queue_position` 不是任务对象上的静态字段：排队位会随着前面的任务开始/
        取消而变化，必须在一次快照里按当前队列统一算，否则前端看到的是过期位置。
        """
        with self._lock:
            queued = sorted(
                (t for t in self.tasks.values() if t.status == "queued"),
                key=lambda t: (t.created, t.id),
            )
            positions = {task.id: index + 1 for index, task in enumerate(queued)}
            items = []
            for task in self.tasks.values():
                data = task.to_dict()
                data["queue_position"] = positions.get(task.id)
                items.append(data)
        items.sort(key=lambda d: d["created"], reverse=True)
        if limit is not None:
            items = items[:limit]
        return items

    def get(self, task_id: str) -> Optional[DownloadTask]:
        with self._lock:
            return self.tasks.get(task_id)

    def read_task_log(self, task_id: str, max_lines: int = 200) -> tuple:
        """读取任务目录里的 yt-dlp.log 末尾，返回 (文本, 是否截断)。

        只允许通过任务 ID 取日志，不接受任意路径，避免把接口变成文件读取器。
        """
        with self._lock:
            task = self.tasks.get(task_id)
        if task is None:
            raise KeyError(task_id)
        path = self.download_dir / task_id / LOG_NAME
        if not path.is_file():
            return "", False
        return read_log_tail(path, max_lines=max_lines)

    def reproduce_command(self, task: DownloadTask) -> str:
        """生成一条能在容器里复现该任务的 yt-dlp 命令。

        只拼装固定参数，不对 URL/表单做 shell 执行；shlex.quote 保证复制到
        shell 时不会被 URL 里的空格、& 或引号改变语义。代理用读取文件的
        形式，避免把代理密码直接写进前端/日志。
        """
        opts = FORMATS.get(task.format, {}).get("options", {})
        args = ["yt-dlp", "-v", "--no-playlist"]
        args.extend([
            "-o",
            shlex.quote(str(self.download_dir / task.id / self.output_template)),
        ])
        fmt = opts.get("format")
        if fmt:
            args.extend(["-f", shlex.quote(str(fmt))])
        merge = opts.get("merge_output_format")
        if merge:
            args.extend(["--merge-output-format", shlex.quote(str(merge))])

        for pp in opts.get("postprocessors") or []:
            if not isinstance(pp, dict) or pp.get("key") != "FFmpegExtractAudio":
                continue
            args.extend(["--extract-audio"])
            codec = pp.get("preferredcodec")
            if codec:
                args.extend(["--audio-format", shlex.quote(str(codec))])
            quality = pp.get("preferredquality")
            if quality:
                # yt-dlp 的 --audio-quality 接受 0-10 或带 K 的码率。
                args.extend(["--audio-quality", shlex.quote(f"{quality}K")])

        if self.cookie_ready():
            args.extend(["--cookies", shlex.quote(str(self.cookie_file))])
        if self.proxy_file is not None and self.proxy_file.is_file():
            # 双引号包裹命令替换：运行时读文件，不在界面里展开代理密码。
            args.extend(["--proxy", f'"$(cat {shlex.quote(str(self.proxy_file))})"'])
        if self.pot_provider_url:
            args.extend([
                "--extractor-args",
                shlex.quote(f"youtubepot-bgutilhttp:base_url={self.pot_provider_url}"),
            ])

        args.append(shlex.quote(task.url))
        return " ".join(args)

    def diagnostics(self, task_id: str, max_lines: int = 200) -> dict:
        """失败任务诊断数据：日志末尾 + 可复制的复现命令。"""
        with self._lock:
            task = self.tasks.get(task_id)
        if task is None:
            raise KeyError(task_id)
        log_text, truncated = self.read_task_log(task_id, max_lines=max_lines)
        return {
            "id": task_id,
            "log": log_text,
            "log_available": bool(log_text),
            "log_truncated": truncated,
            "preset": task.preset,
            "reproduce_command": self.reproduce_command(task),
        }

    def count(self) -> int:
        """当前内存中的任务总数（含已结束任务）。"""
        with self._lock:
            return len(self.tasks)

    def count_ended(self) -> int:
        """已结束的任务数（全量）。

        snapshot() 会被 limit 截断，前端拿它统计「有没有可清理的任务」时
        会漏掉列表之外的那些，所以单独提供一个不受 limit 影响的计数。
        """
        with self._lock:
            return sum(1 for t in self.tasks.values() if t.status in ENDED_STATES)

    def cancel(self, task_id: str) -> DownloadTask:
        """在锁内把任务迁移到 cancelled，避免和下载线程的终态写入互相覆盖。

        KeyError：任务不存在；ValueError：任务已经结束，不能再取消。
        """
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            if task.status in ENDED_STATES:
                raise ValueError("任务已结束，无法取消")
            task.status = "cancelled"
            task.stage = None
            task.speed = None
            task.eta = None
            task.ended_at = time.time()
        self.persist(task)
        self._notify()
        return task

    # ------------------------------------------------------------------
    # 任务持久化
    # ------------------------------------------------------------------
    def persist(self, task: DownloadTask) -> None:
        """把任务当前状态写盘；任务已被删除或没配置 store 时什么也不做。

        删除与落盘通过 _deleting 墓碑串行：remove_task 先在锁内登记墓碑，再
        删库、删内存；后台线程随后带着终态调用 persist 时，墓碑会让它直接返回。
        只检查 self.tasks 里“对象是否还在”不够，因为删库成功到删内存之间
        存在一个窗口，晚到的 INSERT 会让任务在重启后“复活”。

        SQLite 写入不放在 _lock 内：先在锁内复制一份字段快照，释放锁后再写；
        写完再检查一次删除状态，如果期间任务被删，立即补一次 DELETE。
        这样慢盘/锁库时不会阻塞 snapshot()、cancel() 等状态读取。
        """
        if self._store is None:
            return
        with self._lock:
            if task.id in self._deleting or self.tasks.get(task.id) is not task:
                return
            values = self._store.task_values(task)
        try:
            self._store.save_values(values)
        finally:
            with self._lock:
                if task.id in self._deleting or self.tasks.get(task.id) is not task:
                    # 快照到落库之间任务被删：把晚到的 INSERT 撤掉，避免重启复活。
                    self._store.delete(task.id)

    def _restore_tasks(self) -> None:
        """启动时恢复任务记录。

        未完成（queued / downloading）的任务在进程重启后不可能继续跑，统一标成
        failed 并写明原因；它们的 .part 留在原目录，用户点「重试」时
        _adopt_partial 会把这个任务当捐赠者，把残片接管到新任务目录接着下。
        """
        rows = self._store.load()
        if len(rows) > MAX_TASKS:
            # 与内存上限保持一致：尾部留最新 MAX_TASKS 条，其余连同记录一起清掉。
            # 删库失败时不能只截断内存 rows：必须把没删掉的旧行继续留在内存里，
            # 否则界面看不到、DB 里还在，下次启动又会冒出来。
            old_rows = rows[:-MAX_TASKS]
            deleted_ids = set()
            trim_failed = False
            for row in old_rows:
                if not self._store.delete(row["id"]):
                    trim_failed = True
                    break
                deleted_ids.add(row["id"])
            if trim_failed:
                rows = [row for row in rows if row["id"] not in deleted_ids]
                log.warning(
                    "任务库启动裁剪未完成：%d 条旧记录仍保留在库中",
                    len(rows) - MAX_TASKS,
                )
            else:
                rows = rows[-MAX_TASKS:]

        restored = []
        for row in rows:
            task = DownloadTask(
                row["id"], row["url"], row["format"],
                preset=row["preset"] if "preset" in row.keys() else None,
            )
            task.status = row["status"]
            task.progress = float(row["progress"] or 0.0)
            task.stage = row["stage"]
            task.title = row["title"]
            task.filename = row["filename"]
            task.error = row["error"]
            task.created = float(row["created"] or time.time())
            task.ended_at = (
                float(row["ended_at"]) if "ended_at" in row.keys() and row["ended_at"]
                else None
            )
            task._persisted_progress = task.progress
            if task.status in ("queued", "downloading"):
                task.status = "failed"
                task.stage = None
                task.speed = None
                task.eta = None
                # 与运行时失败保持一致：失败任务的进度归零，界面不会出现
                # 「失败 + 87%」这种自相矛盾的状态。已下载的残片仍在任务目录，
                # 点「重试」时 _adopt_partial 会按 .part 大小接管，不依赖这个数值。
                task.progress = 0.0
                task._persisted_progress = 0.0
                task.error = RESTART_ERROR
                self._store.save(task)
            restored.append(task)

        with self._lock:
            for task in restored:
                self.tasks[task.id] = task

    # ------------------------------------------------------------------
    # 结束任务保留策略
    # ------------------------------------------------------------------
    def _retention_loop(self) -> None:
        """后台按 CLEAR_COMPLETED_AFTER 定期清理结束记录；只删记录，不删文件。"""
        interval = max(5, min(60, self.clear_completed_after // 4 or 1))
        while True:
            time.sleep(interval)
            try:
                self.cleanup_expired()
            except Exception:  # 清理失败不能影响下载线程
                log.exception("自动清理结束任务记录失败")

    def cleanup_expired(self, now: Optional[float] = None,
                        seconds: Optional[int] = None) -> int:
        """删除超过保留期的结束任务记录，返回删除数量；磁盘文件保留。"""
        retention = self.clear_completed_after if seconds is None else seconds
        if retention <= 0:
            return 0
        current = time.time() if now is None else now
        threshold = current - retention
        with self._lock:
            expired = [
                task_id for task_id, task in self.tasks.items()
                if task.status in ENDED_STATES
                and (task.ended_at or task.created) <= threshold
            ]

        removed = 0
        for task_id in expired:
            try:
                # 自动回收只删记录：已下载视频和失败日志都保留，交给用户手动处理。
                self.remove_task(task_id, delete_files=False)
                removed += 1
            except KeyError:
                continue
            except ValueError as exc:
                log.warning("自动清理任务 %s 失败：%s", task_id, exc)
                break
        return removed

    # ------------------------------------------------------------------
    # 任务删除（只处理已结束的任务，避免与后台线程争抢同一目录）
    # ------------------------------------------------------------------
    def _delete_record(self, task_id: str) -> bool:
        """删除 SQLite 行；store 未配置时视为无需删库。

        降级模式下 TaskStore.delete 会写删除墓碑，因此这里不能因为
        store.available 为 False 就直接返回 True：那会只删内存、留下 DB 行，
        重启后任务又复活。墓碑也写不进去时才返回 False。
        """
        if self._store is None:
            return True
        return self._store.delete(task_id)

    def remove_task(self, task_id: str,
                    delete_files: Optional[bool] = None) -> dict:
        """删除一个已结束的任务记录，返回 {"id", "removed_files"}。

        delete_files 为 None 时使用 DELETE_FILE_ON_TRASHCAN 策略；默认 false，
        只删记录、保留任务目录。自动回收固定传 false，避免误删视频。

        任务不存在抛 KeyError；仍在排队/下载中抛 ValueError，调用方应提示先取消。
        """
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            if task.status not in ENDED_STATES:
                raise ValueError("任务尚未结束，请先取消")
            self._deleting.add(task_id)

        try:
            # 先删库/写墓碑、再删内存：两者都失败时任务仍留在列表里，不会出现
            # 「界面已删、重启后又复活」的状态；TaskStore.delete 失败返回 False。
            if self._store is not None and not self._store.delete(task_id):
                raise ValueError("任务库当前不可用，任务未删除，请稍后重试")

            with self._lock:
                if self.tasks.get(task_id) is task:
                    del self.tasks[task_id]
        finally:
            with self._lock:
                self._deleting.discard(task_id)

        # 目录清理放在锁外：rmtree 可能较慢，不该阻塞其他任务的状态读取。
        # 这里只是「尽力删除」：取消后后台线程要等下一次 progress hook 才退出，
        # 两边可能同时动这个目录。rmtree 都带 ignore_errors 所以不会抛。
        # 与失败日志落盘的竞态由 _report_failure 兜底：它在落盘前后各查一次
        # 任务是否还在，必要时把刚写回的目录再删掉。
        discard = (self.delete_file_on_trashcan
                   if delete_files is None else bool(delete_files))
        if discard:
            shutil.rmtree(self.download_dir / task_id, ignore_errors=True)
        self._notify()
        return {"id": task_id, "removed_files": discard}

    def remove_finished(self, delete_files: Optional[bool] = None) -> int:
        """清理所有已结束的任务记录，返回删除数量；进行中的任务不受影响。"""
        with self._lock:
            ended = [
                (tid, t.status)
                for tid, t in self.tasks.items()
                if t.status in ENDED_STATES
            ]
            self._deleting.update(tid for tid, _ in ended)

        removed = []
        try:
            if self._store is None:
                removed = ended
            else:
                for tid, status in ended:
                    if not self._store.delete(tid):
                        break  # 库和墓碑都不可用：已经删掉的部分保留，其余留在列表里
                    removed.append((tid, status))

            with self._lock:
                for tid, _ in removed:
                    self.tasks.pop(tid, None)
        finally:
            with self._lock:
                self._deleting.difference_update(tid for tid, _ in ended)

        discard = (self.delete_file_on_trashcan
                   if delete_files is None else bool(delete_files))
        if discard:
            for tid, _status in removed:
                shutil.rmtree(self.download_dir / tid, ignore_errors=True)
        self._notify()
        return len(removed)

    # ------------------------------------------------------------------
    # 内部执行
    # ------------------------------------------------------------------
    def _run(self, task: DownloadTask) -> None:
        # 用信号量限制最大并发；排队任务在此等待空闲并发位
        self._slots.acquire()
        try:
            # 排队期间被取消/清理：acquire 到后直接返回，避免孤儿下载
            with self._lock:
                if self.tasks.get(task.id) is not task or task.status != "queued":
                    return
            self._download(task)
        finally:
            self._slots.release()

    def _begin_download(self, task: DownloadTask) -> bool:
        """在锁内把任务从 queued 迁移到 downloading；已取消/已删除则返回 False。"""
        with self._lock:
            if self.tasks.get(task.id) is not task or task.status != "queued":
                return False
            task.status = "downloading"
            task.stage = None
            task.speed = None
            task.eta = None
            task.current_stream = None
        self.persist(task)
        self._notify()
        return True

    def _finish(self, task: DownloadTask, title: Optional[str],
                filename: Optional[str]) -> bool:
        """在锁内检查取消后再标记 finished，避免完成状态覆盖取消。"""
        with self._lock:
            if self.tasks.get(task.id) is not task or task.status == "cancelled":
                return False
            task.title = title
            task.filename = filename
            task.status = "finished"
            task.progress = 100.0
            task.ended_at = time.time()
            task.stage = None
            task.speed = None
            task.eta = None
            task.current_stream = None
        self.persist(task)
        self._notify()
        return True

    def _fail(self, task: DownloadTask, error: str) -> bool:
        """在锁内检查取消后再标记失败；任务已取消时返回 False。"""
        with self._lock:
            if self.tasks.get(task.id) is not task or task.status == "cancelled":
                return False
            task.status = "failed"
            task.stage = None
            task.speed = None
            task.eta = None
            task.progress = 0.0
            task.current_stream = None
            task.error = error
            task.ended_at = time.time()
        self.persist(task)
        self._notify()
        return True

    def _cleanup_cancelled(self, task: DownloadTask, task_dir: Path) -> None:
        """把已取消任务落盘并清理目录；任务已被删除时不要重新建记录。"""
        with self._lock:
            if self.tasks.get(task.id) is not task:
                return
            task.status = "cancelled"
            task.stage = None
            task.speed = None
            task.eta = None
            task.progress = 0.0
            task.current_stream = None
            task.ended_at = time.time()
        self.persist(task)
        shutil.rmtree(task_dir, ignore_errors=True)
        self._notify()

    def _is_cancelled(self, task: DownloadTask) -> bool:
        with self._lock:
            return task.status == "cancelled"

    def _download(self, task: DownloadTask) -> None:
        task_dir = self.download_dir / task.id
        # 先占住 queued -> downloading；如果排队期间已经取消，连目录都不建
        try:
            started = self._begin_download(task)
        except Exception as exc:  # noqa: BLE001 - 持久化异常不能把任务线程直接打死
            self._fail(task, f"任务初始化失败：{exc}")
            return
        if not started:
            return
        task_logger = TaskLogger()
        try:
            # 每个任务写入自己的子目录，产物互不干扰
            task_dir.mkdir(parents=True, exist_ok=True)
            if self._is_cancelled(task):
                self._cleanup_cancelled(task, task_dir)
                return
            # 重新提交同一链接时，把上次失败留下的临时文件接管过来，避免从头再下一遍
            adopted = self._adopt_partial(task, task_dir)
            if self._is_cancelled(task):
                self._cleanup_cancelled(task, task_dir)
                return
            if adopted:
                task_logger.info(f"[webui] 接管上次未完成的分片：{adopted}，从断点续传")
            opts = {
                # 任务目录仍是隔离边界；OUTPUT_TEMPLATE 只控制目录内布局。
                # 绝对路径由 outtmpl 的 task_dir 前缀负责，模板本身禁止绝对路径。
                "outtmpl": str(task_dir / self.output_template),
                # 把临时文件也放回任务目录，避免默认落在进程 cwd 或下载根目录，
                # 既方便失败清理，也不会和别的任务抢临时文件名。
                "paths": {"home": str(task_dir), "temp": str(task_dir)},
                "noplaylist": True,          # 只下载单个视频，不展开播放列表
                "noprogress": True,
                # 网络容错：Python API 里 retries 缺省为 0（CLI 的默认 10 是命令行层给的），
                # 等于「断一次就整体放弃」。http 下载器重试时会从 .part 的字节数发 Range 续传，
                # 所以大文件经代理下载被中途掐断时，有重试才不会白下一遍。
                "retries": 20,               # 单文件（含续传）重试次数
                "fragment_retries": 20,      # HLS/DASH 分片重试次数
                "socket_timeout": 30,        # 单次 socket 读超时（秒），默认 20
                # 重试间隔：又是「CLI 有、API 没有」的默认值——RetryManager 只在
                # retry_sleep_functions 里拿到可调用对象时才 sleep，缺省是 None，
                # 于是 20 次重试会在几百毫秒内连着重连一遍。对服务端来说这是刷流量，
                # 很容易从「连接被掐」升级成 403；在 Clash 的连接面板里就是
                # 「连上—断开—立刻再连」刷屏。这里给指数退避（1,2,4,…,30 秒封顶）。
                "retry_sleep_functions": {
                    "http": lambda n: min(2 ** n, 30),
                    "fragment": lambda n: min(2 ** n, 30),
                },
                # 大文件分块下载：每块结束主动换一条连接，单次断流最多重下这一块。
                # 512M 对 20GB 约 38 次请求，既不会把连接拆得过碎，也不会一次丢掉几十 GB。
                "http_chunk_size": HTTP_CHUNK_SIZE,
                # verbose + 自定义 logger：把 debug 级输出交给 TaskLogger。
                # 这里刻意不设 quiet / no_warnings —— 它们会把错误原因静音，
                # 像偶发 403 这类问题就完全无从排查。
                "verbose": True,
                "logger": task_logger,
                "progress_hooks": [lambda d: self._hook(d, task)],
                # 后期阶段（转码/合并）也会回调，保证取消在 postprocessing 也能生效
                "postprocessor_hooks": [lambda d: self._hook(d, task)],
            }

            # 全局选项是运维者配置，先合并；命名预设是本次任务额外选择的，
            # 再叠加一次。两者都不能覆盖固定选项里的内部键。
            opts = merge_ytdl_options(opts, load_ytdl_options())
            if task.preset:
                presets = load_ytdl_presets()
                preset = presets.get(task.preset)
                if preset is None:
                    raise ValueError(f"附加选项不存在：{task.preset}")
                opts = merge_ytdl_options(opts, preset["options"])

            # 格式预设最后应用：它的 format / merge_output_format 必须选中，
            # postprocessors（如 FFmpegExtractAudio）追加到已有列表末尾。
            specific = FORMATS[task.format]["options"]
            for key, value in specific.items():
                if key == "postprocessors":
                    opts.setdefault("postprocessors", []).extend(value)
                else:
                    opts[key] = value

            # 若已导入 Cookie，则附加 cookiefile（用于登录站点/绕过限制）
            if self.cookie_ready():
                opts["cookiefile"] = str(self.cookie_file)

            # PO Token provider 的地址由环境变量提供；未配置时不覆盖插件自身的
            # 默认 127.0.0.1:4416（裸 docker run 没 sidecar 时插件会记录一条
            # provider 不可用日志，但普通下载仍可继续）。
            pot_args = self._pot_extractor_args()
            if pot_args:
                opts["extractor_args"] = pot_args

            # 若已配置代理，则让 yt-dlp 的所有出站请求走代理（国内访问 YouTube 必需）
            proxy = self.proxy
            if proxy:
                opts["proxy"] = proxy

            ydl_class = _make_confined_ydl_class(task_dir)
            with ydl_class(opts) as ydl:
                info = ydl.extract_info(task.url, download=True)
            title = (info or {}).get("title")
            filename = self._task_output(task_dir)
            if not filename:
                # yt-dlp 返回成功但目录里没有成品（例如只写了被过滤的中间文件，
                # 或目录被外部清空）不能显示成“已完成但没有下载链接”。
                if not self._fail(task, "下载结束但未找到输出文件"):
                    self._cleanup_cancelled(task, task_dir)
                return
            if not self._finish(task, title, filename):
                self._cleanup_cancelled(task, task_dir)
        except DownloadCancelled:
            # 用户主动取消：清空进度，标记已取消，并清理任务目录（含 .part 残留）
            self._cleanup_cancelled(task, task_dir)
        except Exception as exc:  # noqa: BLE001 - 需要把任意下载异常反馈给前端
            # 取消与异常可能同时到达：取消优先，不能把已取消任务改回 failed
            if self._is_cancelled(task):
                self._cleanup_cancelled(task, task_dir)
                return
            error = self._report_failure(task, task_dir, task_logger, exc)
            if not self._fail(task, error):
                self._cleanup_cancelled(task, task_dir)
            # 失败：仅清理空目录（保留可能的中间文件与日志供排查/重试）
            try:
                if not any(task_dir.iterdir()):
                    task_dir.rmdir()
            except OSError:
                pass

    def _adopt_partial(self, task: DownloadTask, task_dir: Path) -> Optional[str]:
        """把同一链接的历史任务留下的临时文件搬进本次任务目录，实现跨任务续传。

        为什么需要它：任务目录按 task_id 隔离（删除策略与并发隔离都依赖这一点），
        于是「失败后重新提交」天然落在新目录里——上次下了 90% 的 .part 留在旧目录，
        yt-dlp 在新目录里从 0 开始，20GB 的视频等于白下一遍。

        做法是开跑前用 os.replace 把残片改名搬过来：
        - rename 在同一文件系统内是原子的，同一个 .part 只会被一个任务拿到，
          并发提交同一链接不会出现两个线程写同一个文件；
        - 目标目录已有同名文件时跳过，不覆盖；
        - 只从一个捐赠者搬一整套残片，避免把不同下载尝试的 .part/.ytdl 拼在一起；
        - 搬走后旧目录只剩日志，删除历史任务不会误删正在续传的数据。

        只从已结束（failed / cancelled / finished）且**格式相同**的任务里取：不同分辨率的
        预设共用同一个 outtmpl，残片同名但字节内容不同，混着接管会拼出损坏的视频。
        正在下载的任务是活动写者，它的 .part 不能动。按捐赠者的总残片大小选一份，
        不跨捐赠者混拼。返回给日志用的一句话摘要，没接管到任何东西时返回 None。
        """
        candidates = []
        with self._lock:
            donors = [
                t.id for t in self.tasks.values()
                if t.id != task.id and t.url == task.url
                and t.format == task.format
                and t.status in ENDED_STATES
            ]
        for donor_id in donors:
            donor_dir = self.download_dir / donor_id
            if not donor_dir.is_dir():
                continue
            try:
                parts = list(donor_dir.iterdir())
            except OSError:
                # 用户可能正好删除了捐赠者目录；这不是新任务失败的理由，
                # 当作没接管到，本次从头下载即可。
                continue
            donor_parts = []
            for part in parts:
                # HLS/DASH 的 `.part-FragN` 和 yt-dlp 的 `.ytdl` 也是续传所需，
                # 不能只 glob("*.part")；成品文件与日志/图片不在这里搬。
                if not part.is_file():
                    continue
                if not (
                    part.name.endswith((".part", ".ytdl"))
                    or _PART_FRAG_RE.search(part.name)
                ):
                    continue
                try:
                    size = part.stat().st_size
                except OSError:
                    continue
                if size > 0:
                    donor_parts.append((size, part))
            if donor_parts:
                candidates.append((sum(size for size, _ in donor_parts), donor_parts))

        if not candidates:
            return None
        # 选总残片最大的捐赠者，整套搬过来；不要按单个文件名跨 donor 取最大。
        _, donor_parts = max(candidates, key=lambda item: item[0])

        moved_count, moved_bytes, seen = 0, 0, set()
        for size, part in donor_parts:
            if part.name in seen:
                continue
            seen.add(part.name)
            dst = task_dir / part.name
            if dst.exists():
                continue
            try:
                os.replace(part, dst)
            except OSError:
                continue  # 跨设备/权限问题：当作没接管，本次从头下载
            moved_count += 1
            moved_bytes += size

        if not moved_count:
            return None
        return f"{moved_count} 个分片，共 {moved_bytes / 1024 / 1024:.1f} MiB"

    def _is_live(self, task_id: str) -> bool:
        """任务记录是否还在，用于判断失败处理途中是否被用户删除。"""
        with self._lock:
            return task_id in self.tasks

    def _report_failure(self, task: DownloadTask, task_dir: Path,
                        task_logger: TaskLogger, exc: Exception) -> str:
        """留下失败现场：日志落盘 + 打印到容器日志 + 返回给前端的单行摘要。

        间歇性故障（例如偶发 403）无法预先复现，只能在失败当时把证据留住：
        否则下次依然只看到一句 "HTTP Error 403"，排查只能靠手动绕开 WebUI 跑命令。

        与 remove_task 的并发（两次检查缺一不可）：
        - 落盘前查一次：任务已删就不写。write() 会 mkdir 父目录，会把刚被
          rmtree 的目录重新建出来。
        - 落盘后再查一次：这中间 remove_task 可能刚好删完记录、清完目录，
          此时必须把刚写的日志目录回收，否则留下没有任务记录的孤儿目录。
        """
        log_path = task_dir / LOG_NAME
        log_rel: Optional[str] = None
        lines = task_logger.redacted_lines()

        if lines and self._is_live(task.id):
            try:
                task_logger.write(log_path)
                log_rel = f"{task.id}/{LOG_NAME}"
            except OSError:
                pass  # 落盘失败（磁盘满/目录被删）不能影响任务状态，摘要仍会给

            if log_rel and not self._is_live(task.id):
                # 写盘期间任务被删：目录连同刚落盘的日志一起回收
                shutil.rmtree(task_dir, ignore_errors=True)
                log_rel = None

            if log_rel:
                # 同时打印到 stderr，这样 docker logs 就能直接看到失败原因
                tail = lines[-LOG_TAIL_LINES:]
                print(f"[download] 任务 {task.id} 失败，yt-dlp 日志末 {len(tail)} 行：",
                      file=sys.stderr)
                print("\n".join(tail), file=sys.stderr)

        # 前端把 error 渲染在单个 <p> 里，\n 会折叠成空格，所以只给一行摘要。
        # 统一走 redact：即使 yt-dlp 抛出的异常里带 user:password，也不能进前端/任务库。
        summary = redact(task_logger.error_summary() or str(exc))[:400]
        return f"{summary}｜完整日志：{log_rel}" if log_rel else summary

    # ------------------------------------------------------------------
    # 多流轨道状态
    # ------------------------------------------------------------------
    @staticmethod
    def _stream_kind(info: dict) -> tuple:
        """从当前流的 vcodec / acodec 判断它是视频轨、音频轨还是合流。

        yt-dlp 给 `bestvideo+bestaudio` 会分两次调用下载器，每次 progress_hook
        的 info_dict 只描述当前这一条流。`none` 是 yt-dlp 表示“该字段不存在”的
        惯用值，不能当成有效编码。
        """
        if not isinstance(info, dict):
            return "combined", "单文件"
        vcodec = str(info.get("vcodec") or "").strip().lower()
        acodec = str(info.get("acodec") or "").strip().lower()
        has_video = bool(vcodec) and vcodec != "none"
        has_audio = bool(acodec) and acodec != "none"
        if has_video and not has_audio:
            return "video", "视频轨"
        if has_audio and not has_video:
            return "audio", "音频轨"
        return "combined", "单文件"

    @staticmethod
    def _track_state(task: DownloadTask, kind: str, label: str) -> dict:
        """取出或创建一条轨的运行时状态。"""
        entry = task.streams.get(kind)
        if entry is None:
            entry = {
                "kind": kind,
                "label": label,
                "progress": 0.0,
                "status": "pending",
                "speed": None,
                "eta": None,
            }
            task.streams[kind] = entry
        else:
            entry["label"] = label
        return entry

    def _seed_streams(self, task: DownloadTask, info: dict) -> None:
        """如果 info_dict 带 requested_formats，先把两条轨建成 pending。

        这样视频轨还在下载时，界面就能先看到“音频轨等待中”，而不是等音频
        真正开始才有第二条状态。
        """
        fmts = info.get("requested_formats") if isinstance(info, dict) else None
        if not isinstance(fmts, list):
            return
        for fmt in fmts:
            if not isinstance(fmt, dict):
                continue
            kind, label = self._stream_kind(fmt)
            self._track_state(task, kind, label)

    @staticmethod
    def _stream_progress(data: dict) -> float:
        """当前一条流的百分比；没有总大小时返回 0，不拿全局进度冒充单轨进度。"""
        downloaded = float(data.get("downloaded_bytes") or 0)
        total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
        if not total:
            return 0.0
        return min(downloaded / float(total) * 100.0, 100.0)

    def _hook(self, data: dict, task: DownloadTask) -> None:
        # 取消信号：一旦任务被标记为取消，立即终止 yt-dlp 下载。
        # 状态由 cancel() 在锁内写入，这里统一走 _is_cancelled()，避免跨线程裸读。
        if self._is_cancelled(task):
            raise DownloadCancelled()
        # progress / postprocessor 回调结构不同，用 .get 防御缺键
        status = data.get("status")
        info = data.get("info_dict") or {}
        self._seed_streams(task, info)
        if status == "downloading":
            done, total = self._progress_totals(data, task)
            if total:
                task.progress = min(done / total * 100.0, 100.0)
            speed = data.get("_speed_str") or data.get("speed_str")
            eta = data.get("_eta_str") or data.get("eta_str")
            task.speed = speed
            task.eta = eta

            # 当前流单独记账，前端才能显示“视频轨 xx% / 音频轨 xx%”
            kind, label = self._stream_kind(info)
            track = self._track_state(task, kind, label)
            track["progress"] = round(self._stream_progress(data), 1)
            track["status"] = "downloading"
            track["speed"] = speed
            track["eta"] = eta
            task.current_stream = kind

            # 每 1% 落一次盘：重启后至少能恢复到最近的整数进度，又不至于每帧写库
            if task.progress - task._persisted_progress >= 1.0:
                task._persisted_progress = task.progress
                self.persist(task)
        elif status == "finished":
            # 有两类 finished：某一路流下载完成（带 downloaded_bytes），
            # 以及后期处理结束（不带）。前者要把字节数记账，后者只是清阶段提示
            if data.get("downloaded_bytes") is not None:
                kind, label = self._stream_kind(info)
                # 有些站点/版本在 finished 回调里只给简化 info_dict；此时用
                # 当前正在下的那条轨兜底，避免把已完成的视频轨记成合流。
                if kind == "combined" and task.current_stream in ("video", "audio"):
                    kind = task.current_stream
                    label = "视频轨" if kind == "video" else "音频轨"
                track = self._track_state(task, kind, label)
                track["progress"] = 100.0
                track["status"] = "finished"
                track["speed"] = None
                track["eta"] = None
                task.current_stream = None
                task._stream_done += float(data["downloaded_bytes"] or 0)
                task.stage = None
            else:
                task.stage = None
                task.current_stream = None
            task.speed = None
            task.eta = None
            self.persist(task)
        elif status == "started":
            # postprocessor 钩子带 postprocessor 名称，按类型给出更精确的阶段。
            # 它的意义是让前端知道「下载已结束、正在后期处理」，而不是卡在 100%。
            postprocessor = data.get("postprocessor")
            task.stage = POSTPROCESSOR_STAGE_LABELS.get(
                postprocessor, POSTPROCESSOR_STAGE_FALLBACK
            )
            task.current_stream = None
            task.speed = None
            task.eta = None
            self.persist(task)
        self._notify()

    @staticmethod
    def _progress_totals(data: dict, task: DownloadTask) -> tuple:
        """返回 (已下载字节, 总字节)。

        `best` 这类档位会选中「视频轨 + 音频轨」，yt-dlp 在 process_info 里对每个流
        各调一次下载器，因此每次回调看到的 total_bytes 都只是当前流的大小。
        直接用它算百分比，进度会先冲到 100%、换流后又掉回 0 走第二遍。
        这里用 requested_formats 的总和作分母，把已完成的流累加进分子。
        """
        if task._grand_total is None:
            fmts = (data.get("info_dict") or {}).get("requested_formats") or []
            sizes = [f.get("filesize") or f.get("filesize_approx") or 0 for f in fmts]
            # 只有多流且每个流都报了大小时才聚合，否则退回逐流百分比
            task._grand_total = sum(sizes) if len(fmts) > 1 and all(sizes) else 0
        downloaded = float(data.get("downloaded_bytes") or 0)
        if task._grand_total:
            return task._stream_done + downloaded, task._grand_total
        total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
        return downloaded, total

    # ------------------------------------------------------------------
    # 产物定位 & 任务清理
    # ------------------------------------------------------------------
    def _task_output(self, task_dir: Path) -> Optional[str]:
        """返回任务子目录中最新的成品文件（排除临时/中间文件），相对下载目录的路径。

        输出模板允许嵌套目录（如 `%(uploader)s/%(title)s.%(ext)s`），所以必须
        递归扫描；同时拒绝指向任务目录外的符号链接，保持与写入侧相同的边界。
        """
        try:
            entries = list(task_dir.rglob("*"))
        except OSError:
            return None  # 目录被并发删除时按没有成品处理
        found = []
        for p in entries:
            try:
                if not p.is_file() or is_temp_name(p.name):
                    continue
                if not _is_within_directory(task_dir, p):
                    continue
                found.append((p, p.stat().st_mtime))
            except OSError:
                continue  # 扫描期间文件被并发删除，跳过而非让任务失败
        if not found:
            return None
        newest = max(found, key=lambda item: item[1])[0]
        return newest.relative_to(self.download_dir).as_posix()

    def _trim_tasks(self) -> bool:
        """任务数超上限时清理已结束记录；返回是否还有空位。

        只清理 finished / failed / cancelled 的记录，不会为了腾位置取消排队任务：
        静默取消会让用户在批量粘贴后丢失任务，且无从感知。队列满时由 submit
        抛 QueueFullError，接口返回 429，让用户先清理或等任务结束。

        注意：这里只删任务记录，**不回收磁盘**——自动裁剪是背压手段，不是清理动作。
        失败/取消任务残留的 .part 与日志要靠界面上的「删除」或「清理已结束」回收。
        """
        if len(self.tasks) < MAX_TASKS:
            return True
        # 第一优先：清理已完成/失败/已取消的最老任务（cancelled 的线程已自查返回，删除安全）
        inactive = [
            (k, self.tasks[k].created)
            for k in self.tasks
            if self.tasks[k].status in ("finished", "failed", "cancelled")
        ]
        inactive.sort(key=lambda x: x[1])
        for k, _ in inactive:
            # 先删库；失败就保留这条内存记录，否则 DB 行会在重启后复活。
            if not self._delete_record(k):
                return False
            del self.tasks[k]
            if len(self.tasks) < MAX_TASKS:
                return True
        return False
