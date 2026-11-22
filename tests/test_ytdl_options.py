"""全局 yt-dlp 选项与命名预设的单元测试。"""

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

if "yt_dlp" not in sys.modules:
    _stub = types.ModuleType("yt_dlp")
    _stub.YoutubeDL = object
    sys.modules["yt_dlp"] = _stub

from app.downloader import DownloadManager, DownloadTask
from app.ytdl_options import (
    PROTECTED_OPTION_KEYS,
    load_ytdl_options,
    load_ytdl_presets,
    merge_ytdl_options,
    public_preset_list,
)


class LoadOptionsTest(unittest.TestCase):
    def test_env_options_are_loaded(self):
        with mock.patch.dict(
            os.environ,
            {"YTDL_OPTIONS": '{"writesubtitles": true, "subtitleslangs": ["en"]}'},
        ):
            self.assertEqual(
                load_ytdl_options(),
                {"writesubtitles": True, "subtitleslangs": ["en"]},
            )

    def test_invalid_json_is_ignored(self):
        with mock.patch.dict(os.environ, {"YTDL_OPTIONS": "{not json"}):
            self.assertEqual(load_ytdl_options(), {})

    def test_file_overrides_env_and_protected_keys_are_stripped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ytdl.json"
            path.write_text(
                json.dumps({
                    "writesubtitles": False,
                    "embedmetadata": True,
                    "outtmpl": "/tmp/evil",
                    "proxy": "http://evil",
                }),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "YTDL_OPTIONS": '{"writesubtitles": true}',
                    "YTDL_OPTIONS_FILE": str(path),
                },
            ):
                options = load_ytdl_options()

        self.assertFalse(options["writesubtitles"])
        self.assertTrue(options["embedmetadata"])
        self.assertNotIn("outtmpl", options)
        self.assertNotIn("proxy", options)

    def test_all_protected_keys_are_removed(self):
        raw = {key: "bad" for key in PROTECTED_OPTION_KEYS}
        raw["writesubtitles"] = True
        with mock.patch.dict(os.environ, {"YTDL_OPTIONS": json.dumps(raw)}):
            options = load_ytdl_options()

        self.assertEqual(options, {"writesubtitles": True})


class PresetsTest(unittest.TestCase):
    def test_env_presets_are_normalized(self):
        raw = json.dumps({
            "subs": {
                "label": "下载字幕",
                "description": "中英字幕",
                "options": {"writesubtitles": True, "subtitleslangs": ["zh-Hans"]},
            }
        })
        with mock.patch.dict(os.environ, {"YTDL_OPTIONS_PRESETS": raw}):
            presets = load_ytdl_presets()

        self.assertEqual(presets["subs"]["label"], "下载字幕")
        self.assertEqual(presets["subs"]["options"]["subtitleslangs"], ["zh-Hans"])

    def test_invalid_preset_shape_is_ignored(self):
        with mock.patch.dict(
            os.environ,
            {"YTDL_OPTIONS_PRESETS": '{"bad": {"label": "缺少 options"}}'},
        ):
            self.assertEqual(load_ytdl_presets(), {})

    def test_file_preset_overrides_env_by_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "presets.json"
            path.write_text(
                json.dumps({"subs": {"label": "文件字幕", "options": {}}}),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "YTDL_OPTIONS_PRESETS": json.dumps(
                        {"subs": {"label": "环境字幕", "options": {}}}
                    ),
                    "YTDL_OPTIONS_PRESETS_FILE": str(path),
                },
            ):
                presets = load_ytdl_presets()

        self.assertEqual(presets["subs"]["label"], "文件字幕")

    def test_public_list_does_not_expose_options(self):
        raw = json.dumps({"subs": {"label": "字幕", "options": {"writesubtitles": True}}})
        with mock.patch.dict(os.environ, {"YTDL_OPTIONS_PRESETS": raw}):
            public = public_preset_list()

        self.assertEqual(public, [{"id": "subs", "label": "字幕", "description": ""}])
        self.assertNotIn("options", public[0])


class MergeOptionsTest(unittest.TestCase):
    def test_protected_keys_do_not_override_base(self):
        base = {"outtmpl": "/safe/%(title)s.%(ext)s", "format": "best"}
        merged = merge_ytdl_options(
            base,
            {"outtmpl": "/tmp/evil", "format": "worst", "writesubtitles": True},
        )

        self.assertEqual(merged["outtmpl"], "/safe/%(title)s.%(ext)s")
        self.assertEqual(merged["format"], "best")
        self.assertTrue(merged["writesubtitles"])

    def test_postprocessors_are_appended(self):
        merged = merge_ytdl_options(
            {"postprocessors": [{"key": "FFmpegExtractAudio"}]},
            {"postprocessors": [{"key": "SponsorBlock"}]},
        )

        self.assertEqual(
            merged["postprocessors"],
            [{"key": "FFmpegExtractAudio"}, {"key": "SponsorBlock"}],
        )


class DownloadAppliesOptionsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.captured = {}

    def tearDown(self):
        self._tmp.cleanup()

    def test_global_and_preset_options_are_merged_without_overrides(self):
        captured = self.captured
        root = self.root
        manager = DownloadManager(root, output_template="%(title)s.%(ext)s")
        task = DownloadTask("opt12345", "https://example.com/v", "best", preset="extra")
        with manager._lock:
            manager.tasks[task.id] = task

        env_options = json.dumps({
            "writesubtitles": True,
            "outtmpl": "/tmp/evil",
            "format": "worst",
        })
        preset_options = json.dumps({
            "extra": {
                "label": "附加",
                "options": {
                    "subtitleslangs": ["zh-Hans"],
                    "postprocessors": [{"key": "SponsorBlock"}],
                },
            }
        })

        class _FakeYDL:
            def __init__(self, opts):
                captured.update(opts)

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def extract_info(self, _url, download=True):
                target = root / task.id / "video.mp4"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"v")
                return {"title": "video"}

        with mock.patch.dict(
            os.environ,
            {
                "YTDL_OPTIONS": env_options,
                "YTDL_OPTIONS_PRESETS": preset_options,
            },
            clear=False,
        ):
            os.environ.pop("YTDL_OPTIONS_FILE", None)
            os.environ.pop("YTDL_OPTIONS_PRESETS_FILE", None)
            with mock.patch("app.downloader.yt_dlp.YoutubeDL", _FakeYDL):
                manager._download(task)

        self.assertEqual(task.status, "finished")
        self.assertTrue(captured["writesubtitles"])
        self.assertEqual(captured["subtitleslangs"], ["zh-Hans"])
        self.assertEqual(captured["format"], "bestvideo+bestaudio/best")
        self.assertTrue(captured["outtmpl"].endswith("%(title)s.%(ext)s"))
        self.assertEqual(captured["postprocessors"], [{"key": "SponsorBlock"}])

    def test_missing_preset_fails_task_instead_of_silently_dropping_it(self):
        manager = DownloadManager(self.root, max_concurrent=1)
        task = DownloadTask("missing1", "https://example.com/v", "best", preset="gone")
        with manager._lock:
            manager.tasks[task.id] = task

        with mock.patch.dict(os.environ, {"YTDL_OPTIONS_PRESETS": "{}"}):
            manager._download(task)

        self.assertEqual(task.status, "failed")
        self.assertIn("附加选项不存在", task.error)


if __name__ == "__main__":
    unittest.main()
