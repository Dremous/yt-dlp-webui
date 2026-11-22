"""结束任务保留策略的单元测试。"""

import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

if "yt_dlp" not in sys.modules:
    _stub = types.ModuleType("yt_dlp")
    _stub.YoutubeDL = object
    sys.modules["yt_dlp"] = _stub

from app.downloader import (
    DownloadManager,
    DownloadTask,
    _resolve_clear_after,
    _resolve_delete_file_on_trashcan,
)


class ConfigTest(unittest.TestCase):
    def test_clear_after_defaults_to_zero(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLEAR_COMPLETED_AFTER", None)
            self.assertEqual(_resolve_clear_after(), 0)

    def test_clear_after_accepts_seconds(self):
        with mock.patch.dict(os.environ, {"CLEAR_COMPLETED_AFTER": "3600"}):
            self.assertEqual(_resolve_clear_after(), 3600)

    def test_clear_after_invalid_or_negative_falls_back_to_zero(self):
        for raw in ("nope", "-5", ""):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"CLEAR_COMPLETED_AFTER": raw}):
                    self.assertEqual(_resolve_clear_after(), 0)

    def test_delete_file_defaults_to_false(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DELETE_FILE_ON_TRASHCAN", None)
            self.assertFalse(_resolve_delete_file_on_trashcan())

    def test_delete_file_accepts_true_values(self):
        for raw in ("1", "true", "yes", "on"):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"DELETE_FILE_ON_TRASHCAN": raw}):
                    self.assertTrue(_resolve_delete_file_on_trashcan())


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.manager = DownloadManager(self.root, max_concurrent=1,
                                       delete_file_on_trashcan=False)

    def tearDown(self):
        self._tmp.cleanup()

    def _seed(self, task_id, status, ended_at, files=()):
        task = DownloadTask(task_id, "https://example.com/v", "best")
        task.status = status
        task.ended_at = ended_at
        task_dir = self.root / task_id
        task_dir.mkdir(parents=True)
        for name in files:
            (task_dir / name).write_bytes(b"x")
        with self.manager._lock:
            self.manager.tasks[task_id] = task
        return task_dir

    def test_cleanup_expired_removes_only_old_ended_records(self):
        now = time.time()
        old_dir = self._seed("old", "finished", now - 1000, ["video.mp4"])
        fresh_dir = self._seed("fresh", "finished", now - 10, ["video.mp4"])
        failed_dir = self._seed("failed", "failed", now - 1000, ["yt-dlp.log"])
        running_dir = self._seed("running", "downloading", None, ["video.mp4.part"])

        removed = self.manager.cleanup_expired(now=now, seconds=100)

        self.assertEqual(removed, 2)
        self.assertIsNone(self.manager.get("old"))
        self.assertIsNone(self.manager.get("failed"))
        self.assertIsNotNone(self.manager.get("fresh"))
        self.assertIsNotNone(self.manager.get("running"))
        # 自动回收只删记录，磁盘文件保留
        self.assertTrue((old_dir / "video.mp4").is_file())
        self.assertTrue((failed_dir / "yt-dlp.log").is_file())
        self.assertTrue((fresh_dir / "video.mp4").is_file())
        self.assertTrue((running_dir / "video.mp4.part").is_file())

    def test_cleanup_expired_disabled_does_nothing(self):
        now = time.time()
        self._seed("old", "finished", now - 1000, ["video.mp4"])

        self.assertEqual(
            self.manager.cleanup_expired(now=now, seconds=0),
            0,
        )
        self.assertIsNotNone(self.manager.get("old"))


class DeletePolicyTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.manager_false = DownloadManager(
            self.root / "keep", max_concurrent=1, delete_file_on_trashcan=False
        )
        self.manager_true = DownloadManager(
            self.root / "delete", max_concurrent=1, delete_file_on_trashcan=True
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _seed(self, manager, task_id, status):
        task = DownloadTask(task_id, "https://example.com/v", "best")
        task.status = status
        task_dir = manager.download_dir / task_id
        task_dir.mkdir(parents=True)
        (task_dir / "video.mp4").write_bytes(b"x")
        with manager._lock:
            manager.tasks[task_id] = task
        return task_dir

    def test_false_removes_record_but_keeps_files(self):
        task_dir = self._seed(self.manager_false, "a", "finished")

        result = self.manager_false.remove_task("a")

        self.assertFalse(result["removed_files"])
        self.assertIsNone(self.manager_false.get("a"))
        self.assertTrue((task_dir / "video.mp4").is_file())

    def test_true_removes_record_and_files(self):
        task_dir = self._seed(self.manager_true, "b", "finished")

        result = self.manager_true.remove_task("b")

        self.assertTrue(result["removed_files"])
        self.assertIsNone(self.manager_true.get("b"))
        self.assertFalse(task_dir.exists())

    def test_remove_finished_respects_policy(self):
        keep_dir = self._seed(self.manager_false, "c", "failed")
        delete_dir = self._seed(self.manager_true, "d", "failed")

        self.assertEqual(self.manager_false.remove_finished(), 1)
        self.assertEqual(self.manager_true.remove_finished(), 1)

        self.assertTrue((keep_dir / "video.mp4").is_file())
        self.assertFalse(delete_dir.exists())


if __name__ == "__main__":
    unittest.main()
