"""在线书源渠道与合规内置渠道的单元测试（不依赖 Qt / 网络）。"""

from __future__ import annotations

import ast
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from minireader.plugins.base import PluginContext
from minireader.plugins.builtin.online_books import (
    OnlineBook,
    OnlineBookMeta,
    OnlineChapter,
    OnlineBooksPlugin,
    OnlineShelfStore,
    make_online_book_id,
)
from minireader.plugins.builtin.online_books.channels import (
    ChannelAdapter,
    ChannelCapabilities,
    ChannelError,
    ChannelHealth,
    ChannelManager,
    ChannelManifest,
    CustomJsonAdapter,
    GutendexAdapter,
    QidianPlaceholderAdapter,
    build_custom_json_manifest,
    build_gutendex_manifest,
    build_qidian_manifest,
    split_plain_text,
)
from minireader.plugins.builtin.online_books.channels.gutendex import DEFAULT_BASE_URL
from minireader.plugins.builtin.online_books.channels.qidian_placeholder import (
    COMPLIANCE_NOTE as QIDIAN_NOTE,
)

BASE = Path(__file__).resolve().parents[1]
PKG = BASE / "minireader" / "plugins" / "builtin" / "online_books"


class FakeHttp:
    """按 URL 路由的 HTTP 替身：记录调用并返回预设 JSON / 文本。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.json_routes: dict[str, Any] = {}
        self.text_routes: dict[str, Any] = {}
        self.json_routes["default"] = {"results": []}
        self.text_routes["default"] = ""

    def _key(self, url: str, params: dict | None) -> str:
        key = url
        if params and "q" in params:
            key = url + "|q=" + str(params["q"])
        return key

    def get_json(self, url: str, *, params: dict | None = None, channel_id: str = "", **kwargs: Any) -> Any:
        self.calls.append(("json", url, dict(params or {}) or None))
        value = self.json_routes.get(self._key(url, params), self.json_routes.get(url, self.json_routes["default"]))
        if isinstance(value, Exception):
            raise value
        return value

    def get_text(self, url: str, *, params: dict | None = None, channel_id: str = "", **kwargs: Any) -> str:
        self.calls.append(("text", url, dict(params or {}) or None))
        value = self.text_routes.get(self._key(url, params), self.text_routes.get(url, self.text_routes["default"]))
        if isinstance(value, Exception):
            raise value
        return value

    def get_bytes(self, url: str, *, params: dict | None = None, channel_id: str = "", **kwargs: Any) -> bytes:
        self.calls.append(("bytes", url, dict(params or {}) or None))
        return b"cover"


def item(book_id: int = 1342) -> dict:
    return {
        "id": book_id,
        "title": "Pride and Prejudice",
        "authors": [{"name": "Jane Austen"}, {"name": "Second Author"}],
        "subjects": ["Romance", "Fiction"],
        "bookshelves": ["Best Books Ever Listings"],
        "summaries": ["A classic novel."],
        "formats": {
            "text/plain; charset=utf-8": f"https://www.gutenberg.org/files/{book_id}/{book_id}-0.txt",
            "text/html": f"https://www.gutenberg.org/files/{book_id}/{book_id}-h.html",
            "image/jpeg": f"https://www.gutenberg.org/cache/epub/{book_id}/pg{book_id}.cover.jpg",
            "image/png": f"https://www.gutenberg.org/cache/epub/{book_id}/pg{book_id}.cover.png",
        },
        "copyright": False,
        "download_count": 999,
    }


class ChannelManifestTests(unittest.TestCase):
    def test_gutendex_manifest(self) -> None:
        m = build_gutendex_manifest()
        self.assertEqual(m.id, "gutendex")
        self.assertTrue(m.available)
        self.assertTrue(m.capabilities.search)
        self.assertTrue(m.capabilities.search_by_author)
        self.assertTrue(m.capabilities.toc)
        self.assertTrue(m.capabilities.chapter_content)
        self.assertTrue(m.capabilities.cover)
        self.assertFalse(m.capabilities.latest_chapter)
        self.assertEqual(m.config_schema["base_url"]["default"], DEFAULT_BASE_URL)
        self.assertTrue(m.config_schema["base_url"]["required"])

    def test_qidian_placeholder(self) -> None:
        m = build_qidian_manifest()
        self.assertEqual(m.id, "qidian")
        self.assertFalse(m.available)
        self.assertTrue(m.capabilities.requires_auth)
        self.assertIn("商业版权平台", m.compliance_note)
        self.assertIn("待官方合规接入", m.compliance_note)
        adapter = QidianPlaceholderAdapter()
        self.assertEqual(adapter.manifest.id, m.id)
        self.assertFalse(adapter.manifest.available)
        self.assertEqual(adapter.manifest.compliance_note, m.compliance_note)
        self.assertEqual(adapter.health_check().status, "unavailable")
        self.assertFalse(adapter.health_check().ok)
        for call in (
            lambda: adapter.search("斗破苍穹"),
            lambda: adapter.get_book_detail("123"),
            lambda: adapter.get_chapters("123"),
            lambda: adapter.get_chapter_content("123", "1"),
        ):
            with self.assertRaises(ChannelError) as cm:
                call()
            self.assertEqual(cm.exception.code, "unavailable")
        src = (PKG / "channels" / "qidian_placeholder.py").read_text(encoding="utf-8")
        self.assertNotIn("https://", src)
        self.assertNotIn("http://", src)
        self.assertNotIn("qidian.com", src)

    def test_custom_json_manifest_and_schema(self) -> None:
        m = build_custom_json_manifest()
        self.assertEqual(m.id, "custom_json")
        self.assertTrue(m.available)
        self.assertIn("base_url", m.config_schema)
        self.assertTrue(m.config_schema["base_url"]["required"])
        self.assertFalse(m.config_schema["base_url"]["secret"])
        self.assertTrue(m.capabilities.cover)
        self.assertFalse(m.capabilities.latest_chapter)

    def test_manifest_roundtrip_and_health_dict(self) -> None:
        m = build_gutendex_manifest()
        raw = m.as_dict()
        self.assertEqual(raw["id"], "gutendex")
        self.assertFalse(raw["capabilities"]["requires_auth"])
        self.assertTrue(raw["capabilities"]["search"])
        self.assertTrue(ChannelCapabilities(**raw["capabilities"]).search)
        self.assertEqual(ChannelHealth(False, "disabled", "x", 12).as_dict(),
                         {"ok": False, "status": "disabled", "message": "x", "latency_ms": 12})
        self.assertFalse(ChannelHealth(False, "disabled").ok)

    def test_no_qt_imports_in_online_books(self) -> None:
        forbidden = {"PySide6", "PyQt5", "PyQt6", "qtpy"}
        files = list(PKG.rglob("*.py"))
        self.assertTrue(files)
        # The on-demand online_books/ui/ package is the only Qt-aware slice.
        # Guard all remaining channels, models, stores and non-UI modules.
        non_ui_files = [path for path in files if "ui" not in path.relative_to(PKG).parts]
        self.assertTrue(non_ui_files)
        for path in non_ui_files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name.split(".")[0], forbidden, path)
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    self.assertNotIn(module.split(".")[0], forbidden, path)
                    self.assertFalse(module.startswith("minireader.qt"), path)

    def test_builtin_sources_have_no_account_bypass(self) -> None:
        for name in ("gutendex.py", "custom_json.py", "qidian_placeholder.py", "manager.py", "base.py"):
            src = (PKG / "channels" / name).read_text(encoding="utf-8").lower()
            for bad in ("user-agent-mozilla", "selenium", "webdriver", "captcha", "cookies.txt"):
                self.assertNotIn(bad, src, (name, bad))


class GutendexAdapterTests(unittest.TestCase):
    def make(self) -> tuple[GutendexAdapter, FakeHttp]:
        http = FakeHttp()
        adapter = GutendexAdapter(http_client=http)
        adapter.initialise({"base_url": "https://mirror.example/"})
        return adapter, http

    def test_search_by_title_and_author(self) -> None:
        adapter, http = self.make()
        http.json_routes["https://mirror.example/books"] = {"count": 1, "results": [item()]}
        results = adapter.search("pride", by="title")
        self.assertEqual(len(results), 1)
        meta = results[0]
        self.assertEqual(meta.id, make_online_book_id("gutendex", "1342"))
        self.assertEqual(meta.channel_id, "gutendex")
        self.assertEqual(meta.title, "Pride and Prejudice")
        self.assertEqual(meta.author, "Jane Austen, Second Author")
        self.assertEqual(meta.status, "公有领域")
        self.assertIn("cover.jpg", meta.cover_url)
        self.assertEqual(meta.intro, "A classic novel.")
        self.assertIn("Best Books Ever Listings", meta.category)
        self.assertEqual(meta.latest_chapter, "")
        self.assertEqual(http.calls[-1][2], {"page": 1, "search": "pride"})
        adapter.search("austen", by="author", page=2)
        self.assertEqual(http.calls[-1][2], {"page": 2, "search": "author:austen"})

    def test_validation_and_errors(self) -> None:
        adapter, http = self.make()
        with self.assertRaises(ChannelError) as cm:
            adapter.search("   ")
        self.assertEqual(cm.exception.code, "invalid_argument")
        with self.assertRaises(ChannelError) as cm:
            adapter.search("x", by="isbn")
        self.assertEqual(cm.exception.code, "invalid_argument")
        with self.assertRaises(ChannelError) as cm:
            adapter.search("x", page=0)
        self.assertEqual(cm.exception.code, "invalid_argument")
        with self.assertRaises(ChannelError):
            GutendexAdapter().initialise({"base_url": "file:///etc/passwd"})
        http.json_routes["https://mirror.example/books"] = {"results": "oops"}
        with self.assertRaises(ChannelError) as cm:
            adapter.search("x")
        self.assertEqual(cm.exception.code, "invalid_response")
        http.json_routes["https://mirror.example/books"] = {"results": [{"title": "no id"}]}
        with self.assertRaises(ChannelError) as cm:
            adapter.search("x")
        self.assertEqual(cm.exception.code, "invalid_response")

    def test_plain_text_chapters_and_content(self) -> None:
        adapter, http = self.make()
        book = item()
        http.json_routes["https://mirror.example/books/1342"] = book
        http.json_routes["https://mirror.example/books"] = {"results": [book]}
        text = (
            "The Project Gutenberg eBook of Pride\r\n"
            "*** START OF THE PROJECT GUTENBERG EBOOK PRIDE ***\r\n"
            "CHAPTER I\r\n\r\nIt is a truth universally acknowledged.\r\n\r\n"
            "CHAPTER II\r\n\r\nMr. Bennett replied.\r\n"
            "*** END OF THE PROJECT GUTENBERG EBOOK PRIDE ***\r\n"
            "License footer."
        )
        http.text_routes[book["formats"]["text/plain; charset=utf-8"]] = text
        detail = adapter.get_book_detail("1342")
        self.assertEqual(detail.title, "Pride and Prejudice")
        chapters = adapter.get_chapters("1342")
        self.assertEqual([c.title for c in chapters], ["CHAPTER I", "CHAPTER II"])
        self.assertEqual([c.index for c in chapters], [0, 1])
        self.assertEqual(adapter.get_chapter_content("1342", chapters[0].chapter_id),
                         "It is a truth universally acknowledged.")
        self.assertIn("Mr. Bennett replied.", adapter.get_chapter_content("1342", chapters[1].chapter_id))
        self.assertNotIn("License footer", adapter.get_chapter_content("1342", chapters[0].chapter_id))
        self.assertIn("text", [c[0] for c in http.calls])
        with self.assertRaises(ChannelError) as cm:
            adapter.get_chapter_content("1342", "99")
        self.assertEqual(cm.exception.code, "chapter_not_found")

    def test_chinese_headings_and_no_heading_fallback(self) -> None:
        text = "第一章 初见\n内容甲\n第二章 再会\n内容乙"
        chapters, bodies = split_plain_text(text)
        self.assertEqual([c.title for c in chapters], ["第一章 初见", "第二章 再会"])
        self.assertIn("内容甲", bodies[chapters[0].chapter_id])
        self.assertNotIn("内容乙", bodies[chapters[0].chapter_id])
        plain = "甲" * 9000
        chapters, bodies = split_plain_text(plain)
        self.assertGreater(len(chapters), 1)
        self.assertEqual("".join(bodies[c.chapter_id] for c in chapters).replace("\n", ""), plain)
        self.assertTrue(all(c.title for c in chapters))
        short = "只有一段。"
        chs, bds = split_plain_text(short)
        self.assertEqual(len(chs), 1)
        self.assertEqual(bds[chs[0].chapter_id], short)
        with self.assertRaises(ChannelError):
            split_plain_text("   ")

    def test_health_unconfigured(self) -> None:
        adapter = GutendexAdapter()
        health = adapter.health_check()
        self.assertFalse(health.ok)
        self.assertEqual(health.status, "unconfigured")
        self.assertTrue(build_custom_json_manifest().available)


class CustomJsonAdapterTests(unittest.TestCase):
    def make(self) -> tuple[CustomJsonAdapter, FakeHttp]:
        http = FakeHttp()
        adapter = CustomJsonAdapter(http_client=http)
        adapter.initialise({"base_url": "http://127.0.0.1:9876/custom/"})
        return adapter, http

    def test_unconfigured_health_and_bad_url(self) -> None:
        adapter, _ = self.make()
        raw = CustomJsonAdapter()
        self.assertEqual(raw.health_check().status, "unconfigured")
        self.assertFalse(raw.health_check().ok)
        self.assertEqual(raw.health_check().latency_ms, 0)
        with self.assertRaises(ChannelError):
            raw.search("x")
        with self.assertRaises(ChannelError) as cm:
            raw.initialise({"base_url": "ftp://example.com"})
        self.assertEqual(cm.exception.code, "invalid_config")
        with self.assertRaises(ChannelError):
            adapter.search("")

    def test_search_detail_toc_content(self) -> None:
        adapter, http = self.make()
        http.json_routes["http://127.0.0.1:9876/custom/search"] = {
            "data": [{"id": "b1", "name": "星海", "author": "甲", "cover": "/img/b1.jpg", "intro": "简介", "tags": ["科幻"]}]
        }
        result = adapter.search("星海", by="author", page=3)[0]
        self.assertEqual(http.calls[-1][2], {"q": "星海", "by": "author", "page": 3})
        self.assertEqual(result.title, "星海")
        self.assertEqual(result.author, "甲")
        self.assertEqual(result.cover_url, "http://127.0.0.1:9876/img/b1.jpg")
        self.assertEqual(result.category, "科幻")
        self.assertEqual(result.id, make_online_book_id("custom_json", "b1"))
        http.json_routes["http://127.0.0.1:9876/custom/books/b1"] = {
            "book": {"book_id": "b1", "title": "星海详情", "writer": "乙", "description": "长简介"}
        }
        meta = adapter.get_book_detail("b1")
        self.assertEqual((meta.title, meta.author, meta.intro), ("星海详情", "乙", "长简介"))
        http.json_routes["http://127.0.0.1:9876/custom/books/b1/chapters"] = {
            "chapters": [{"cid": "c1", "name": "序章", "vip": 1}, {"id": "c2", "title": "第一章"}]
        }
        toc = adapter.get_chapters("b1")
        self.assertEqual([(c.chapter_id, c.title, c.is_vip) for c in toc], [("c1", "序章", True), ("c2", "第一章", False)])
        http.text_routes["http://127.0.0.1:9876/custom/books/b1/chapters/c1"] = "正文一"
        http.text_routes["http://127.0.0.1:9876/custom/books/b1/chapters/c2"] = json.dumps({"data": {"content": ["行一", "行二"]}})
        self.assertEqual(adapter.get_chapter_content("b1", "c1"), "正文一")
        self.assertEqual(adapter.get_chapter_content("b1", "c2"), "行一\n\n行二")
        http.text_routes["http://127.0.0.1:9876/custom/books/b1/chapters/c1"] = "  \n"
        with self.assertRaises(ChannelError) as cm:
            adapter.get_chapter_content("b1", "c1")
        self.assertEqual(cm.exception.code, "empty_content")

    def test_bad_payloads_and_unsupported(self) -> None:
        adapter, http = self.make()
        http.json_routes["http://127.0.0.1:9876/custom/search"] = {"results": "nope"}
        with self.assertRaises(ChannelError):
            adapter.search("x")
        http.json_routes["http://127.0.0.1:9876/custom/books/b1"] = {"data": "bad"}
        with self.assertRaises(ChannelError):
            adapter.get_book_detail("b1")
        http.json_routes["http://127.0.0.1:9876/custom/books/b1/chapters"] = {"items": [{"id": "c1"}, {"id": "c1"}]}
        with self.assertRaises(ChannelError) as cm:
            adapter.get_chapters("b1")
        self.assertEqual(cm.exception.code, "invalid_response")
        with self.assertRaises(ChannelError) as cm:
            adapter.get_latest_chapter("b1")
        self.assertEqual(cm.exception.code, "not_supported")

    def test_cover_bytes_and_validation(self) -> None:
        adapter, http = self.make()
        self.assertEqual(adapter.get_cover("http://127.0.0.1:9876/img/a.jpg"), b"cover")
        self.assertIsNone(adapter.get_cover(""))
        meta = OnlineBookMeta(channel_id="custom_json", remote_id="b", title="t", cover_url="http://x/c.jpg")
        self.assertEqual(adapter.get_cover(meta), b"cover")
        http.json_routes["http://127.0.0.1:9876/custom/books"] = {"results": []}
        with self.assertRaises(ChannelError):
            adapter.get_book_detail("")
        with self.assertRaises(ChannelError):
            adapter.get_chapter_content("b", "")


class ChannelManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "data"
        self.http = FakeHttp()
        self.mgr = self._make()

    def _make(self, *, disable_legado: bool = True) -> ChannelManager:
        mgr = ChannelManager(self.dir, http_client=self.http)
        self.addCleanup(self._close_manager, mgr)
        if disable_legado and mgr.is_enabled("legado"):
            mgr.disable_channel("legado")
        return mgr

    @staticmethod
    def _close_manager(mgr: ChannelManager) -> None:
        try:
            mgr.close()
        except Exception:
            pass

    def test_defaults_listing_and_compliance(self) -> None:
        mgr = self._make(disable_legado=False)
        self.assertTrue(mgr.enable_channel("legado"))
        listing = {c["id"]: c for c in mgr.list_channels()}
        self.assertEqual(set(listing), {"gutendex", "custom_json", "qidian", "legado"})
        self.assertEqual(listing["legado"]["enabled"], True)
        self.assertEqual(listing["legado"]["health"]["status"], "ok")
        self.assertEqual(listing["gutendex"]["enabled"], False)
        self.assertEqual(listing["gutendex"]["health"]["status"], "disabled")
        self.assertEqual(listing["gutendex"]["health"]["latency_ms"], 0)
        self.assertEqual(listing["custom_json"]["health"]["status"], "disabled")
        q = listing["qidian"]
        self.assertEqual(q["enabled"], False)
        self.assertEqual(q["health"]["status"], "unavailable")
        self.assertFalse(q["available"])
        self.assertTrue(q["capabilities"]["requires_auth"])
        self.assertIn("待官方合规接入", q["last_error"])
        self.assertFalse(self.mgr.enable_channel("qidian"))
        self.assertFalse(q["available"])
        self.assertTrue(q["capabilities"]["requires_auth"])
        self.assertIsNone(self.mgr.get_channel("missing"))
        self.assertEqual(
            [c["id"] for c in mgr.list_channels(include_disabled=False)], ["legado"]
        )

    def test_enable_disable_persist_and_reload(self) -> None:
        self.assertTrue(self.mgr.enable_channel("gutendex"))
        self.assertTrue(self.mgr.is_enabled("gutendex"))
        rec = self.mgr.get_channel("gutendex")
        self.assertEqual(rec.health.status, "ok")
        self.assertEqual(rec.manifest.id, "gutendex")
        state_path = self.dir / "channels_state.json"
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertTrue(raw["channels"]["gutendex"]["enabled"])
        self.assertTrue(self.mgr.disable_channel("gutendex"))
        self.assertFalse(self.mgr.disable_channel("nope"))
        self.assertFalse(self.mgr.enable_channel("missing"))
        self.mgr.enable_channel("gutendex")
        again = self._make()
        self.assertTrue(again.is_enabled("gutendex"))
        self.assertEqual(again.get_channel("gutendex").health.status, "ok")
        self.assertFalse(again.enable_channel("qidian"))
        # 损坏状态文件不能导致崩溃。
        state_path.write_text("{broken", encoding="utf-8")
        recovered = self._make()
        self.assertFalse(recovered.is_enabled("gutendex"))
        self.assertTrue(recovered.load_errors)

    def test_configure_missing_and_invalid(self) -> None:
        self.assertFalse(self.mgr.enable_channel("custom_json"))
        rec = self.mgr.get_channel("custom_json")
        self.assertIn("base_url", rec.last_error)
        self.assertEqual(rec.health.status, "error")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.configure_channel("nope", {"base_url": "http://x"})
        self.assertEqual(cm.exception.code, "channel_not_found")
        with self.assertRaises(ChannelError):
            self.mgr.configure_channel("custom_json", {"base_url": "javascript:alert(1)"})
        self.assertEqual(self.mgr.get_channel("custom_json").init_error, "")
        self.assertTrue(self.mgr.configure_channel("custom_json", {"base_url": "http://127.0.0.1:9999/custom"}))
        self.assertTrue(self.mgr.enable_channel("custom_json"))
        self.assertIn("custom", self.mgr.get_channel("custom_json").config["base_url"])
        self.assertTrue(self.mgr.configure_channel("custom_json", {"base_url": "http://127.0.0.1:9999/other"}, enabled=False))
        self.assertFalse(self.mgr.is_enabled("custom_json"))
        with self.assertRaises(ChannelError):
            self.mgr.configure_channel("custom_json", {"base_url": "bad://url"})
        self.assertEqual(self.mgr.get_channel("custom_json").config["base_url"], "http://127.0.0.1:9999/other")

    def test_config_secret_masking(self) -> None:
        self.assertTrue(self.mgr.configure_channel("custom_json", {
            "base_url": "http://127.0.0.1:9999/custom", "token": "super-secret-token", "cookie": "session=abc"
        }))
        public = {c["id"]: c for c in self.mgr.list_channels()}["custom_json"]
        self.assertEqual(public["config"]["token"], "******")
        self.assertEqual(public["config"]["cookie"], "******")
        self.assertNotIn("super-secret-token", json.dumps(public))
        # 回写公共快照里的掩码不会把真实密钥覆盖成星号。
        self.assertTrue(self.mgr.configure_channel("custom_json", {"base_url": "http://127.0.0.1:9999/custom", "token": "******"}))
        rec = self.mgr.get_channel("custom_json")
        self.assertEqual(rec.config["token"], "super-secret-token")
        self.assertEqual(rec.adapter.config["token"], "super-secret-token")
        state = (self.dir / "channels_state.json").read_text(encoding="utf-8")
        self.assertIn("super-secret-token", state)

    def test_gutendex_search_and_error_isolation(self) -> None:
        self.assertTrue(self.mgr.enable_channel("gutendex"))
        base = "https://gutendex.com"
        self.http.json_routes[f"{base}/books"] = {"results": [item()]}
        results = self.mgr.search("pride")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].channel_id, "gutendex")
        # 缓存命中不会重复请求。
        count = len(self.http.calls)
        self.assertEqual(len(self.mgr.search("pride")), 1)
        self.assertEqual(len(self.http.calls), count)
        self.assertEqual(len(self.mgr.search("pride", use_cache=False)), 1)
        self.assertGreater(len(self.http.calls), count)
        # 单渠道失败 -> 错误记录，不向上抛出（因为只有这一个渠道时会抛它自己）。
        self.http.json_routes[f"{base}/books"] = {"results": "broken"}
        with self.assertRaises(ChannelError) as cm:
            self.mgr.search("pride", use_cache=False)
        self.assertEqual(cm.exception.code, "invalid_response")
        rec = self.mgr.get_channel("gutendex")
        self.assertEqual(rec.health.status, "error")
        self.assertTrue(rec.last_error)
        self.assertEqual(rec.enabled, True)

    def test_search_by_author_and_validation(self) -> None:
        self.assertTrue(self.mgr.enable_channel("gutendex"))
        self.http.json_routes["https://gutendex.com/books"] = {"results": [item(11)]}
        res = self.mgr.search("austen", by="author")
        self.assertEqual([r.channel_id for r in res], ["gutendex"])
        self.assertEqual(self.http.calls[-1][2]["search"], "author:austen")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.search("  ")
        self.assertEqual(cm.exception.code, "invalid_argument")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.search("x", by="subject")
        self.assertEqual(cm.exception.code, "invalid_argument")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.search("x", page=0)
        self.assertEqual(cm.exception.code, "invalid_argument")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.search("x", channel_ids="not-a-channel")
        self.assertEqual(cm.exception.code, "channel_not_found")
        self.mgr.disable_channel("gutendex")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.search("x")
        self.assertEqual(cm.exception.code, "no_enabled_channels")
        self.assertTrue(self.mgr.disable_channel("qidian"))
        self.assertTrue(self.mgr.enable_channel("gutendex"))
        mixed = self.mgr.search("x", channel_ids=["qidian", "gutendex"])
        self.assertEqual([r.channel_id for r in mixed], ["gutendex"])
        self.assertFalse(self.mgr.get_channel("qidian").enabled)
        self.assertEqual(self.mgr.get_channel("gutendex").health.status, "ok")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.search("x", channel_ids=["qidian"])
        self.assertEqual(cm.exception.code, "unavailable")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.search("x", channel_ids=[])
        self.assertEqual(cm.exception.code, "no_enabled_channels")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.search("x", channel_ids=123)
        self.assertEqual(cm.exception.code, "invalid_argument")

    def test_search_multi_channel_partial_failure_and_filter(self) -> None:
        user_file = self.dir / "channels" / "demo.py"
        user_file.parent.mkdir(parents=True, exist_ok=True)
        user_file.write_text(_DEMO_USER_MODULE, encoding="utf-8")
        mgr = self._make()
        self.assertTrue(mgr.enable_channel("gutendex"))
        self.assertTrue(mgr.enable_channel("user_demo"))
        self.http.json_routes["https://gutendex.com/books"] = ChannelError("上游超时", "timeout", "gutendex")
        results = mgr.search("星", channel_ids=["user_demo", "gutendex"])
        self.assertEqual({r.channel_id for r in results}, {"user_demo"})
        self.assertEqual(mgr.get_channel("gutendex").health.status, "error")
        gut = mgr.get_channel("gutendex")
        self.assertEqual(gut.last_error, "上游超时")
        # 显式单个渠道失败 -> 抛出该渠道自己的错误。
        with self.assertRaises(ChannelError) as cm:
            mgr.search("另一个词", channel_ids=["gutendex"])
        self.assertEqual(cm.exception.code, "timeout")
        self.http.json_routes["https://gutendex.com/books"] = {"results": []}
        self.assertEqual([r.title for r in mgr.search("星", channel_ids=["gutendex", "user_demo"])], ["星 的搜索结果"])
        self.assertEqual(mgr.get_channel("gutendex").health.status, "ok")
        self.assertEqual(mgr.get_channel("gutendex").last_error, "")

    def test_detail_chapters_content_and_cache(self) -> None:
        self.assertTrue(self.mgr.enable_channel("gutendex"))
        book = item()
        self.http.json_routes["https://gutendex.com/books/1342"] = book
        self.http.text_routes[book["formats"]["text/plain; charset=utf-8"]] = "CHAPTER I\nAlpha\nCHAPTER II\nBeta"
        detail = self.mgr.get_book_detail("gutendex", "1342")
        self.assertEqual(detail.title, "Pride and Prejudice")
        toc = self.mgr.get_chapters("gutendex", "1342")
        self.assertEqual([c.title for c in toc], ["CHAPTER I", "CHAPTER II"])
        cid = detail.id
        self.assertEqual(self.mgr.get_chapter_content("gutendex", "1342", toc[0].chapter_id), "Alpha")
        self.assertEqual(self.mgr.get_chapter_content("gutendex", "1342", toc[1].chapter_id), "Beta")
        self.assertEqual(self.mgr.get_chapters("gutendex", "1342"), toc)
        cached = self.mgr.cache.get_chapter(cid, toc[0].chapter_id)
        self.assertEqual(cached, "Alpha")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.get_chapter_content("gutendex", "1342", "nope")
        self.assertEqual(cm.exception.code, "chapter_not_found")
        self.assertEqual(self.mgr.get_channel("gutendex").health.status, "error")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.get_book_detail("qidian", "1")
        self.assertEqual(cm.exception.code, "unavailable")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.get_book_detail("gutendex", "  ")
        self.assertEqual(cm.exception.code, "invalid_argument")

    def test_path_traversal_channel_ids_rejected(self) -> None:
        for bad in ("../evil", "..\\evil", "a/b"):
            with self.assertRaises(ChannelError) as cm:
                self.mgr.get_book_detail(bad, "1")
            self.assertEqual(cm.exception.code, "channel_not_found")
            with self.assertRaises(ChannelError):
                self.mgr.configure_channel(bad, {})
        with self.assertRaises(ChannelError):
            self.mgr.get_chapter_content("gutendex", "book", "../chapter")
        bad_adapter = ChannelAdapter(ChannelManifest(id="../bad", name="bad"))
        self.assertFalse(self.mgr.register_channel(bad_adapter, persist=False))
        self.assertNotIn("../bad", self.mgr)
        with self.assertRaises(ChannelError):
            self.mgr.get_book_detail("..", "../../etc/passwd")


class UserChannelsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "data"
        (self.dir / "channels").mkdir(parents=True)

    def write(self, name: str, text: str) -> Path:
        path = self.dir / "channels" / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_auto_discovery_and_lifecycle(self) -> None:
        self.write("demo.py", _DEMO_USER_MODULE)
        mgr = ChannelManager(self.dir, http_client=FakeHttp())
        try:
            self.assertIn("user_demo", mgr)
            rec = mgr.get_channel("user_demo")
            self.assertEqual(rec.source, "user")
            self.assertEqual(rec.health.status, "disabled")
            self.assertTrue(mgr.enable_channel("user_demo"))
            results = mgr.search("星", channel_ids="user_demo")
            self.assertEqual(results[0].title, "星 的搜索结果")
            self.assertEqual(mgr.get_book_detail("user_demo", "1").title, "详情 1")
            self.assertEqual(mgr.get_chapters("user_demo", "1")[0].title, "第一章 星海")
        finally:
            mgr.close()

    def test_broken_import_isolated(self) -> None:
        self.write("good.py", _DEMO_USER_MODULE.replace("user_demo", "user_good"))
        self.write("broken_syntax.py", "def broken(:\n  pass\n")
        self.write("bad_import.py", "import definitely_not_a_real_module_xyz\n")
        self.write("bad_factory.py", "def create_channel():\n    raise RuntimeError('factory exploded')\n")
        self.write("init_boom.py", _INIT_BOOM_MODULE)
        mgr = ChannelManager(self.dir, http_client=FakeHttp())
        try:
            good = mgr.get_channel("user_good")
            self.assertIsNotNone(good)
            self.assertEqual(good.health.status, "disabled")
            self.assertTrue(mgr.enable_channel("user_good"))
            broken = [c for c in mgr.list_channels() if c["source"] == "user" and c["id"] != "user_good"]
            self.assertGreaterEqual(len(broken), 3)
            for entry in broken:
                self.assertFalse(entry["enabled"])
                self.assertEqual(entry["health"]["status"], "error")
                self.assertTrue(entry["last_error"])
                if entry["synthetic"]:
                    self.assertFalse(entry["available"])
            self.assertIsNotNone(mgr.get_channel("user_boom"))
            self.assertTrue(mgr.load_errors)
            self.assertEqual({mgr.get_channel("user_good").health.status: "ok"}, {"ok": "ok"})
            self.assertEqual(len(mgr.search("测试", channel_ids=["user_good"])), 1)
        finally:
            mgr.close()

    def test_init_boom_record_and_reload(self) -> None:
        self.write("boom.py", _INIT_BOOM_MODULE)
        mgr = ChannelManager(self.dir, http_client=FakeHttp())
        try:
            rec = mgr.get_channel("user_boom")
            self.assertIsNotNone(rec)
            self.assertIn("init exploded", rec.last_error)
            self.assertEqual(rec.health.status, "error")
            self.assertTrue(rec.init_error)
            self.assertFalse(mgr.enable_channel("user_boom"))
            self.assertIn("init exploded", mgr.get_channel("user_boom").last_error)
            # 修正后重新加载：init_error 清空，可启用。
            self.write("boom.py", _QUIET_USER_MODULE)
            again = mgr.load_user_channels(reload=True)
            self.assertTrue(any(r.id == "user_boom" for r in again))
            fixed = mgr.get_channel("user_boom")
            self.assertEqual(fixed.init_error, "")
            self.assertTrue(mgr.enable_channel("user_boom"))
        finally:
            mgr.close()

    def test_duplicate_id_and_missing_factory_isolated(self) -> None:
        self.write("a_dup.py", _DEMO_USER_MODULE)
        self.write("z_dup.py", _DEMO_USER_MODULE)
        self.write("nofactory.py", "VALUE = 1\n")
        mgr = ChannelManager(self.dir, http_client=FakeHttp())
        try:
            self.assertIsNotNone(mgr.get_channel("user_demo"))
            failures = [c for c in mgr.list_channels() if c["synthetic"]]
            self.assertEqual(len(failures), 2)
            for c in failures:
                self.assertEqual(c["health"]["status"], "error")
                self.assertTrue(c["last_error"])
            self.assertTrue(mgr.load_errors)
        finally:
            mgr.close()

    def test_private_helpers_excluded(self) -> None:
        self.write("_private.py", _DEMO_USER_MODULE)
        self.write("readme.txt", "x")
        mgr = ChannelManager(self.dir, http_client=FakeHttp())
        try:
            self.assertNotIn("user_demo", mgr)
            self.assertEqual(
                set(c["id"] for c in mgr.list_channels()),
                {"gutendex", "custom_json", "qidian", "legado"},
            )
        finally:
            mgr.close()


class OnlineBooksIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.plugin_dir = self.root / "plugin_data"

    def test_plugin_channel_search_and_lazy_book(self) -> None:
        channel_dir = self.plugin_dir / "channels"
        channel_dir.mkdir(parents=True, exist_ok=True)
        (channel_dir / "demo.py").write_text(_DEMO_USER_MODULE, encoding="utf-8")
        plugin = OnlineBooksPlugin()
        ctx = PluginContext("online_books", get_data_dir_fn=lambda: self.plugin_dir)
        plugin.on_load(ctx)
        plugin.on_enable()
        try:
            self.assertEqual([e.label for e in ctx.entries], ["在线书架 / 搜索"])
            mgr = plugin.channel_manager
            self.assertIsNotNone(mgr)
            self.assertIn("user_demo", mgr)
            self.assertTrue(mgr.enable_channel("user_demo"))
            found = plugin.search_books("星海", channel_ids=["user_demo"])
            self.assertEqual([m.title for m in found], ["星海 的搜索结果"])
            meta = found[0]
            self.assertTrue(plugin.add_to_shelf(meta))
            detail = plugin.get_book_detail("user_demo", meta.remote_id)
            self.assertEqual(detail.title, "详情 1")
            book = plugin.open_online_book("user_demo", "1")
            self.assertIsInstance(book, OnlineBook)
            self.assertEqual(book.chapter_count, 2)
            self.assertEqual(book.fetch_chapter(0), "正文 正文 1 第一章 星海")
            self.assertEqual(book.fetch_chapter(1), "正文 正文 1 第二章 星海")
            self.assertEqual(book.chapter_body(0), "正文 正文 1 第一章 星海")
            self.assertTrue(plugin.shelf_store.save_progress(book.id, 1, 3))
            self.assertTrue(book.save_progress((1, 3, "2026-01-02T03:04:05")))
            again = plugin.open_online_book("user_demo", "1", chapter_index=0)
            self.assertEqual((again.initial_chapter, again.initial_offset), (1, 3))
            hist = plugin.shelf_store.list_history()
            self.assertEqual([h.id for h in hist], [book.id])
            self.assertTrue(any(item.id == book.id for item in plugin.list_shelf()))
            again.close()
            book.close()
            self.assertEqual(
                [c["id"] for c in mgr.list_channels() if c["enabled"]],
                ["legado", "user_demo"],
            )
        finally:
            plugin.on_unload()
            plugin.on_disable()

    def test_plugin_channel_errors_do_not_break_plugin(self) -> None:
        plugin = OnlineBooksPlugin()
        ctx = PluginContext("online_books", get_data_dir_fn=lambda: self.plugin_dir)
        plugin.on_load(ctx)
        plugin.on_enable()
        try:
            self.assertTrue(plugin.channel_manager.disable_channel("legado"))
            with self.assertRaises(ChannelError) as cm:
                plugin.search_books("x")
            self.assertEqual(cm.exception.code, "no_enabled_channels")
            with self.assertRaises(ChannelError) as cm:
                plugin.open_online_book("gutendex", "1")
            self.assertEqual(cm.exception.code, "channel_disabled")
            status = plugin.get_status()
            self.assertTrue(status["active"])
            self.assertTrue(status["loaded"])
            self.assertEqual(status["channels"], 4)
            plugin.on_unload()
            self.assertEqual(plugin.channel_manager, None)
        finally:
            plugin.on_disable()

    def test_privacy_no_qidan_network_without_enable(self) -> None:
        plugin = OnlineBooksPlugin()
        ctx = PluginContext("online_books", get_data_dir_fn=lambda: self.plugin_dir)
        plugin.on_load(ctx)
        plugin.on_enable()
        try:
            mgr = plugin.channel_manager
            self.assertIsNotNone(mgr)
            self.assertTrue(mgr.disable_channel("legado"))
            with self.assertRaises(ChannelError):
                mgr.search("anything")
            self.assertFalse(mgr.enable_channel("qidian"))
            self.assertFalse(mgr.is_enabled("qidian"))
        finally:
            plugin.on_unload()
            plugin.on_disable()


_DEMO_USER_MODULE = '''
"""用户自写的最小渠道模块（由测试动态写入临时目录）。"""
from minireader.plugins.builtin.online_books.channels import (
    ChannelAdapter, ChannelCapabilities, ChannelHealth, ChannelManifest,
)


def _caps():
    return ChannelCapabilities(
        search=True, search_by_author=True, book_detail=True, toc=True,
        chapter_content=True, latest_chapter=False, cover=False, requires_auth=False,
    )


class DemoUserAdapter(ChannelAdapter):
    def __init__(self, manifest=None, http_client=None):
        super().__init__(manifest or self.build_manifest(), http_client)

    @staticmethod
    def build_manifest():
        return ChannelManifest(
            id="user_demo", name="用户示例书源", version="1.0.0",
            provider="测试用户", description="仅用于自动化测试的本地渠道",
            capabilities=_caps(), config_schema={}, compliance_note="", available=True,
        )

    def initialise(self, config=None):
        super().initialise(config)

    def _do_search(self, query, *, by="title", page=1):
        return [{"remote_id": "1", "title": f"{query} 的搜索结果", "author": "测试作者"}]

    def _do_get_book_detail(self, remote_id):
        return {"remote_id": remote_id, "title": f"详情 {remote_id}", "author": "测试作者", "intro": "本地 JSON 简介"}

    def _do_get_chapters(self, remote_id):
        return [
            {"chapter_id": "c1", "title": "第一章 星海", "index": 0},
            {"chapter_id": "c2", "title": "第二章 星海", "index": 1},
        ]

    def _do_get_chapter_content(self, remote_id, chapter_id):
        title = "第二章 星海" if chapter_id == "c2" else "第一章 星海"
        return f"正文 正文 {remote_id} {title}"


def create_channel():
    return DemoUserAdapter()
'''

_INIT_BOOM_MODULE = '''
from minireader.plugins.builtin.online_books.channels import ChannelAdapter, ChannelCapabilities, ChannelManifest


class BoomAdapter(ChannelAdapter):
    def __init__(self):
        super().__init__(ChannelManifest(
            id="user_boom", name="坏初始化", capabilities=ChannelCapabilities(search=True),
        ))

    def initialise(self, config=None):
        raise RuntimeError("init exploded")

    def _do_search(self, query, *, by="title", page=1):
        return []


def create_channel():
    return BoomAdapter()
'''

_QUIET_USER_MODULE = _INIT_BOOM_MODULE.replace("raise RuntimeError(\"init exploded\")", "super().initialise(config)")


if __name__ == "__main__":
    unittest.main()
