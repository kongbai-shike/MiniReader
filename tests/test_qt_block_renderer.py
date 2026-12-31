"""Tests for QtBlockRenderer integration into ReaderView and MiniWindow."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from minireader.core.book_base import KIND_TEXT
from minireader.core.rich_content import ImageBlock, TextBlock, is_comic_chapter
from minireader.plugins.builtin.online_books.channels.base import ChannelError
from minireader.plugins.builtin.online_books.image_cache import ImageCacheStore

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from minireader.qt import QApplication, QBuffer, QByteArray, QColor, QImage, Qt  # noqa: E402
from minireader.ui.reader import ReaderView  # noqa: E402


def _make_png_bytes(width: int = 24, height: int = 16, color: str = "#336699") -> bytes:
    image = QImage(width, height, QImage.Format_RGB32)
    image.fill(QColor(color))
    buf = QByteArray()
    qbuf = QBuffer(buf)
    qbuf.open(QBuffer.WriteOnly)
    image.save(qbuf, "PNG")
    qbuf.close()
    return bytes(buf.data())


def _doc_image_formats(doc) -> list:
    found = []
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid() and frag.charFormat().isImageFormat():
                found.append(frag.charFormat().toImageFormat())
            it += 1
        block = block.next()
    return found


def _doc_block_formats(doc) -> list:
    out = []
    block = doc.begin()
    while block.isValid():
        out.append(block.blockFormat())
        block = block.next()
    return out


class _FakeHttp:
    def __init__(self, routes: dict[str, bytes], fail_urls: set[str] | None = None) -> None:
        self.routes = dict(routes)
        self.fail_urls = set(fail_urls or set())
        self.calls: list[str] = []

    def request_bytes_with_url(self, url: str, **kwargs) -> tuple[bytes, str]:
        self.calls.append(url)
        if url in self.fail_urls:
            raise ChannelError("boom", "network_error", "legado")
        if url not in self.routes:
            raise ChannelError("not found", "http_error", "legado")
        return self.routes[url], url


class QtBlockRendererTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])
        cls._png_a = _make_png_bytes(40, 20, "#aa3344")
        cls._png_b = _make_png_bytes(60, 30, "#225588")

    def setUp(self) -> None:
        self.view = ReaderView()
        self.view.resize(320, 480)

    def tearDown(self) -> None:
        self.view.deleteLater()

    def test_mixed_chapter_embeds_qtextimageformat_and_degrades_failed_image(self) -> None:
        from minireader.plugins.builtin.online_books.ui.block_renderer import QtBlockRenderer

        ok_url = "https://img.test/ok.png"
        bad_url = "https://img.test/bad.png"
        http = _FakeHttp({ok_url: self._png_a}, fail_urls={bad_url})
        with tempfile.TemporaryDirectory() as tmp:
            cache = ImageCacheStore(Path(tmp) / "cache")
            renderer = QtBlockRenderer(image_cache=cache, http_client=http)
            self.view.register_block_renderer(renderer)
            body = (
                "第一段正文\n"
                f'<img src="{ok_url}" alt="插图A">\n'
                f'<img src="{bad_url}">\n'
                "第二段正文"
            )
            self.view.set_chapter(body)

        doc = self.view.document()
        images = _doc_image_formats(doc)
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].toolTip(), "插图A")
        self.assertGreater(images[0].width(), 0)
        self.assertGreater(images[0].height(), 0)
        text = self.view.toPlainText()
        self.assertIn("第一段正文", text)
        self.assertIn("第二段正文", text)
        self.assertIn(f"[图片加载失败: {bad_url}]", text)
        self.assertEqual(set(http.calls), {ok_url, bad_url})

    def test_pure_comic_chapter_stacks_centered_panels_without_indent(self) -> None:
        from minireader.plugins.builtin.online_books.ui.block_renderer import QtBlockRenderer

        u1 = "https://img.test/p1.png"
        u2 = "https://img.test/p2.png"
        http = _FakeHttp({u1: self._png_a, u2: self._png_b})
        with tempfile.TemporaryDirectory() as tmp:
            cache = ImageCacheStore(Path(tmp) / "cache")
            renderer = QtBlockRenderer(image_cache=cache, http_client=http)
            self.view.register_block_renderer(renderer)
            self.view.set_chapter(f'<img src="{u1}">\n<img src="{u2}">')

        doc = self.view.document()
        images = _doc_image_formats(doc)
        self.assertEqual(len(images), 2)
        formats = _doc_block_formats(doc)
        self.assertEqual(len(formats), 2)
        for fmt in formats:
            self.assertEqual(fmt.alignment(), Qt.AlignHCenter)
            self.assertEqual(fmt.textIndent(), 0.0)

    def test_renderer_exception_falls_back_to_placeholder_text(self) -> None:
        def failing_renderer(view, blocks, **kwargs):
            view.setPlainText("HALF")
            raise RuntimeError("renderer crashed")

        self.view.register_block_renderer(failing_renderer)
        with self.assertLogs("minireader.ui.reader", level="ERROR"):
            self.view.set_chapter('正文\n<img src="https://img.test/x.png">')
        self.assertEqual(
            self.view.toPlainText(),
            "正文\n[图片加载失败: https://img.test/x.png]",
        )
        self.assertEqual(_doc_image_formats(self.view.document()), [])

    def test_unregistered_renderer_uses_plain_text_path_without_images(self) -> None:
        self.view.register_block_renderer(None)
        self.view.set_chapter("普通本地章节第一段\n第二段")
        self.assertEqual(self.view.toPlainText(), "普通本地章节第一段\n第二段")
        self.assertEqual(_doc_image_formats(self.view.document()), [])

    def test_window_sync_attaches_renderer_only_for_online_books(self) -> None:
        from minireader.ui.window import MiniWindow

        sentinel = object()
        fake_plugin = mock.Mock()
        fake_plugin.get_block_renderer.return_value = sentinel
        fake_record = mock.Mock(instance=fake_plugin)
        fake_manager = mock.Mock()
        fake_manager.get_plugin.return_value = fake_record

        dummy_win = mock.Mock()
        dummy_win._text_reader = self.view
        dummy_win.plugin_manager = fake_manager

        online_book = mock.Mock(id="ol:legado:123", is_local=False, channel_id="legado", kind=KIND_TEXT)
        MiniWindow._sync_online_block_renderer(dummy_win, online_book)
        self.assertIs(self.view.block_renderer(), sentinel)

        local_book = mock.Mock(spec=["id", "is_local", "kind"], id="local:abc", is_local=True, kind=KIND_TEXT)
        MiniWindow._sync_online_block_renderer(dummy_win, local_book)
        self.assertIsNone(self.view.block_renderer())


if __name__ == "__main__":
    unittest.main()
