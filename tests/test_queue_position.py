"""并发配置与排队位置的单元测试。"""

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

# app.downloader 顶层会 import yt_dlp；本地没装时用最小 stub 顶替
if "yt_dlp" not in sys.modules:
    _stub = types.ModuleType("yt_dlp")
    _stub.YoutubeDL = object
    sys.modules["yt_dlp"] = _stub

from app.downloader import DownloadManager, DownloadTask


class QueuePositionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.manager = DownloadManager(self.root, max_concurrent=2)

    def tearDown(self):
        self._tmp.cleanup()

    def _seed(self, task_id: str, status: str, created: float) -> DownloadTask:
        task = DownloadTask(task_id, "https://example.com/v", "best")
        task.status = status
        task.created = created
        with self.manager._lock:
            self.manager.tasks[task_id] = task
        return task

    def test_snapshot_orders_queued_tasks_and_marks_position(self):
        self._seed("late", "queued", 200.0)
        self._seed("early", "queued", 100.0)
        self._seed("running", "downloading", 50.0)

        snapshot = self.manager.snapshot()
        by_id = {task["id"]: task for task in snapshot}

        self.assertEqual(by_id["early"]["queue_position"], 1)
        self.assertEqual(by_id["late"]["queue_position"], 2)
        self.assertIsNone(by_id["running"]["queue_position"])
        # 快照仍按创建时间倒序，排队位置不改变列表顺序
        self.assertEqual([task["id"] for task in snapshot], ["late", "early", "running"])

    def test_no_queue_position_for_ended_tasks(self):
        self._seed("done", "finished", 10.0)
        self._seed("failed", "failed", 20.0)

        for task in self.manager.snapshot():
            self.assertIsNone(task["queue_position"])


class MaxConcurrentConfigTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_default_is_three(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MAX_CONCURRENT_DOWNLOADS", None)
            manager = DownloadManager(self.root)
        self.assertEqual(manager.max_concurrent, 3)

    def test_env_override_is_used(self):
        with mock.patch.dict(os.environ, {"MAX_CONCURRENT_DOWNLOADS": "2"}):
            manager = DownloadManager(self.root)
        self.assertEqual(manager.max_concurrent, 2)

    def test_invalid_env_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {"MAX_CONCURRENT_DOWNLOADS": "nope"}):
            manager = DownloadManager(self.root)
        self.assertEqual(manager.max_concurrent, 3)

    def test_explicit_value_wins_over_env(self):
        with mock.patch.dict(os.environ, {"MAX_CONCURRENT_DOWNLOADS": "2"}):
            manager = DownloadManager(self.root, max_concurrent=4)
        self.assertEqual(manager.max_concurrent, 4)


if __name__ == "__main__":
    unittest.main()
