"""BtbN 资产解析：上游改过命名，两种格式都要认，否则 CI 会在下载前就挂。"""

import importlib.util
import json
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "resolve_btbn_release", _ROOT / ".github/scripts/resolve_btbn_release.py"
)
resolve_btbn = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(resolve_btbn)

_SHA = "a" * 64


def _asset(name, digest=True, url=True, url_override=None):
    item = {"name": name}
    if digest:
        item["digest"] = f"sha256:{_SHA}"
    if url:
        item["browser_download_url"] = url_override or (
            f"https://github.com/example/releases/download/v1/{name}"
        )
    return item


class _Response:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class BtbnResolverTest(unittest.TestCase):
    def _resolve(self, assets):
        payload = {"tag_name": "autobuild-test", "assets": assets}
        with mock.patch.object(resolve_btbn, "urlopen", return_value=_Response(payload)):
            return resolve_btbn.resolve_release()

    def test_resolves_new_naming_with_commit_suffix(self):
        result = self._resolve([
            _asset("ffmpeg-n9.1-12-g79619c55e3-linux64-gpl-9.1.tar.xz"),
            _asset("ffmpeg-n9.1-12-g79619c55e3-linuxarm64-gpl-9.1.tar.xz"),
        ])
        self.assertEqual(result["version"], "9.1")
        self.assertEqual(result["tag"], "autobuild-test")
        self.assertEqual(result["branch"], "9.1")
        self.assertEqual(
            result["asset_amd64"], "ffmpeg-n9.1-12-g79619c55e3-linux64-gpl-9.1.tar.xz"
        )
        self.assertTrue(result["url_amd64"].endswith(result["asset_amd64"]))

    def test_resolves_legacy_latest_naming(self):
        result = self._resolve([
            _asset("ffmpeg-n9.0-latest-linux64-gpl-9.0.tar.xz"),
            _asset("ffmpeg-n9.0-latest-linuxarm64-gpl-9.0.tar.xz"),
        ])
        self.assertEqual(result["version"], "9.0")
        self.assertEqual(
            result["asset_amd64"], "ffmpeg-n9.0-latest-linux64-gpl-9.0.tar.xz"
        )

    def test_incomplete_newest_version_is_fatal(self):
        """9.1 只有 amd64 时不能悄悄退回 9.0：多架构镜像要么完整，要么失败。"""
        with self.assertRaises(resolve_btbn.ResolutionError) as ctx:
            self._resolve([
                _asset("ffmpeg-n9.0-latest-linux64-gpl-9.0.tar.xz"),
                _asset("ffmpeg-n9.0-latest-linuxarm64-gpl-9.0.tar.xz"),
                _asset("ffmpeg-n9.1-12-gabc1234-linux64-gpl-9.1.tar.xz"),
            ])
        self.assertIn("缺少资产", str(ctx.exception))

    def test_master_builds_are_ignored(self):
        with self.assertRaises(resolve_btbn.ResolutionError):
            self._resolve([
                _asset("ffmpeg-master-latest-linux64-gpl.tar.xz"),
                _asset("ffmpeg-master-latest-linuxarm64-gpl.tar.xz"),
            ])

    def test_trailing_newline_name_is_rejected(self):
        """`$` 会匹配结尾换行；资产名必须整串匹配，否则会被当成合法资产。"""
        with self.assertRaises(resolve_btbn.ResolutionError):
            self._resolve([
                _asset("ffmpeg-n9.1-12-gabc1234-linux64-gpl-9.1.tar.xz\n"),
                _asset("ffmpeg-n9.1-12-gabc1234-linuxarm64-gpl-9.1.tar.xz"),
            ])

    def test_url_with_empty_host_is_rejected(self):
        with self.assertRaises(resolve_btbn.ResolutionError):
            self._resolve([
                _asset("ffmpeg-n9.1-12-gabc1234-linux64-gpl-9.1.tar.xz",
                       url_override="https://"),
                _asset("ffmpeg-n9.1-12-gabc1234-linuxarm64-gpl-9.1.tar.xz"),
            ])

    def test_missing_download_url_is_rejected(self):
        with self.assertRaises(resolve_btbn.ResolutionError):
            self._resolve([
                _asset("ffmpeg-n9.1-12-gabc1234-linux64-gpl-9.1.tar.xz", url=False),
                _asset("ffmpeg-n9.1-12-gabc1234-linuxarm64-gpl-9.1.tar.xz"),
            ])

    def test_missing_digest_is_rejected(self):
        with self.assertRaises(resolve_btbn.ResolutionError):
            self._resolve([
                _asset("ffmpeg-n9.1-12-gabc1234-linux64-gpl-9.1.tar.xz", digest=False),
                _asset("ffmpeg-n9.1-12-gabc1234-linuxarm64-gpl-9.1.tar.xz"),
            ])


if __name__ == "__main__":
    unittest.main()
