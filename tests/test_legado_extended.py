"""Extended headless coverage for the Legado rule engine and plugin flow."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from minireader.plugins import PluginManager, PluginStateStore
from minireader.plugins.builtin.online_books.channels.http_client import HttpClient
from minireader.plugins.builtin.online_books.legado_rules import (
    apply_replace_regex,
    build_request,
    extract_elements,
    extract_text,
    extract_texts,
    legado_book_info,
    legado_search,
)
from minireader.plugins.builtin.online_books.legado_store import LegadoSourceStore
from minireader.plugins.builtin.online_books.legado_js import js_engine_available
from tests.test_legado_sources import (
    CONTENT_PAGE_1,
    CONTENT_PAGE_2,
    DETAIL_HTML,
    SEARCH_HTML,
    TOC_PAGE_1,
    TOC_PAGE_2,
    make_source,
    FakeHttp,
)


PLUGIN_PACKAGE = Path(__file__).resolve().parent.parent / "minireader" / "plugins"


SELECTOR_HTML = """
<html><body>
  <div id="main" class="wrap">
    <ul class="list">
      <li class="item" data-id="zero">零</li>
      <li class="item" data-id="one">一</li>
      <li class="item" data-id="two">二</li>
      <li class="item" data-id="three">三</li>
    </ul>
    <div class="bookbox">
      <div class="bookname"><a href="/b/1">三体<br>全集</a></div>
      <div class="author">作者：刘慈欣</div>
    </div>
    <p class="multi">第一行<br>第二行<span>第三行</span></p>
    <div class="own">直接<span>嵌套</span>文字</div>
    <span class="unique">唯一标识</span>
  </div>
</body></html>
"""


class LegadoExtendedRuleTests(unittest.TestCase):
    def test_fallback_concat_exclusions_indexes_and_cleanup(self) -> None:
        node = BeautifulSoup(SELECTOR_HTML, "html.parser")
        self.assertEqual(extract_text(node, "class.missing@text||class.bookname@text"), "三体全集")
        self.assertEqual(
            extract_text(node, "class.bookname@text&&class.author@text"),
            "三体全集作者：刘慈欣",
        )
        self.assertEqual(extract_text(node, "class.item.-1@text"), "三")
        self.assertEqual(extract_text(node, "class.item!0:1:2@text"), "三")
        self.assertEqual(
            extract_elements(node, "class.item!0:1:2@data-id"),
            ["three"],
        )
        # Fallback moves on when a rule produced only empty output.
        self.assertEqual(extract_text(node, "class.missing@text||class.unique@text"), "唯一标识")
        self.assertEqual(
            apply_replace_regex("广告一 广告二 广告三", "##广告###"),
            "一 广告二 广告三",
        )
        self.assertEqual(
            apply_replace_regex("甲遮挡乙", "##(甲|乙)##"),
            "遮挡",
        )
        with self.assertRaises(Exception) as cm:
            extract_text(node, "class.item[broken@text")
        self.assertEqual(getattr(cm.exception, "code", ""), "invalid_rule")

    def test_css_id_text_jsonpath_and_xpath_selectors(self) -> None:
        node = BeautifulSoup(SELECTOR_HTML, "html.parser")
        self.assertEqual(extract_text(node, "id.main@class.item.0@text"), "零")
        self.assertEqual(extract_text(node, "text.唯一标识@text"), "唯一标识")
        self.assertEqual(
            extract_elements(node, "class.bookname@tag.a@href"),
            ["/b/1"],
        )
        self.assertEqual(
            extract_elements(node, ".bookbox .bookname a@href"),
            ["/b/1"],
        )
        self.assertEqual(
            extract_elements(node, "class.item@tag.a@href"),
            [],
        )
        self.assertEqual(extract_text(node, "//span[@class='unique']/text()"), "唯一标识")
        self.assertEqual(
            extract_texts(node, "class.item@text"),
            ["零", "一", "二", "三"],
        )
        self.assertEqual(extract_text(node, "class.multi@textNodes"), "第一行\n第二行\n第三行")
        self.assertEqual(extract_text(node, "class.own@ownText"), "直接文字")
        self.assertEqual(
            extract_text(node, "class.bookname@tag.a@html"),
            '<a href="/b/1">三体<br/>全集</a>',
        )
        media = BeautifulSoup(
            '<div><img class="pic" src="/cover.jpg" title="封面标题" alt="封面图">'
            '<a class="next" href="/p2" title="下一页">下一页</a></div>',
            "html.parser",
        )
        self.assertEqual(extract_elements(media, "tag.img@src"), ["/cover.jpg"])
        self.assertEqual(extract_elements(media, "tag.img@title"), ["封面标题"])
        self.assertEqual(extract_text(media, "tag.img@alt"), "封面图")
        self.assertEqual(extract_elements(media, "class.next@title"), ["下一页"])
        self.assertEqual(extract_text(media, "class.pic@href"), "")

        payload = {
            "data": {
                "books": [
                    {"title": "甲", "id": 1},
                    {"title": "乙", "id": 2},
                ],
                "meta": {"title": "深层"},
            }
        }
        self.assertEqual(extract_elements(payload, "$.data.books[*].title"), ["甲", "乙"])
        self.assertEqual(extract_text(payload, "$.data.books[1].title"), "乙")
        self.assertEqual(extract_text(payload, "$..title"), "甲")
        self.assertEqual(extract_elements(payload, "$.data.missing[*].title"), [])
        with self.assertRaises(Exception) as cm:
            extract_elements(payload, "$.data.books[broken]")
        self.assertEqual(getattr(cm.exception, "code", ""), "invalid_rule")

    def test_book_info_init_sub_root(self) -> None:
        source = make_source()
        source["ruleBookInfo"]["init"] = "id.push@html"
        wrapped = '<html><body><div id="push">' + DETAIL_HTML + "</div></body></html>"
        http = FakeHttp({"https://legado.test/book/1": wrapped})
        meta, toc_url = legado_book_info(source, "https://legado.test/book/1", http)
        self.assertEqual(meta.title, "三体")
        self.assertEqual(meta.author, "刘慈欣")
        self.assertEqual(meta.total_chapters, 3)
        self.assertEqual(toc_url, "https://legado.test/toc/1")

    def test_ext_list_reverse_and_request_template_gbk(self) -> None:
        source = make_source()
        source["searchUrl"] = (
            '/gbk?q={{key}}&page={{page}},{"headers":{"X-Test":"1"},"charset":"gbk"}'
        )
        spec = build_request(
            source["searchUrl"], "https://legado.test", key="测试", page=2
        )
        self.assertEqual(spec.charset, "gbk")
        self.assertEqual(spec.headers, {"X-Test": "1"})
        self.assertIn("%B2%E2%CA%D4", spec.url)
        self.assertTrue(spec.url.endswith("&page=2"))


class _LegadoHandler(BaseHTTPRequestHandler):
    server_version = "MiniReaderLegadoTest/1.0"

    def log_message(self, *_args) -> None:
        return

    def _send(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        getattr(self.server, "requests", []).append(("GET", self.path, b""))
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path == "/sources.json":
            body = getattr(self.server, "source_payload", b"[]")
            self._send(body, "application/json; charset=utf-8")
            return
        if path == "/s":
            self._send(SEARCH_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/gbk":
            html = (
                '<html><body><div class="book"><a href="/book/1"><span>中文书源</span></a>'
                '<span class="author">作者甲</span></div></body></html>'
            )
            self._send(html.encode("gbk"), "text/html")
            return
        if path == "/gb18030":
            html = '<html><body><p class="text">中文标题与内容</p></body></html>'
            self._send(html.encode("gb18030"), "text/html; charset=GB18030")
            return
        if path == "/redirect-ok":
            self.send_response(302)
            self.send_header("Location", "/gb18030")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/redirect-file":
            self.send_response(302)
            self.send_header("Location", "file:///etc/passwd")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/book/1":
            self._send(DETAIL_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/toc/1":
            html = TOC_PAGE_2 if query.get("page") == ["2"] else TOC_PAGE_1
            self._send(html.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/chapter/1":
            self._send(CONTENT_PAGE_1.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/chapter/1_2":
            self._send(CONTENT_PAGE_2.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/chapter/2":
            html = '<html><body><div class="content">第二章正文。</div></body></html>'
            self._send(html.encode("utf-8"), "text/html; charset=utf-8")
            return
        self._send(b"not found", "text/plain; charset=utf-8", status=404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length)
        getattr(self.server, "requests", []).append(
            ("POST", self.path, body, self.headers.get("X-Legado-Test", ""))
        )
        if urlsplit(self.path).path != "/post-search":
            self._send(b"not found", "text/plain; charset=utf-8", status=404)
            return
        html = (
            '<html><body><div class="book"><a href="/book/1"><span>中文书源</span></a>'
            '<span class="author">作者甲</span></div></body></html>'
        )
        self._send(html.encode("gbk"), "text/html")


@contextmanager
def local_legado_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LegadoHandler)
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


class LegadoHttpAndFlowTests(unittest.TestCase):
    def test_gbk_charset_options_and_response_header(self) -> None:
        with local_legado_server() as (base, server):
            source = make_source()
            source["bookSourceUrl"] = base
            source["searchUrl"] = (
                '/gbk?q={{key}}&page={{page}},{"charset":"gbk","headers":{"X-Test":"1"}}'
            )
            client = HttpClient(timeout=3, retries=0)
            found = legado_search(source, "测试", client, page=2)
            self.assertEqual([meta.title for meta, _url in found], ["中文书源"])
            self.assertEqual(found[0][0].author, "作者甲")
            raw_path = next(path for method, path, *_ in server.requests if method == "GET" and path.startswith("/gbk"))
            self.assertIn("%B2%E2%CA%D4", raw_path)
            self.assertIn("page=2", raw_path)

            text = client.get_text(f"{base}/gb18030")
            self.assertIn("中文标题与内容", text)
            text = client.get_text(f"{base}/redirect-ok")
            self.assertIn("中文标题与内容", text)
            with self.assertRaises(Exception) as cm:
                client.get_text(f"{base}/redirect-file")
            self.assertEqual(getattr(cm.exception, "code", ""), "http_error")

    def test_post_search_with_options_and_gbk_decode(self) -> None:
        with local_legado_server() as (base, server):
            source = make_source()
            source["bookSourceUrl"] = base
            source["searchUrl"] = (
                '/post-search,{"method":"POST","body":"q={{key}}&page={{page}}",'
                '"headers":{"X-Legado-Test":"yes"},"charset":"gbk"}'
            )
            client = HttpClient(timeout=3, retries=0)
            found = legado_search(source, "测试", client, page=1)
            self.assertEqual([meta.title for meta, _url in found], ["中文书源"])
            requests = [r for r in server.requests if r[0] == "POST"]
            self.assertEqual(len(requests), 1)
            _method, _path, body, header = requests[0]
            fields = parse_qs(body.decode("ascii"), encoding="gbk")
            self.assertEqual(fields.get("q"), ["测试"])
            self.assertEqual(fields.get("page"), ["1"])
            self.assertEqual(header, "yes")

    def test_large_source_import_and_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LegadoSourceStore(Path(tmp) / "legado")
            self.addCleanup(store.close)
            payload = []
            for index in range(1200):
                entry = {
                    "bookSourceUrl": f"https://bulk-{index:04d}.test",
                    "bookSourceName": f"批量书源{index:04d}",
                    "bookSourceGroup": "批量" if index % 2 == 0 else "其它",
                }
                if index % 50 == 0:
                    entry["ruleSearch"] = {"name": "@js: result"}
                payload.append(entry)
            text = json.dumps(payload, ensure_ascii=False)
            started = time.monotonic()
            summary = store.import_from_text(text)
            filtered = store.query_sources(
                keyword="批量书源1199", runnable_only=True, limit=100
            )
            elapsed = time.monotonic() - started
            self.assertEqual(summary["added"], 1200)
            self.assertEqual(summary["js"], 24)
            self.assertEqual([r.name for r in filtered], ["批量书源1199"])
            self.assertLess(elapsed, 5.0, f"large source import/filter took {elapsed:.2f}s")
            # The optional V8 runtime makes JS rules runnable when installed;
            # pure_only must keep the original 1176 count in either mode.
            expected_runnable = 1200 if js_engine_available() else 1176
            self.assertEqual(
                len(store.query_sources(runnable_only=True, limit=None)), expected_runnable
            )
            self.assertEqual(len(store.query_sources(pure_only=True, limit=None)), 1176)
            self.assertEqual(len(store.query_sources(enabled_only=True)), 0)

    def test_tampered_state_cannot_enable_javascript_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "legado"
            # This legacy tampering case only applies when no JS runtime is
            # available.  With V8 installed the same source is legitimately
            # runnable and can be enabled; the explicit fallback is tested here.
            with mock.patch(
                "minireader.plugins.builtin.online_books.legado_store.js_engine_available",
                return_value=False,
            ):
                store = LegadoSourceStore(data_dir)
                source = {
                    "bookSourceUrl": "https://js.example.test",
                    "bookSourceName": "JS 书源",
                    "searchUrl": "/s",
                    "ruleSearch": {"name": "@js: result"},
                }
                summary = store.import_from_text(json.dumps(source), default_enabled=True)
                self.assertEqual(summary["js"], 1)
                self.assertEqual(store.query_sources(enabled_only=True), [])
                state_path = data_dir / "legado_sources.json"
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                saved["sources"][0]["supports_js"] = True
                saved["sources"][0]["enabled"] = True
                state_path.write_text(
                    json.dumps(saved, ensure_ascii=False), encoding="utf-8"
                )
                reloaded = LegadoSourceStore(data_dir)
                record = reloaded.query_sources(limit=None)[0]
                self.assertFalse(record.supports_js)
                self.assertFalse(record.enabled)
                self.assertFalse(reloaded.set_enabled(record.source_id, True))
                self.assertNotIn(record.source_id, [r.source_id for r in reloaded.query_sources(enabled_only=True)])
                reloaded.close()


class LegadoLocalServerEndToEndTests(unittest.TestCase):
    def _manager(self, data_root: Path, user_dir: Path, opened: list):
        return PluginManager(
            builtin_dir=PLUGIN_PACKAGE / "builtin",
            user_dir=user_dir,
            data_root=data_root,
            state_store=PluginStateStore(data_root / "plugins_state.json"),
            app_version="1.0.1",
            open_book_cb=opened.append,
            register_entry_cb=lambda *_args, **_kwargs: None,
            unregister_entry_cb=lambda *_args, **_kwargs: None,
            show_message_cb=lambda *_args, **_kwargs: None,
            refresh_book_cb=lambda *_args, **_kwargs: None,
        )

    def test_import_search_open_chapter_shelf_and_restart_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, local_legado_server() as (base, server):
            root = Path(tmp)
            data_root = root / "data"
            user_dir = root / "user_plugins"
            data_root.mkdir()
            user_dir.mkdir()
            source = make_source()
            source["bookSourceUrl"] = base
            source["searchUrl"] = "/s?q={{key}}&page={{page}}"
            payload = json.dumps([source], ensure_ascii=False).encode("utf-8")
            server.source_payload = payload

            opened: list = []
            manager = self._manager(data_root, user_dir, opened)
            self.addCleanup(manager.unload_all)
            manager.discover()
            record = manager.enable_plugin("online_books")
            self.assertIsNotNone(record.instance, record.error)
            plugin = record.instance

            summary = plugin.import_legado_url(f"{base}/sources.json", default_enabled=True)
            self.assertEqual(summary["added"], 1)
            self.assertEqual(summary["total"], 1)

            found = plugin.search_books("星", channel_id="legado")
            self.assertEqual([meta.title for meta in found], ["三体", "球状闪电"])
            meta = found[0]
            self.assertEqual(meta.author, "刘慈欣")
            self.assertEqual(meta.channel_id, "legado")

            detail = plugin.get_book_detail("legado", meta.remote_id)
            self.assertEqual((detail.title, detail.author, detail.status), ("三体", "刘慈欣", "完结"))
            self.assertEqual(detail.total_chapters, 3)

            book = plugin.open_online_book(meta)
            self.assertIs(opened[-1], book)
            self.assertEqual(book.id, meta.id)
            self.assertEqual([chapter.title for chapter in book.chapters], ["第一章", "第二章", "第三章"])
            self.assertEqual(
                book.fetch_chapter(0),
                "第一页正文。保留内容。\n第二页正文。",
            )
            self.assertEqual(book.fetch_chapter(1), "第二章正文。")
            self.assertTrue(book.save_progress({"chapter": 1, "offset": 42}))
            self.assertTrue(plugin.add_to_shelf(book.meta))
            self.assertIn(book.id, [item.id for item in plugin.list_shelf()])
            self.assertEqual(plugin.get_status()["shelf_count"], 1)

            manager.unload_all()

            # A fresh plugin manager simulates restarting the application.
            opened_again: list = []
            manager2 = self._manager(data_root, user_dir, opened_again)
            self.addCleanup(manager2.unload_all)
            manager2.discover()
            record2 = manager2.enable_plugin("online_books")
            self.assertIsNotNone(record2.instance, record2.error)
            plugin2 = record2.instance
            self.assertEqual([item.id for item in plugin2.list_shelf()], [book.id])
            sources = plugin2.list_legado_sources(enabled_only=True)
            self.assertEqual(len(sources), 1)
            self.assertTrue(sources[0].enabled)

            reopened = plugin2.open_from_shelf(book.id)
            self.assertEqual(reopened.id, book.id)
            self.assertEqual(reopened.title, "三体")
            self.assertEqual(reopened.initial_chapter, 1)
            self.assertEqual(reopened.initial_offset, 42)
            self.assertEqual(len(reopened.chapters), 3)
            self.assertIs(opened_again[-1], reopened)
            self.assertEqual(plugin2.shelf_store.get_progress(book.id).chapter, 1)
            self.assertEqual(plugin2.shelf_store.get_progress(book.id).offset, 42)


if __name__ == "__main__":
    unittest.main()
