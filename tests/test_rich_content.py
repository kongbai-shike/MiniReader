"""Tests for mixed text/image parsing, MD5 image cache and ReaderView block hook."""

from __future__ import annotations

import ast
import hashlib
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from minireader.core.rich_content import (
    ImageBlock,
    TextBlock,
    is_comic_chapter,
    parse_content_blocks,
    render_blocks_fallback,
)
from minireader.plugins.builtin.online_books.channels.base import ChannelError
from minireader.plugins.builtin.online_books.image_cache import (
    ImageCacheStore,
    image_cache_key,
)

ROOT = Path(__file__).resolve().parents[1]


class FakeBytesHttp:
    """Thread-safe fake HttpClient implementing request_bytes_with_url."""

    def __init__(
        self,
        routes: dict[str, bytes] | None = None,
        *,
        delay: float = 0.0,
        fail_urls: set[str] | None = None,
    ) -> None:
        self.routes = dict(routes or {})
        self.delay = delay
        self.fail_urls = set(fail_urls or set())
        self.calls: list[tuple[str, dict]] = []
        self._lock = threading.Lock()

    def request_bytes_with_url(
        self,
        url: str,
        *,
        headers: dict | None = None,
        channel_id: str | None = None,
        **kwargs,
    ) -> tuple[bytes, str]:
        with self._lock:
            self.calls.append((url, dict(headers or {})))
        if self.delay:
            time.sleep(self.delay)
        if url in self.fail_urls:
            raise ChannelError("simulated failure", "network_error", channel_id or "legado")
        if url not in self.routes:
            raise ChannelError(f"missing url: {url}", "http_error", channel_id or "legado")
        return self.routes[url], url


class RichContentStaticAndParseTests(unittest.TestCase):
    def test_no_qt_imports_and_core_stays_plugin_independent(self) -> None:
        core_path = ROOT / "minireader" / "core" / "rich_content.py"
        core_tree = ast.parse(core_path.read_text(encoding="utf-8"))
        for node in ast.walk(core_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], {"PySide6", "PyQt5", "PyQt6", "minireader"})
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], {"PySide6", "PyQt5", "PyQt6", "minireader"})

        cache_path = ROOT / "minireader" / "plugins" / "builtin" / "online_books" / "image_cache.py"
        cache_tree = ast.parse(cache_path.read_text(encoding="utf-8"))
        for node in ast.walk(cache_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], {"PySide6", "PyQt5", "PyQt6"})
            elif isinstance(node, ast.ImportFrom) and node.module:
                root_mod = node.module.split(".")[0]
                self.assertNotIn(root_mod, {"PySide6", "PyQt5", "PyQt6"})
                self.assertFalse(node.module.startswith("minireader.qt"))

    def test_parse_plain_text_and_empty(self) -> None:
        self.assertEqual(parse_content_blocks(""), [])
        self.assertEqual(parse_content_blocks("第一段\n第二段"), [TextBlock("第一段\n第二段")])
        self.assertFalse(is_comic_chapter([TextBlock("第一段")]))

    def test_parse_mixed_lines_data_src_and_data_original_verbatim(self) -> None:
        body = "\n".join(
            [
                "开篇第一行",
                "开篇第二行",
                '<img src="https://img.test/a.jpg?w=1&amp;h=2" alt="图A">',
                "中间过渡",
                '<img data-src="https://img.test/b.png" src="data:image/gif;base64,R0lGODlh">',
                '<img data-original="https://img.test/c.webp" />',
                '前文<img src="https://img.test/d.jpg">后文',
                "<img alt='no-url'>",
                "结尾",
            ]
        )
        blocks = parse_content_blocks(body)
        self.assertEqual(
            blocks,
            [
                TextBlock("开篇第一行\n开篇第二行"),
                ImageBlock(url="https://img.test/a.jpg?w=1&h=2", alt="图A"),
                TextBlock("中间过渡"),
                ImageBlock(url="https://img.test/b.png", alt=""),
                ImageBlock(url="https://img.test/c.webp", alt=""),
                TextBlock("前文"),
                ImageBlock(url="https://img.test/d.jpg", alt=""),
                TextBlock("后文\n结尾"),
            ],
        )
        self.assertFalse(is_comic_chapter(blocks))

    def test_parse_pure_comic_chapter_and_fallback_text(self) -> None:
        body = '\n<img src="https://img.test/1.jpg">\n  \n<img data-src="https://img.test/2.jpg">\n'
        blocks = parse_content_blocks(body)
        self.assertTrue(is_comic_chapter(blocks))
        self.assertEqual(
            blocks,
            [
                ImageBlock(url="https://img.test/1.jpg"),
                ImageBlock(url="https://img.test/2.jpg"),
            ],
        )
        self.assertEqual(
            render_blocks_fallback(blocks),
            "[图片加载失败: https://img.test/1.jpg]\n[图片加载失败: https://img.test/2.jpg]",
        )


class ImageCacheStoreTests(unittest.TestCase):
    def test_md5_cache_hit_and_ttl_expiry(self) -> None:
        now = [1000.0]
        url = "https://img.test/panel-1.png"
        http = FakeBytesHttp({url: b"\x89PNG\r\n\x1a\npanel1"})
        with tempfile.TemporaryDirectory() as tmp:
            store = ImageCacheStore(
                Path(tmp) / "cache",
                http_client=http,
                ttl_seconds=60.0,
                clock=lambda: now[0],
            )
            first = store.fetch(url, headers={"Referer": "https://origin.test/"})
            self.assertEqual(first.error, "")
            self.assertIsNotNone(first.local_path)
            expected_md5 = hashlib.md5(url.encode("utf-8")).hexdigest()
            self.assertEqual(image_cache_key(url), expected_md5)
            self.assertEqual(Path(first.local_path).name, f"{expected_md5}.img")
            self.assertEqual(Path(first.local_path).read_bytes(), b"\x89PNG\r\n\x1a\npanel1")
            self.assertEqual(len(http.calls), 1)
            self.assertEqual(http.calls[0][1], {"Referer": "https://origin.test/"})

            # Still fresh -> cache hit, no HTTP call.
            now[0] = 1030.0
            second = store.fetch(url)
            self.assertEqual(second.local_path, first.local_path)
            self.assertEqual(len(http.calls), 1)

            # Expired -> re-fetched.
            now[0] = 1061.0
            third = store.fetch(url)
            self.assertEqual(third.error, "")
            self.assertEqual(len(http.calls), 2)

    def test_concurrent_requests_are_deduplicated(self) -> None:
        url = "https://img.test/shared.jpg"
        http = FakeBytesHttp({url: b"shared-bytes"}, delay=0.08)
        with tempfile.TemporaryDirectory() as tmp:
            store = ImageCacheStore(Path(tmp) / "cache", http_client=http)
            results: list[ImageBlock] = []
            lock = threading.Lock()
            barrier = threading.Barrier(6)

            def worker() -> None:
                barrier.wait()
                item = store.fetch(url)
                with lock:
                    results.append(item)

            threads = [threading.Thread(target=worker) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

            self.assertEqual(len(results), 6)
            self.assertEqual(len(http.calls), 1)
            paths = {r.local_path for r in results}
            self.assertEqual(len(paths), 1)
            self.assertTrue(all(r.error == "" for r in results))

    def test_failure_degrades_per_block_without_breaking_chapter(self) -> None:
        ok_url = "https://img.test/ok.jpg"
        bad_url = "https://img.test/bad.jpg"
        http = FakeBytesHttp({ok_url: b"ok-data"}, fail_urls={bad_url})
        blocks = [
            TextBlock("第一段"),
            ImageBlock(url=ok_url),
            ImageBlock(url=bad_url),
            ImageBlock(url="file:///etc/passwd"),
            TextBlock("最后一段"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = ImageCacheStore(Path(tmp) / "cache", http_client=http)
            resolved = store.resolve_blocks(blocks, max_workers=2)
        self.assertEqual(resolved[0], TextBlock("第一段"))
        self.assertIsNotNone(resolved[1].local_path)
        self.assertEqual(resolved[1].error, "")
        self.assertIsNone(resolved[2].local_path)
        self.assertIn("simulated failure", resolved[2].error)
        self.assertEqual(resolved[3].error, "unsupported_scheme")
        self.assertEqual(resolved[4], TextBlock("最后一段"))

    def test_max_bytes_eviction_removes_oldest_image(self) -> None:
        u1 = "https://img.test/1.bin"
        u2 = "https://img.test/2.bin"
        http = FakeBytesHttp({u1: b"a" * 10, u2: b"b" * 10})
        with tempfile.TemporaryDirectory() as tmp:
            store = ImageCacheStore(Path(tmp) / "cache", http_client=http, max_bytes=12)
            p1 = Path(store.fetch(u1).local_path)
            os.utime(p1, (100, 100))
            p2 = Path(store.fetch(u2).local_path)
            self.assertFalse(p1.exists())
            self.assertTrue(p2.exists())


class ReaderViewBlockRendererTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from minireader.qt import QtWidgets

        cls._app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self) -> None:
        from minireader.ui.reader import ReaderView

        self.view = ReaderView()

    def tearDown(self) -> None:
        self.view.deleteLater()

    def test_unregistered_renderer_degrades_mixed_and_comic_chapters(self) -> None:
        self.view.set_chapter('正文A\n<img src="https://img.test/1.jpg">\n正文B')
        self.assertEqual(
            self.view.toPlainText(),
            "正文A\n[图片加载失败: https://img.test/1.jpg]\n正文B",
        )
        self.view.set_chapter('<img src="https://img.test/p1.jpg">\n<img src="https://img.test/p2.jpg">')
        self.assertEqual(
            self.view.toPlainText(),
            "[图片加载失败: https://img.test/p1.jpg]\n[图片加载失败: https://img.test/p2.jpg]",
        )

    def test_registered_renderer_handles_mixed_and_comic_or_falls_back(self) -> None:
        seen = []

        def custom_renderer(view, blocks, *, offset=0, at_end=False, char_offset=None):
            seen.append((is_comic_chapter(blocks), blocks))
            view.setPlainText(f"CUSTOM:{len(blocks)}")
            return True

        self.view.register_block_renderer(custom_renderer)
        self.assertIs(self.view.block_renderer(), custom_renderer)

        # Plain text fast path does not call renderer.
        self.view.set_chapter("纯文本章节")
        self.assertEqual(seen, [])
        self.assertEqual(self.view.toPlainText(), "纯文本章节")

        # Mixed chapter.
        self.view.set_chapter('段1\n<img src="https://img.test/x.jpg">')
        self.assertEqual(self.view.toPlainText(), "CUSTOM:2")
        self.assertFalse(seen[-1][0])

        # Pure comic chapter.
        self.view.set_chapter('<img src="https://img.test/only.jpg">')
        self.assertEqual(self.view.toPlainText(), "CUSTOM:1")
        self.assertTrue(seen[-1][0])

        # Object renderer returning False degrades cleanly.
        class DeclineRenderer:
            def render(self, view, blocks, **kwargs):
                return False

        self.view.register_block_renderer(DeclineRenderer())
        self.view.set_chapter('文\n<img src="https://img.test/f.jpg">')
        self.assertEqual(self.view.toPlainText(), "文\n[图片加载失败: https://img.test/f.jpg]")

        # Renderer raising exception degrades cleanly.
        def boom_renderer(view, blocks, **kwargs):
            view.setPlainText("PARTIAL")
            raise RuntimeError("boom")

        self.view.register_block_renderer(boom_renderer)
        with self.assertLogs("minireader.ui.reader", level="ERROR"):
            self.view.set_chapter('稳\n<img src="https://img.test/e.jpg">')
        self.assertEqual(self.view.toPlainText(), "稳\n[图片加载失败: https://img.test/e.jpg]")


if __name__ == "__main__":
    unittest.main()
