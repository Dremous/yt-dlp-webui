"""失败任务日志与复现命令的单元测试。"""

import sys
import tempfile
import types
import unittest
from pathlib import Path

if "yt_dlp" not in sys.modules:
    _stub = types.ModuleType("yt_dlp")
    _stub.YoutubeDL = object
    sys.modules["yt_dlp"] = _stub

from app.downloader import DownloadManager, DownloadTask


class TaskDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.manager = DownloadManager(self.root, max_concurrent=1)

    def tearDown(self):
        self._tmp.cleanup()

    def _seed(self, task_id="diag", fmt="best", status="failed"):
        task = DownloadTask(task_id, "https://www.youtube.com/watch?v=abc&list=x", fmt)
        task.status = status
        with self.manager._lock:
            self.manager.tasks[task_id] = task
        task_dir = self.root / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        return task, task_dir / "yt-dlp.log"

    def test_log_tail_returns_last_lines_and_truncated_flag(self):
        _, path = self._seed()
        path.write_text("1\n2\n3\n4\n5\n", encoding="utf-8")

        text, truncated = self.manager.read_task_log("diag", max_lines=3)

        self.assertEqual(text, "3\n4\n5")
        self.assertTrue(truncated)

    def test_log_tail_returns_empty_when_file_missing(self):
        _, path = self._seed()
        self.assertFalse(path.exists())

        text, truncated = self.manager.read_task_log("diag", max_lines=3)

        self.assertEqual(text, "")
        self.assertFalse(truncated)

    def test_diagnostics_includes_command_and_log(self):
        _, path = self._seed()
        path.write_text("ERROR: HTTP Error 429\n", encoding="utf-8")

        data = self.manager.diagnostics("diag", max_lines=10)

        self.assertTrue(data["log_available"])
        self.assertIn("HTTP Error 429", data["log"])
        self.assertIn("yt-dlp -v", data["reproduce_command"])
        self.assertIn("--no-playlist", data["reproduce_command"])
        self.assertIn("https://www.youtube.com/watch?v=abc", data["reproduce_command"])

    def test_diagnostics_command_matches_audio_preset(self):
        task, _ = self._seed(fmt="mp3")

        command = self.manager.reproduce_command(task)

        self.assertIn("--extract-audio", command)
        self.assertIn("--audio-format mp3", command)
        self.assertIn("--audio-quality 192K", command)

    def test_diagnostics_unknown_task_raises_keyerror(self):
        with self.assertRaises(KeyError):
            self.manager.diagnostics("missing")


if __name__ == "__main__":
    unittest.main()
