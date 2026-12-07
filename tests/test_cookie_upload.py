"""Cookie 上传与 app.main 路由层测试。"""

import asyncio
import json
import logging
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

# app.main 顶层会 import yt_dlp；本地没装时用最小 stub 顶替
if "yt_dlp" not in sys.modules:
    _stub = types.ModuleType("yt_dlp")
    _stub.YoutubeDL = object
    sys.modules["yt_dlp"] = _stub

# app.main 的 /api/about 会读 yt_dlp.version；其他测试可能先装了一个只有
# YoutubeDL 的 stub，这里补齐版本信息，保证路由测试不依赖用例顺序。
_ytdlp = sys.modules["yt_dlp"]
if not hasattr(_ytdlp, "version"):
    _ytdlp.version = types.SimpleNamespace(__version__="test")

# app.main 在 import 时就会建下载目录、初始化任务库；测试先指到临时目录
_TMP_DIR = tempfile.TemporaryDirectory(prefix="cookie-upload-test-")
unittest.addModuleCleanup(_TMP_DIR.cleanup)
_TMP = Path(_TMP_DIR.name)
os.environ["DOWNLOAD_DIR"] = str(_TMP / "downloads")
os.environ["COOKIE_FILE"] = str(_TMP / "config" / "cookies.txt")
os.environ["PROXY_FILE"] = str(_TMP / "config" / "proxy.txt")
os.environ["TASKS_DB"] = str(_TMP / "config" / "tasks.db")
os.environ["LOG_FILE"] = "none"
# TestClient 默认 Host 是 testserver；显式放行，避免中间件把它当成未知域名。
os.environ["WEBUI_ALLOWED_HOSTS"] = "testserver"

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main
from app.accesslog import QuietPollingFilter
from app.downloader import DownloadTask

LIMIT = main.MAX_COOKIE_BYTES

# app.main 在 import 时会给 uvicorn.access 挂轮询静默过滤器，它会把别的测试里
# 手工打的 GET /api/tasks 日志也吞掉。本文件测完就摘掉，避免跨模块的测试顺序耦合。
logging.getLogger("uvicorn.access").filters = [
    f for f in logging.getLogger("uvicorn.access").filters
    if not isinstance(f, QuietPollingFilter)
]


class _FakeUpload:
    """模拟 Starlette UploadFile 的 size / 分块读取行为。"""

    def __init__(self, size, data=b"", refuse_read=False):
        self.size = size
        self._data = data
        self.read_calls = []
        self.bytes_read = 0
        self._refuse_read = refuse_read

    async def read(self, n=-1):
        self.read_calls.append(n)
        if self._refuse_read:
            raise AssertionError("超限文件不应该被读取")
        if n is None or n < 0:
            chunk, self._data = self._data, b""
        else:
            chunk, self._data = self._data[:n], self._data[n:]
        self.bytes_read += len(chunk)
        return chunk


class CookieConversionTest(unittest.TestCase):
    def test_json_cookie_is_converted_to_netscape(self):
        parsed = [{
            "domain": ".example.com",
            "hostOnly": False,
            "path": "/",
            "secure": True,
            "expirationDate": 1893456000,
            "name": "sid",
            "value": "abc",
            "httpOnly": True,
        }]

        text = main._json_cookies_to_netscape(parsed)

        self.assertTrue(text.startswith("# Netscape HTTP Cookie File\n"))
        self.assertIn(
            "#HttpOnly_.example.com\tTRUE\t/\tTRUE\t1893456000\tsid\tabc",
            text,
        )
        main._validate_netscape_cookie_text(text)

    def test_json_host_only_cookie_has_no_subdomain_flag(self):
        parsed = [{
            "domain": ".example.com",
            "hostOnly": True,
            "path": "",
            "name": "sid",
            "value": "abc",
        }]

        text = main._json_cookies_to_netscape(parsed)

        self.assertIn("example.com\tFALSE\t/\tFALSE\t0\tsid\tabc", text)

    def test_json_cookie_with_invalid_domain_is_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            main._json_cookies_to_netscape([
                {"domain": "", "name": "sid", "value": "abc"}
            ])
        self.assertEqual(ctx.exception.status_code, 400)

    def test_netscape_session_cookie_allows_empty_expiry(self):
        """Netscape 会话 Cookie 的 expires 字段可以为空，不能误拒。"""
        text = (
            "# Netscape HTTP Cookie File\n"
            ".example.com\tTRUE\t/\tFALSE\t\tsid\tabc\n"
        )
        main._validate_netscape_cookie_text(text)


class CookieUploadTest(unittest.TestCase):
    def test_oversized_upload_is_rejected_without_reading(self):
        fake = _FakeUpload(LIMIT + 1, refuse_read=True)

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(main._read_cookie_upload(fake))

        self.assertEqual(ctx.exception.status_code, 413)
        self.assertEqual(fake.read_calls, [], "size 已知超限时不应先读进内存")

    def test_unknown_size_reads_are_capped(self):
        fake = _FakeUpload(None, b"x" * (LIMIT + 1024))

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(main._read_cookie_upload(fake))

        self.assertEqual(ctx.exception.status_code, 413)
        self.assertLessEqual(fake.bytes_read, LIMIT + 1, "最多只应多读 1 字节用于判超限")

    def test_route_rejects_oversized_cookie_before_reading(self):
        client = TestClient(main.app, headers={"X-WebUI-Request": "1"})
        with mock.patch.object(
            main.UploadFile,
            "read",
            new=mock.AsyncMock(side_effect=AssertionError("不应调用 read")),
        ):
            response = client.post(
                "/api/cookies",
                files={"file": ("cookies.txt", b"x" * (LIMIT + 1), "text/plain")},
            )
        self.assertEqual(response.status_code, 413)
        self.assertIn("5MB", response.json()["detail"])


class MainRoutesTest(unittest.TestCase):
    """app.main 路由层冒烟测试：覆盖返回结构、参数校验与文件列表边界。"""

    @classmethod
    def setUpClass(cls):
        # 500 也当普通响应返回，symlink 根目录这类回归才能断言状态码而不是抛异常
        cls.client = TestClient(
            main.app,
            raise_server_exceptions=False,
            headers={"X-WebUI-Request": "1"},
        )

    def _set_download_dir(self, root):
        old = main.DOWNLOAD_DIR
        main.DOWNLOAD_DIR = Path(root)
        self.addCleanup(setattr, main, "DOWNLOAD_DIR", old)

    def test_formats_route(self):
        response = self.client.get("/api/formats")
        self.assertEqual(response.status_code, 200)
        ids = {item["id"] for item in response.json()}
        self.assertIn("best", ids)
        self.assertIn("mp3", ids)

    def test_presets_route_returns_only_public_fields(self):
        raw = json.dumps(
            {
                "subs": {
                    "label": "下载字幕",
                    "options": {"writesubtitles": True, "subtitleslangs": ["en"]},
                }
            }
        )
        with mock.patch.dict(os.environ, {"YTDL_OPTIONS_PRESETS": raw}):
            response = self.client.get("/api/presets")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            data,
            [{"id": "subs", "label": "下载字幕", "description": ""}],
        )
        self.assertNotIn("options", data[0])

    def test_about_route(self):
        response = self.client.get("/api/about")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["name"], "yt-dlp WebUI")
        self.assertEqual(data["author"], "Dremous")
        self.assertIn("version", data)
        self.assertIn("ffmpeg_version", data)
        self.assertIsInstance(data["ffmpeg_version"], str)
        self.assertIn("output_template", data)
        self.assertIsInstance(data["clear_completed_after"], int)
        self.assertIsInstance(data["delete_file_on_trashcan"], bool)

    def test_about_route_reports_ffmpeg_build_version(self):
        with mock.patch.object(main, "_ffmpeg_version", return_value="n9.0.2-test"):
            response = self.client.get("/api/about")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["ffmpeg_version"], "n9.0.2-test")

    def test_parse_ffmpeg_version_returns_build_id(self):
        output = (
            "ffmpeg version n9.0.2-57-gd838f9f9ae-20261115 Copyright (c) 2000-2026 "
            "the FFmpeg developers\n"
            "built with gcc 16.2.0\n"
        )
        self.assertEqual(
            main.parse_ffmpeg_version(output),
            "n9.0.2-57-gd838f9f9ae-20261115",
        )
        self.assertEqual(main.parse_ffmpeg_version("not ffmpeg output"), "不可用")

    def test_ffmpeg_version_is_unavailable_when_binary_is_missing(self):
        with mock.patch.object(main.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(main._ffmpeg_version(), "不可用")

    def test_tasks_route_shape(self):
        response = self.client.get("/api/tasks")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(set(data), {"total", "ended", "tasks"})
        self.assertIsInstance(data["tasks"], list)
        self.assertGreaterEqual(data["total"], data["ended"])

    def test_sse_event_frame_keeps_chinese_and_json_shape(self):
        frame = main._sse_event("tasks", {"title": "中文标题", "total": 1})

        self.assertTrue(frame.startswith("event: tasks\ndata: "))
        self.assertTrue(frame.endswith("\n\n"))
        payload = json.loads(frame.split("data: ", 1)[1].strip())
        self.assertEqual(payload["title"], "中文标题")
        self.assertEqual(payload["total"], 1)

    def test_diagnostics_route_returns_log_and_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._set_download_dir(Path(tmp))
            old_mgr_dir = main.manager.download_dir
            main.manager.download_dir = Path(tmp)
            self.addCleanup(setattr, main.manager, "download_dir", old_mgr_dir)
            task = DownloadTask("abcdef12", "https://example.com/v", "best")
            task.status = "failed"
            with main.manager._lock:
                main.manager.tasks["abcdef12"] = task
            self.addCleanup(main.manager.tasks.pop, "abcdef12", None)
            task_dir = Path(tmp) / "abcdef12"
            task_dir.mkdir()
            (task_dir / "yt-dlp.log").write_text("ERROR: 403\n", encoding="utf-8")

            response = self.client.get("/api/tasks/abcdef12/diagnostics?tail=5")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["log_available"])
        self.assertIn("403", data["log"])
        self.assertIn("yt-dlp -v", data["reproduce_command"])

    def test_diagnostics_route_unknown_task_returns_404(self):
        response = self.client.get("/api/tasks/not-found/diagnostics")
        self.assertEqual(response.status_code, 404)

    def test_download_route_rejects_invalid_input(self):
        cases = [
            {"url": ""},
            {"url": "ftp://example.com/v"},
            {"url": "https://example.com/v", "format": "not-a-format"},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                response = self.client.post("/api/download", json=payload)
                self.assertEqual(response.status_code, 400)

    def test_unknown_task_routes_return_404(self):
        self.assertEqual(self.client.delete("/api/tasks/nope").status_code, 404)
        self.assertEqual(self.client.post("/api/tasks/nope/cancel").status_code, 404)

    def test_cancel_queued_task_route(self):
        """排队任务必须能从 API 取消；状态迁移由 manager 在锁内完成。"""
        from app.downloader import DownloadTask

        task = DownloadTask("cancel-route", "https://example.com/v", "best")
        with main.manager._lock:
            main.manager.tasks[task.id] = task
        try:
            response = self.client.post(f"/api/tasks/{task.id}/cancel")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(task.status, "cancelled")
        finally:
            with main.manager._lock:
                main.manager.tasks.pop(task.id, None)
            if main.manager._store is not None:
                main.manager._store.delete(task.id)

    def test_cookie_and_proxy_status_routes(self):
        cookie = self.client.get("/api/cookies/status")
        proxy = self.client.get("/api/proxy")
        self.assertEqual(cookie.status_code, 200)
        self.assertEqual(proxy.status_code, 200)
        self.assertFalse(cookie.json()["active"])
        self.assertFalse(proxy.json()["active"])
        self.assertFalse(proxy.json()["has_credentials"])

    def test_cookie_json_upload_is_saved_as_netscape(self):
        self.addCleanup(main.manager.remove_cookie)
        payload = json.dumps([{
            "domain": ".example.com",
            "path": "/",
            "secure": True,
            "expirationDate": 1893456000,
            "name": "sid",
            "value": "abc",
            "httpOnly": True,
        }]).encode("utf-8")

        response = self.client.post(
            "/api/cookies",
            files={"file": ("cookies.json", payload, "application/json")},
        )

        self.assertEqual(response.status_code, 200)
        saved = main.manager.cookie_file.read_text(encoding="utf-8")
        self.assertIn("# Netscape HTTP Cookie File", saved)
        self.assertIn("#HttpOnly_.example.com\tTRUE\t/\tTRUE\t1893456000\tsid\tabc", saved)
        self.assertNotIn('"domain"', saved)
        main._validate_netscape_cookie_text(saved)

    def test_cookie_status_exposes_expiry_without_cookie_values(self):
        self.addCleanup(main.manager.remove_cookie)
        main.manager.save_cookie(
            (
                "# Netscape HTTP Cookie File\n"
                ".example.com\tTRUE\t/\tTRUE\t0\tSID\tsecret-cookie-value\n"
            ).encode("utf-8")
        )

        response = self.client.get("/api/cookies/status")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["active"])
        self.assertEqual(data["cookie_count"], 1)
        self.assertEqual(data["auth_cookie_count"], 1)
        self.assertEqual(data["expiry_state"], "session")
        self.assertNotIn("secret-cookie-value", json.dumps(data))

    def test_mutation_requires_x_webui_request_header(self):
        client = TestClient(main.app, raise_server_exceptions=False)
        response = client.post("/api/tasks/cleanup")
        self.assertEqual(response.status_code, 403)
        self.assertIn("X-WebUI-Request", response.json()["detail"])

    def test_unknown_host_is_rejected(self):
        client = TestClient(
            main.app,
            base_url="http://evil.example",
            raise_server_exceptions=False,
            headers={"X-WebUI-Request": "1"},
        )
        response = client.get("/api/formats")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "Host not allowed")

    def test_private_lan_host_is_allowed(self):
        client = TestClient(
            main.app,
            base_url="http://192.168.1.10:8080",
            raise_server_exceptions=False,
        )
        response = client.get("/api/formats")
        self.assertEqual(response.status_code, 200)

    def test_proxy_api_never_returns_credentials(self):
        old_proxy = main.manager.proxy
        try:
            response = self.client.put(
                "/api/proxy",
                json={"url": "http://user:secret@127.0.0.1:7890"},
            )
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertNotIn("secret", json.dumps(data))
            self.assertTrue(data["has_credentials"])
            self.assertEqual(data["url"], "http://***@127.0.0.1:7890")

            status = self.client.get("/api/proxy").json()
            self.assertNotIn("secret", json.dumps(status))
            self.assertEqual(status["url"], "http://***@127.0.0.1:7890")
            self.assertTrue(status["has_credentials"])
        finally:
            if old_proxy:
                main.manager.save_proxy(old_proxy)
            else:
                main.manager.remove_proxy()

    def test_files_route_accepts_symlinked_download_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            (real / "sub").mkdir(parents=True)
            (real / "sub" / "a.mp4").write_bytes(b"x")
            link = Path(tmp) / "link"
            link.symlink_to(real, target_is_directory=True)

            self._set_download_dir(link)
            response = self.client.get("/api/files")

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["name"] for item in response.json()], ["sub/a.mp4"])

    def test_files_route_ignores_part_fragments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "keep.mp4").write_bytes(b"v")
            (root / "keep.mp4.part-Frag12").write_bytes(b"f")
            (root / "keep.mp4.part").write_bytes(b"p")

            self._set_download_dir(root)
            response = self.client.get("/api/files")

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["name"] for item in response.json()], ["keep.mp4"])

    def test_files_route_hides_task_uuid_in_display_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "abcdef12").mkdir()
            (root / "abcdef12" / "video.mp4").write_bytes(b"v")
            (root / "plain").mkdir()
            (root / "plain" / "other.mp4").write_bytes(b"o")

            self._set_download_dir(root)
            response = self.client.get("/api/files")

        self.assertEqual(response.status_code, 200)
        items = response.json()
        by_name = {item["name"]: item for item in items}
        self.assertEqual(by_name["abcdef12/video.mp4"]["display_name"], "video.mp4")
        self.assertEqual(by_name["plain/other.mp4"]["display_name"], "plain/other.mp4")

    def test_delete_missing_file_returns_404(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._set_download_dir(Path(tmp))
            response = self.client.delete("/api/files/nope.mp4")

        self.assertEqual(response.status_code, 404)

    def test_delete_file_does_not_leak_os_error_detail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "boom.mp4").write_bytes(b"x")
            self._set_download_dir(root)
            with mock.patch.object(
                Path, "unlink", side_effect=OSError("disk full: /secret/server/path")
            ):
                response = self.client.delete("/api/files/boom.mp4")

        self.assertEqual(response.status_code, 500)
        self.assertIn("服务端日志", response.json()["detail"])
        self.assertNotIn("/secret/server/path", response.json()["detail"])

    def test_proxy_error_hint_redacts_credentials(self):
        message = main._humanize_proxy_error(
            RuntimeError("proxy socks5h://user:secret@127.0.0.1:7890 failed")
        )
        self.assertNotIn("secret", message)
        self.assertIn("socks5h://***@127.0.0.1:7890", message)


if __name__ == "__main__":
    unittest.main()


class QueueCapacityRoutesTest(unittest.TestCase):
    """队列满与非法文件名的 HTTP 语义。"""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(
            main.app, raise_server_exceptions=False,
            headers={"X-WebUI-Request": "1"},
        )

    def test_download_returns_429_when_queue_full(self):
        with mock.patch.object(main.manager, "_trim_tasks", return_value=False):
            response = self.client.post(
                "/api/download",
                json={"url": "https://example.com/v", "format": "best"},
            )
        self.assertEqual(response.status_code, 429)
        self.assertIn("队列已满", response.json()["detail"])

    def test_files_null_byte_returns_404(self):
        # 回归：%00 曾让 Path.resolve() 抛 ValueError，接口变成 500
        response = self.client.get("/files/nope.mp4%00.jpg")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "文件不存在")

    def test_delete_null_byte_returns_404(self):
        response = self.client.delete("/api/files/nope.mp4%00.jpg")
        self.assertEqual(response.status_code, 404)
