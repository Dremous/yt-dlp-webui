"""全局 yt-dlp 选项与命名预设。

设计边界：
- 这是**运维者**通过环境变量/配置文件提供的配置，不是终端用户提交的任意参数；
- 全局选项只合并进固定选项，不能覆盖 outtmpl、paths、proxy、cookiefile、
  hooks 等应用内部字段；
- 预设只在提交时选择一个名字，具体选项由服务端配置决定，不接受前端任意 JSON。

文件每次读取，便于改完配置后无需重启即可生效；文件读不到或 JSON 非法时
回退到环境变量/空配置，并记录 warning。
"""

import copy
import json
import logging
import os
import re
from pathlib import Path
from typing import Dict, Optional

log = logging.getLogger(__name__)

# 这些键由 DownloadManager 统一管理。允许 YTDL_OPTIONS/预设覆盖它们会破坏
# 任务目录隔离、代理/Cookie、进度回调或格式选择，因此合并时直接跳过。
PROTECTED_OPTION_KEYS = frozenset({
    "outtmpl",
    "paths",
    "proxy",
    "cookiefile",
    "logger",
    "progress_hooks",
    "postprocessor_hooks",
    "noplaylist",
    "noprogress",
    "verbose",
    "retries",
    "fragment_retries",
    "socket_timeout",
    "http_chunk_size",
    "retry_sleep_functions",
    "extractor_args",
    "format",
    "merge_output_format",
    "exec",
})

_PRESET_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_MAX_LABEL = 80
_MAX_DESCRIPTION = 200


def _parse_object(raw: str, source: str) -> dict:
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        log.warning("%s 不是合法 JSON，已忽略：%s", source, exc)
        return {}
    if not isinstance(data, dict):
        log.warning("%s 必须是 JSON 对象，已忽略", source)
        return {}
    return data


def _read_json_file(path: str, source: str) -> dict:
    if not path:
        return {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        log.warning("%s 读取失败（%s）：%s", source, path, exc)
        return {}
    return _parse_object(text, f"{source} ({path})")


def _strip_protected(options: dict) -> dict:
    if not isinstance(options, dict):
        return {}
    return {
        key: copy.deepcopy(value)
        for key, value in options.items()
        if key not in PROTECTED_OPTION_KEYS
    }


def load_ytdl_options() -> dict:
    """读取 YTDL_OPTIONS 与 YTDL_OPTIONS_FILE；文件中的同名键优先。"""
    env_options = _parse_object(
        os.environ.get("YTDL_OPTIONS", ""), "YTDL_OPTIONS"
    )
    file_options = _read_json_file(
        os.environ.get("YTDL_OPTIONS_FILE", ""), "YTDL_OPTIONS_FILE"
    )
    return _strip_protected({**env_options, **file_options})


def _normalize_presets(data: dict) -> Dict[str, dict]:
    presets = {}
    for name, value in data.items():
        if not isinstance(name, str) or not _PRESET_NAME_RE.fullmatch(name):
            log.warning("YTDL_OPTIONS_PRESETS 预设名 %r 非法，已忽略", name)
            continue
        if not isinstance(value, dict):
            log.warning("YTDL_OPTIONS_PRESETS 预设 %s 必须是对象，已忽略", name)
            continue
        options = value.get("options")
        if not isinstance(options, dict):
            log.warning(
                "YTDL_OPTIONS_PRESETS 预设 %s 缺少 options 对象，已忽略", name
            )
            continue
        label = value.get("label")
        if not isinstance(label, str) or not label.strip():
            label = name
        description = value.get("description")
        if not isinstance(description, str):
            description = ""
        presets[name] = {
            "label": label.strip()[:_MAX_LABEL],
            "description": description.strip()[:_MAX_DESCRIPTION],
            "options": _strip_protected(options),
        }
    return presets


def load_ytdl_presets() -> Dict[str, dict]:
    """读取预设；文件中的同名预设整体覆盖环境变量版本。"""
    env_presets = _parse_object(
        os.environ.get("YTDL_OPTIONS_PRESETS", ""), "YTDL_OPTIONS_PRESETS"
    )
    file_presets = _read_json_file(
        os.environ.get("YTDL_OPTIONS_PRESETS_FILE", ""),
        "YTDL_OPTIONS_PRESETS_FILE",
    )
    return _normalize_presets({**env_presets, **file_presets})


def public_preset_list() -> list:
    """返回给前端/API 的预设目录，不暴露内部选项细节。"""
    presets = load_ytdl_presets()
    return [
        {
            "id": name,
            "label": item["label"],
            "description": item["description"],
        }
        for name, item in sorted(presets.items(), key=lambda pair: pair[1]["label"])
    ]


def merge_ytdl_options(base: dict, extra: Optional[dict]) -> dict:
    """把 extra 合并进 base（返回新对象），保护内部键并合并 postprocessors。

    字典递归合并，列表默认替换；`postprocessors` 例外，因为全局
    SponsorBlock/EmbedMetadata 与格式预设的 FFmpegExtractAudio 需要共存。
    """
    result = dict(base)
    if not isinstance(extra, dict):
        return result
    for key, value in extra.items():
        if key in PROTECTED_OPTION_KEYS:
            continue
        if key == "postprocessors" and isinstance(value, list):
            existing = result.get(key)
            if not isinstance(existing, list):
                existing = []
            result[key] = existing + copy.deepcopy(value)
        elif isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge_ytdl_options(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result
