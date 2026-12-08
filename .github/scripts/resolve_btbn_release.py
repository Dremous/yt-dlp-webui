#!/usr/bin/env python3
"""解析 BtbN latest release 中最高版本的 nX.Y GPL 资产并输出 build-arg。

BtbN 的资产命名换过：老的是 `ffmpeg-n9.0-latest-linux64-gpl-9.0.tar.xz`，
2026-12 起变成 `ffmpeg-n8.1.4-4-g<hash>-linux64-gpl-8.1.tar.xz`。解析时两种都认，
实际下载文件名由本脚本原样传给 Dockerfile，避免 CI 被上游改名打断。
"""

import json
import os
import re
import sys
from typing import Optional
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

API_URL = "https://api.github.com/repos/BtbN/FFmpeg-Builds/releases/latest"
STABLE_ASSET = re.compile(
    r"^ffmpeg-n(?P<version>\d+\.\d+(?:\.\d+)?)"
    r"(?:-latest|-\d+-g[0-9a-f]+)?"
    r"-linux(?P<arch>64|arm64)-gpl-(?P<branch>\d+\.\d+(?:\.\d+)?)\.tar\.xz$"
)
SHA256 = re.compile(r"^[0-9a-f]{64}$")


class ResolutionError(RuntimeError):
    """无法安全解析 BtbN 资产时抛出。"""


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def resolve_release(
    token: Optional[str] = None, api_url: str = API_URL
) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "yt-dlp-webui-build",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = Request(api_url, headers=headers)
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.loads(response.read())
    except Exception as exc:
        raise ResolutionError(
            "GitHub API 不可用，无法解析 BtbN latest release；拒绝发布旧版本"
        ) from exc

    tag = payload.get("tag_name") if isinstance(payload, dict) else None
    tag = tag if isinstance(tag, str) and tag else "latest"
    assets = payload.get("assets") if isinstance(payload, dict) else None
    if not isinstance(assets, list):
        raise ResolutionError(
            "BtbN latest release 中没有 nX.Y 稳定 GPL 资产；拒绝发布旧版本"
        )

    by_name = {
        asset.get("name"): asset
        for asset in assets
        if isinstance(asset, dict) and isinstance(asset.get("name"), str)
    }
    candidates: dict[str, dict[str, dict[str, str]]] = {}
    branches: dict[str, str] = {}
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        if not isinstance(name, str):
            continue
        match = STABLE_ASSET.fullmatch(name)
        if not match:
            continue
        arch = "amd64" if match.group("arch") == "64" else "arm64"
        url = asset.get("browser_download_url")
        candidates.setdefault(match.group("version"), {})[arch] = {
            "name": name,
            "url": url if isinstance(url, str) else "",
        }
        branches[match.group("version")] = match.group("branch")
    if not candidates:
        raise ResolutionError(
            "BtbN latest release 中没有 nX.Y 稳定 GPL 资产；拒绝发布旧版本"
        )

    version = max(candidates, key=_version_key)
    asset_names = candidates[version]
    digests = {}
    for arch, label in (("amd64", "linux64"), ("arm64", "linuxarm64")):
        if arch not in asset_names:
            raise ResolutionError(
                f"BtbN 缺少资产 {label}（n{version}）；拒绝发布不完整的多架构镜像"
            )
        info = asset_names[arch]
        name = info["name"]
        url = info["url"]
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.netloc:
            raise ResolutionError(
                f"BtbN 资产缺少 browser_download_url，无法安全下载（{name}）"
            )
        asset = by_name.get(name)
        if not asset:
            raise ResolutionError(
                f"BtbN 缺少资产 {name}；拒绝发布不完整的多架构镜像"
            )
        digest = asset.get("digest")
        if not isinstance(digest, str) or not digest.startswith("sha256:"):
            raise ResolutionError(
                f"BtbN 资产缺少 sha256 digest，无法校验下载内容（{name}）"
            )
        digest_value = digest[len("sha256:") :]
        if not SHA256.fullmatch(digest_value):
            raise ResolutionError(
                f"BtbN 资产的 sha256 digest 格式非法，无法校验下载内容（{name}）"
            )
        digests[arch] = digest_value

    return {
        "version": version,
        "tag": tag,
        "branch": branches[version],
        "asset_amd64": asset_names["amd64"]["name"],
        "asset_arm64": asset_names["arm64"]["name"],
        "url_amd64": asset_names["amd64"]["url"],
        "url_arm64": asset_names["arm64"]["url"],
        "sha256_amd64": digests["amd64"],
        "sha256_arm64": digests["arm64"],
    }


def main() -> int:
    try:
        result = resolve_release(token=os.environ.get("GH_TOKEN"))
    except ResolutionError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    output = os.environ.get("GITHUB_OUTPUT")
    if not output:
        print("GITHUB_OUTPUT 未设置，无法传递构建参数", file=sys.stderr)
        return 1

    with open(output, "a", encoding="utf-8") as handle:
        handle.write(f"version={result['version']}\n")
        handle.write(f"tag={result['tag']}\n")
        handle.write(f"branch={result['branch']}\n")
        handle.write(f"asset_amd64={result['asset_amd64']}\n")
        handle.write(f"asset_arm64={result['asset_arm64']}\n")
        handle.write(f"url_amd64={result['url_amd64']}\n")
        handle.write(f"url_arm64={result['url_arm64']}\n")
        handle.write(f"sha256_amd64={result['sha256_amd64']}\n")
        handle.write(f"sha256_arm64={result['sha256_arm64']}\n")
    print(f"Resolved BtbN FFmpeg GPL stable branch: n{result['version']}")
    print(f"sha256 amd64={result['sha256_amd64']}")
    print(f"sha256 arm64={result['sha256_arm64']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
