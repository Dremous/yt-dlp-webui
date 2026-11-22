"""输出模板与输出路径约束的单元测试。"""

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

from app.downloader import (
    DEFAULT_OUTPUT_TEMPLATE,
    DownloadManager,
    DownloadTask,
    OutputPathError,
    _is_within_directory,
    _make_confined_ydl_class,
    _resolve_output_template,
    _validate_output_path,
)


class OutputTemplateConfigTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_default_template_is_unchanged(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OUTPUT_TEMPLATE", None)
            self.assertEqual(_resolve_output_template(), DEFAULT_OUTPUT_TEMPLATE)

    def test_env_template_is_used(self):
        with mock.patch.dict(os.environ, {"OUTPUT_TEMPLATE": "sub/%(title)s.%(ext)s"}):
            self.assertEqual(
                _resolve_output_template(), "sub/%(title)s.%(ext)s"
            )

    def test_explicit_value_wins_over_env(self):
        with mock.patch.dict(os.environ, {"OUTPUT_TEMPLATE": "env/%(title)s.%(ext)s"}):
            self.assertEqual(
                _resolve_output_template("explicit/%(title)s.%(ext)s"),
                "explicit/%(title)s.%(ext)s",
            )

    def test_absolute_or_parent_template_falls_back(self):
        for raw in ("/etc/%(title)s", "../outside/%(title)s", "sub/../../x"):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"OUTPUT_TEMPLATE": raw}):
                    self.assertEqual(
                        _resolve_output_template(), DEFAULT_OUTPUT_TEMPLATE
                    )

    def test_manager_exposes_resolved_template(self):
        manager = DownloadManager(
            self.root, output_template="sub/%(title)s.%(ext)s"
        )
        self.assertEqual(manager.output_template, "sub/%(title)s.%(ext)s")


class OutputPathTest(unittest.TestCase):
    def test_commonpath_not_prefix_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "downloads"
            sibling = Path(tmp) / "downloads-secret"
            base.mkdir()
            sibling.mkdir()

            self.assertTrue(_is_within_directory(base, base / "a.mp4"))
            self.assertFalse(_is_within_directory(base, sibling / "a.mp4"))

    def test_validate_output_path_rejects_parent_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "task"
            base.mkdir()

            with self.assertRaises(OutputPathError):
                _validate_output_path(str(base / ".." / "outside.mp4"), base)

    def test_validate_output_path_allows_nested_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "task"
            base.mkdir()
            target = base / "nested" / "video.mp4"

            self.assertEqual(_validate_output_path(str(target), base), str(target))

    def test_validate_output_path_rejects_symlink_to_outside(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "task"
            outside = Path(tmp) / "outside.mp4"
            base.mkdir()
            outside.write_bytes(b"x")
            link = base / "link.mp4"
            try:
                link.symlink_to(outside)
            except OSError:
                self.skipTest("当前文件系统不支持符号链接")

            with self.assertRaises(OutputPathError):
                _validate_output_path(str(link), base)


class ConfinedYoutubeDLTest(unittest.TestCase):
    class _Base:
        def __init__(self):
            self.filename = ""

        def prepare_filename(self, *_args, **_kwargs):
            return self.filename

    def test_subclass_rejects_filename_outside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "task"
            base.mkdir()
            cls = _make_confined_ydl_class(base, base_cls=self._Base)
            ydl = cls()
            ydl.filename = str(Path(tmp) / "outside.mp4")

            with self.assertRaises(OutputPathError):
                ydl.prepare_filename()

    def test_subclass_accepts_filename_inside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "task"
            base.mkdir()
            target = base / "nested" / "video.mp4"
            cls = _make_confined_ydl_class(base, base_cls=self._Base)
            ydl = cls()
            ydl.filename = str(target)

            self.assertEqual(ydl.prepare_filename(), str(target))

    def test_dash_output_is_not_a_filesystem_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "task"
            base.mkdir()
            cls = _make_confined_ydl_class(base, base_cls=self._Base)
            ydl = cls()
            ydl.filename = "-"

            self.assertEqual(ydl.prepare_filename(), "-")


class DownloadUsesTemplateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.captured = {}

    def tearDown(self):
        self._tmp.cleanup()

    def test_download_passes_template_and_confines_paths(self):
        captured = self.captured
        root = self.root
        manager = DownloadManager(
            root, max_concurrent=1, output_template="nested/%(title)s.%(ext)s"
        )
        task = DownloadTask("abc12345", "https://example.com/v", "best")
        with manager._lock:
            manager.tasks[task.id] = task

        class _FakeYDL:
            def __init__(self, opts):
                captured.update(opts)

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def extract_info(self, _url, download=True):
                task_dir = root / task.id
                target = task_dir / "nested" / "video.mp4"
                target.parent.mkdir(parents=True)
                target.write_bytes(b"v")
                return {"title": "video"}

        with mock.patch("app.downloader.yt_dlp.YoutubeDL", _FakeYDL):
            manager._download(task)

        self.assertEqual(task.status, "finished")
        self.assertTrue(captured["outtmpl"].endswith("nested/%(title)s.%(ext)s"))
        self.assertEqual(captured["paths"]["home"], str(root / task.id))
        self.assertEqual(captured["paths"]["temp"], str(root / task.id))


if __name__ == "__main__":
    unittest.main()
