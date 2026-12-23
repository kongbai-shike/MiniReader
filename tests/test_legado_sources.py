"""Headless tests for Legado source storage, rule engine and channel adapter."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bs4 import BeautifulSoup

from minireader.plugins.base import PluginContext
from minireader.plugins.builtin.online_books import OnlineBooksPlugin
from minireader.plugins.builtin.online_books.channels import (
    ChannelError,
    ChannelManager,
    LegadoChannelAdapter,
    build_legado_manifest,
)
from minireader.plugins.builtin.online_books.legado_rules import (
    apply_replace_regex,
    build_request,
    extract_elements,
    extract_text,
    legado_book_info,
    legado_content,
    legado_search,
    legado_toc,
    source_uses_js,
)
from minireader.plugins.builtin.online_books.legado_store import (
    JS_UNSUPPORTED_REASON,
    LegadoSourceStore,
    legado_source_id,
)


def make_source() -> dict:
    return {
        "bookSourceUrl": "https://legado.test",
        "bookSourceName": "测试书源",
        "bookSourceGroup": "精品",
        "searchUrl": "/s?q={{key}}&page={{page}}",
        "ruleSearch": {
            "bookList": "class.book",
            "name": "tag.a@text",
            "bookUrl": "tag.a@href",
            "author": "class.author@text",
            "kind": "class.kind@text",
            "lastChapter": "class.last@text",
            "coverUrl": "tag.img@src",
        },
        "ruleBookInfo": {
            "name": "class.title@text",
            "author": "class.author@text",
            "status": "class.status@text",
            "intro": "class.intro@text",
            "latestChapter": "class.latest@text",
            "totalChapters": "class.total@text",
            "coverUrl": "class.cover@src",
            "tocUrl": "class.toc@href",
        },
        "ruleToc": {
            "chapterList": "class.chapter",
            "chapterName": "tag.a@text",
            "chapterUrl": "tag.a@href",
            "isVip": "class.vip@text",
            "nextTocUrl": "class.next@href",
        },
        "ruleContent": {
            "content": "class.content@text",
            "nextContentUrl": "class.next@href",
            "replaceRegex": "##广告##\n##\\(求月票\\)##",
        },
    }


SEARCH_HTML = """
<html><body>
  <div class="book">
    <a href="/book/1"><span>三体</span></a>
    <span class="author">刘慈欣</span><span class="kind">科幻</span>
    <span class="last">第一章 科学边界</span><img class="cover" src="/img/1.jpg">
  </div>
  <div class="book">
    <a href="/book/2"><span>球状闪电</span></a>
    <span class="author">刘慈欣</span><span class="kind">科幻</span>
    <span class="last">尾声</span><img class="cover" src="/img/2.jpg">
  </div>
</body></html>
"""

DETAIL_HTML = """
<html><body><div class="detail">
  <h1 class="title">三体</h1>
  <span class="author">刘慈欣</span><span class="status">完结</span>
  <p class="intro">地球往事三部曲</p>
  <span class="latest">第三章 三体游戏</span><span class="total">共 3 章</span>
  <img class="cover" src="/img/1.jpg"><a class="toc" href="/toc/1">目录</a>
</div></body></html>
"""

TOC_PAGE_1 = """
<html><body>
  <div class="chapter"><a href="/chapter/1">第一章</a><span class="vip">免费</span></div>
  <div class="chapter"><a href="/chapter/2">第二章</a></div>
  <a class="next" href="/toc/1?page=2">下一页</a>
</body></html>
"""

TOC_PAGE_2 = """
<html><body>
  <div class="chapter"><a href="/chapter/3">第三章</a><span class="vip">VIP</span></div>
  <a class="next" href="/toc/1?page=2">重复下一页</a>
</body></html>
"""

CONTENT_PAGE_1 = (
    '<html><body><div class="content">第一页正文。广告(求月票)保留内容。</div>'
    '<a class="next" href="/chapter/1_2">下一页</a></body></html>'
)
CONTENT_PAGE_2 = '<html><body><div class="content">第二页正文。</div></body></html>'


def flow_routes(source_url: str = "https://legado.test") -> dict[str, str]:
    return {
        f"{source_url}/s?q=stars&page=1": SEARCH_HTML,
        f"{source_url}/book/1": DETAIL_HTML,
        f"{source_url}/toc/1": TOC_PAGE_1,
        f"{source_url}/toc/1?page=2": TOC_PAGE_2,
        f"{source_url}/chapter/1": CONTENT_PAGE_1,
        f"{source_url}/chapter/1_2": CONTENT_PAGE_2,
    }


class FakeHttp:
    """Tiny deterministic text HTTP double used by rule and channel tests."""

    def __init__(self, routes: dict[str, str] | None = None) -> None:
        self.routes = dict(routes or {})
        self.calls: list[dict] = []

    def request_text_with_url(
        self,
        url: str,
        *,
        method: str = "GET",
        body: str | None = None,
        headers: dict | None = None,
        encoding: str | None = None,
        channel_id: str | None = None,
    ) -> tuple[str, str]:
        self.calls.append(
            {
                "url": url,
                "method": method,
                "body": body,
                "headers": dict(headers or {}),
                "encoding": encoding,
                "channel_id": channel_id,
            }
        )
        if url not in self.routes:
            raise ChannelError(f"未配置的测试地址：{url}", "network_error", "legado")
        return self.routes[url], url

    def get_text(self, url: str, headers: dict | None = None, **kwargs) -> str:
        self.calls.append({"url": url, "headers": dict(headers or {}), **kwargs})
        if url not in self.routes:
            raise ChannelError(f"未配置的测试地址：{url}", "network_error", "legado")
        return self.routes[url]


class LegadoRuleEngineTests(unittest.TestCase):
    def test_request_template_post_options_and_validation(self) -> None:
        template = (
            'https://legado.test/search, {"method":"POST",'
            '"body":"key={{key}}&page={{page}}","headers":{"X-Test":"1"},'
            '"charset":"utf-8"}'
        )
        spec = build_request(template, "https://legado.test", key="a b&c", page=2)
        self.assertEqual(spec.url, "https://legado.test/search")
        self.assertEqual(spec.method, "POST")
        self.assertEqual(spec.body, "key=a%20b%26c&page=2")
        self.assertEqual(spec.headers["X-Test"], "1")
        self.assertEqual(spec.headers["Content-Type"], "application/x-www-form-urlencoded")
        relative = build_request("/s?q={{key}}&p={{page-1}}", "https://legado.test", key="x", page=3)
        self.assertEqual(relative.url, "https://legado.test/s?q=x&p=2")
        with self.assertRaises(ChannelError) as cm:
            build_request("ftp://bad.test/a", "https://legado.test")
        self.assertEqual(cm.exception.code, "invalid_url")
        with self.assertRaises(ChannelError) as cm:
            build_request('https://x.test/,{"method":"DELETE"}', "https://x.test")
        self.assertEqual(cm.exception.code, "invalid_method")

    def test_selectors_modifiers_cleanup_jsonpath_and_xpath(self) -> None:
        node = BeautifulSoup(SEARCH_HTML, "html.parser")
        self.assertEqual(extract_text(node, "class.book.tag.a@text"), "三体")
        self.assertEqual(
            extract_elements(node, "class.book@tag.a@href"),
            ["/book/1", "/book/2"],
        )
        self.assertEqual(extract_text(node, "class.missing@text||class.author@text"), "刘慈欣")
        self.assertEqual(extract_text(node, "class.author@text##刘##张"), "张慈欣")
        self.assertEqual(extract_text(node, "class.author@text##刘##张###"), "张慈欣")
        self.assertEqual(extract_text(node, 'class.missing@text&&class.author@text'), "刘慈欣")
        self.assertEqual(extract_text({"title": "星"}, "$.title"), "星")
        self.assertEqual(extract_text({"results": [{"title": "星"}]}, "$.results[0].title"), "星")
        self.assertEqual(extract_text(node, "//span[@class='author']/text()"), "刘慈欣")
        self.assertEqual(apply_replace_regex("foo foo", "##foo##bar###"), "bar foo")
        self.assertEqual(apply_replace_regex("广告x广告", "##广告##"), "x")

    def test_js_detection_and_full_flow(self) -> None:
        source = make_source()
        self.assertFalse(source_uses_js(source))
        js_source = copy.deepcopy(source)
        js_source["ruleSearch"]["name"] = "tag.a@text@js:return result + '·JS'"
        self.assertTrue(source_uses_js(js_source))

        http = FakeHttp(flow_routes())
        found = legado_search(source, "stars", http, page=1)
        self.assertEqual([meta.title for meta, _url in found], ["三体", "球状闪电"])
        meta, book_url = found[0]
        self.assertEqual(book_url, "https://legado.test/book/1")
        self.assertEqual(meta.author, "刘慈欣")
        self.assertEqual(meta.category, "科幻")
        self.assertEqual(meta.cover_url, "https://legado.test/img/1.jpg")
        self.assertEqual(meta.latest_chapter, "第一章 科学边界")

        detail, toc_url = legado_book_info(source, book_url, http)
        self.assertEqual(detail.title, "三体")
        self.assertEqual(detail.status, "完结")
        self.assertEqual(detail.intro, "地球往事三部曲")
        self.assertEqual(detail.total_chapters, 3)
        self.assertEqual(toc_url, "https://legado.test/toc/1")

        chapters = legado_toc(source, toc_url, http)
        self.assertEqual([c.title for c in chapters], ["第一章", "第二章", "第三章"])
        self.assertEqual([c.index for c in chapters], [0, 1, 2])
        self.assertEqual(chapters[0].chapter_id, "https://legado.test/chapter/1")
        self.assertFalse(chapters[0].is_vip)
        self.assertTrue(chapters[2].is_vip)

        content = legado_content(source, chapters[0].chapter_id, http)
        self.assertEqual(content, "第一页正文。保留内容。\n第二页正文。")

        js_found = legado_search(js_source, "stars", http)
        self.assertEqual([meta.title for meta, _url in js_found], ["三体·JS", "球状闪电·JS"])

    def test_toc_reverse_and_max_pages(self) -> None:
        source = make_source()
        source["ruleToc"]["chapterList"] = "-class.chapter"
        http = FakeHttp(flow_routes())
        chapters = legado_toc(source, "https://legado.test/toc/1", http, max_pages=1)
        self.assertEqual([c.title for c in chapters], ["第二章", "第一章"])
        self.assertEqual(sum(1 for call in http.calls if "/toc/1" in call["url"]), 1)


class LegadoSourceStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "plugin_data"
        self.store = LegadoSourceStore(self.dir)
        self.addCleanup(self.store.close)

    @staticmethod
    def text() -> str:
        pure = {"bookSourceUrl": "https://pure.test", "bookSourceName": "纯规则", "bookSourceGroup": "精品"}
        js = {
            "bookSourceUrl": "https://js.test",
            "bookSourceName": "脚本源",
            "bookSourceGroup": "待定",
            "ruleSearch": {"name": "@js: result"},
        }
        return json.dumps([pure, js, {"bookSourceName": "无地址"}, "ignored"], ensure_ascii=False)

    @mock.patch(
        "minireader.plugins.builtin.online_books.legado_store.js_engine_available",
        return_value=False,
    )
    def test_import_dedupe_state_and_persistence(self, _engine) -> None:
        summary = self.store.import_from_text(self.text())
        self.assertEqual(summary["added"], 2)
        self.assertEqual(summary["updated"], 0)
        self.assertEqual(summary["skipped"], 2)
        self.assertEqual(summary["js"], 1)
        self.assertEqual(summary["total"], 2)
        pure_id = legado_source_id("https://pure.test")
        js_id = legado_source_id("https://js.test")
        pure = self.store.get_source(pure_id)
        js = self.store.get_source(js_id)
        self.assertIsNotNone(pure)
        self.assertIsNotNone(js)
        self.assertFalse(pure.enabled)
        self.assertTrue(pure.runnable)
        self.assertFalse(js.runnable)
        self.assertEqual(js.unsupported_reason, JS_UNSUPPORTED_REASON)

        self.assertFalse(self.store.set_enabled(js_id, True))
        self.assertFalse(self.store.get_source(js_id).enabled)
        self.assertTrue(self.store.set_enabled(pure_id, True))
        self.assertEqual([r.source_id for r in self.store.query_sources(enabled_only=True)], [pure_id])
        batch = self.store.batch_set_enabled([pure_id, js_id, "missing"], True)
        self.assertEqual(batch["rejected"], [js_id])
        self.assertEqual(batch["missing"], ["missing"])
        self.assertEqual(batch["updated"], 0)
        batch_off = self.store.batch_set_enabled([pure_id, js_id], False)
        self.assertEqual(batch_off["updated"], 1)
        self.assertFalse(self.store.get_source(pure_id).enabled)

        # Re-importing updates name/group and optionally restores enabled state.
        updated = {
            "bookSourceUrl": "https://pure.test",
            "bookSourceName": "纯规则改名",
            "bookSourceGroup": "新分组",
            "enabled": True,
        }
        again = self.store.import_from_text(
            json.dumps(updated, ensure_ascii=False), preserve_enabled=True
        )
        self.assertEqual(again["updated"], 1)
        self.assertEqual(again["added"], 0)
        pure = self.store.get_source(pure_id)
        self.assertEqual(pure.name, "纯规则改名")
        self.assertEqual(pure.group, "新分组")
        self.assertTrue(pure.enabled)
        self.assertTrue(self.store.mark_checked(pure_id, error="搜索失败", checked_at=123.0))

        reloaded = LegadoSourceStore(self.dir)
        self.addCleanup(reloaded.close)
        loaded = reloaded.get_source(pure_id)
        self.assertTrue(loaded.enabled)
        self.assertEqual(loaded.last_error, "搜索失败")
        self.assertEqual(loaded.last_checked_at, 123.0)
        # The rejected JS enable attempt is recorded, as is the explicit check error.
        self.assertEqual(self.store.stats()["errors"], 2)

        # A previously unsupported JS source becomes runnable when replaced.
        fixed = json.dumps({"bookSourceUrl": "https://js.test", "bookSourceName": "已修复"})
        self.store.import_from_text(fixed, default_enabled=True)
        js = self.store.get_source(js_id)
        self.assertTrue(js.runnable)
        self.assertEqual(js.unsupported_reason, "")
        self.assertEqual(js.last_error, "")
        self.assertTrue(js.enabled)

    @mock.patch(
        "minireader.plugins.builtin.online_books.legado_store.js_engine_available",
        return_value=False,
    )
    def test_query_groups_limits_remove_clear_and_file_import(self, _engine) -> None:
        self.store.import_from_text(self.text(), default_enabled=True)
        records = self.store.query_sources()
        self.assertEqual(len(records), 2)
        self.assertEqual(self.store.query_sources(limit=1)[0].url, records[0].url)
        self.assertEqual(len(self.store.query_sources(offset=1, limit=10)), 1)
        self.assertEqual(len(self.store.query_sources(limit=None)), 2)
        self.assertEqual(self.store.query_sources(keyword="改名"), [])
        self.assertEqual(self.store.query_sources(group="精品")[0].name, "纯规则")
        self.assertEqual(len(self.store.query_sources(runnable_only=True)), 1)
        self.assertEqual(self.store.groups(), ["待定", "精品"])

        file_path = self.dir / "import.json"
        file_path.write_text(
            json.dumps({"sources": [{"bookSourceUrl": "https://file.test", "bookSourceName": "文件源"}]}),
            encoding="utf-8",
        )
        imported = self.store.import_from_file(file_path)
        self.assertEqual(imported["added"], 1)
        self.assertEqual(imported["total"], 3)
        with self.assertRaises(ChannelError) as cm:
            self.store.import_from_file(self.dir / "missing.json")
        self.assertEqual(cm.exception.code, "source_file_error")
        bad_file = self.dir / "bad.json"
        bad_file.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ChannelError) as cm:
            self.store.import_from_file(bad_file)
        self.assertEqual(cm.exception.code, "invalid_source")

        pure_id = legado_source_id("https://pure.test")
        self.assertEqual(self.store.remove_sources([pure_id, "ghost"]), 1)
        self.assertIsNone(self.store.get_source(pure_id))
        self.assertEqual(self.store.clear_all(), 2)
        self.assertEqual(self.store.stats()["total"], 0)

    def test_import_from_url_validation(self) -> None:
        http = FakeHttp(
            {
                "https://sub.test/list": json.dumps(
                    [{"bookSourceUrl": "https://remote.test", "bookSourceName": "远程源"}]
                )
            }
        )
        summary = self.store.import_from_url("https://sub.test/list", http)
        self.assertEqual(summary["added"], 1)
        self.assertIn("Accept", http.calls[-1]["headers"])
        for bad in ("file:///etc/passwd", "javascript:alert(1)", "ftp://sub.test/list", ""):
            with self.subTest(url=bad):
                with self.assertRaises(ChannelError) as cm:
                    self.store.import_from_url(bad, http)
                self.assertEqual(cm.exception.code, "invalid_url")
        with self.assertRaises(ChannelError) as cm:
            self.store.import_from_url("https://sub.test/list", None)
        self.assertEqual(cm.exception.code, "network_error")


class LegadoChannelManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "channels_data"
        self.http = FakeHttp(flow_routes())
        self.mgr = ChannelManager(self.dir, http_client=self.http)
        self.addCleanup(self.mgr.close)

    def test_builtin_legado_default_enabled_and_empty_health(self) -> None:
        listing = {item["id"]: item for item in self.mgr.list_channels()}
        self.assertIn("legado", listing)
        self.assertEqual(listing["legado"]["source"], "builtin")
        self.assertTrue(listing["legado"]["enabled"])
        self.assertEqual(listing["legado"]["health"]["status"], "ok")
        self.assertIsInstance(self.mgr.get_adapter("legado"), LegadoChannelAdapter)
        health = self.mgr.check_channel("legado")
        self.assertTrue(health.ok)
        self.assertIn("尚未启用任何 Legado 书源", health.message)
        manifest = build_legado_manifest()
        self.assertEqual(manifest.id, "legado")
        self.assertTrue(manifest.available)
        self.assertTrue(manifest.capabilities.cover)
        self.assertEqual(self.mgr.search("stars"), [])

    def test_search_detail_toc_content_through_channel_manager(self) -> None:
        source = make_source()
        sid = legado_source_id(source["bookSourceUrl"])
        summary = self.mgr.legado_store.import_from_text(
            json.dumps(source, ensure_ascii=False), default_enabled=True
        )
        self.assertEqual(summary["added"], 1)
        health = self.mgr.check_channel("legado")
        self.assertTrue(health.ok)
        self.assertIn("已启用 1 个 Legado 书源", health.message)

        results = self.mgr.search("stars", channel_ids=["legado"], use_cache=False)
        self.assertEqual([r.title for r in results], ["三体", "球状闪电"])
        meta = results[0]
        self.assertEqual(meta.channel_id, "legado")
        self.assertTrue(meta.remote_id.startswith(sid + "|"))
        self.assertEqual(meta.remote_id, sid + "|https://legado.test/book/1")

        detail = self.mgr.get_book_detail("legado", meta.remote_id)
        self.assertEqual(detail.title, "三体")
        self.assertEqual(detail.author, "刘慈欣")
        self.assertEqual(detail.status, "完结")
        toc = self.mgr.get_chapters("legado", meta.remote_id)
        self.assertEqual([c.title for c in toc], ["第一章", "第二章", "第三章"])
        content = self.mgr.get_chapter_content("legado", meta.remote_id, toc[0].chapter_id)
        self.assertEqual(content, "第一页正文。保留内容。\n第二页正文。")
        latest = self.mgr.get_latest_chapter("legado", meta.remote_id)
        self.assertEqual(latest.title, "第三章 三体游戏")
        adapter = self.mgr.get_adapter("legado")
        tested = adapter.test_source(sid, keyword="stars")
        self.assertTrue(tested["ok"], tested)
        self.assertEqual(tested["status"], "ok")
        self.assertEqual(tested["title"], "三体")
        self.assertEqual(tested["chapters"], 3)
        self.assertGreater(tested["content_length"], 0)
        self.assertEqual(self.mgr.get_channel("legado").health.status, "ok")

        self.assertTrue(self.mgr.disable_channel("legado"))
        with self.assertRaises(ChannelError) as cm:
            self.mgr.search("stars")
        self.assertEqual(cm.exception.code, "no_enabled_channels")
        self.assertTrue(self.mgr.enable_channel("legado"))

    def test_failed_source_is_isolated_and_recorded(self) -> None:
        good = make_source()
        bad = copy.deepcopy(good)
        bad["bookSourceUrl"] = "https://broken.test"
        bad["bookSourceName"] = "坏源"
        self.mgr.legado_store.import_from_text(
            json.dumps([good, bad], ensure_ascii=False), default_enabled=True
        )
        results = self.mgr.search("stars", channel_ids=["legado"], use_cache=False)
        self.assertEqual([r.title for r in results], ["三体", "球状闪电"])
        bad_id = legado_source_id("https://broken.test")
        good_id = legado_source_id("https://legado.test")
        bad_record = self.mgr.legado_store.get_source(bad_id)
        good_record = self.mgr.legado_store.get_source(good_id)
        self.assertTrue(bad_record.last_error)
        self.assertEqual(good_record.last_error, "")
        self.assertGreater(bad_record.last_checked_at, 0)
        tested_bad = self.mgr.get_adapter("legado").test_source(bad_id)
        self.assertFalse(tested_bad["ok"])
        self.assertEqual(tested_bad["status"], "error")
        with self.assertRaises(ChannelError) as cm:
            self.mgr.get_book_detail("legado", "malformed")
        self.assertEqual(cm.exception.code, "invalid_argument")

    @mock.patch(
        "minireader.plugins.builtin.online_books.legado_store.js_engine_available",
        return_value=False,
    )
    def test_only_pure_sources_are_queried(self, _engine) -> None:
        source = make_source()
        source["ruleSearch"]["bookList"] = "@js: return []"
        self.mgr.legado_store.import_from_text(json.dumps(source), default_enabled=True)
        self.assertEqual(self.mgr.search("stars", use_cache=False), [])
        self.assertFalse(self.http.calls)


class LegadoPluginProxyTests(unittest.TestCase):
    def test_plugin_exposes_source_management_proxies(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        plugin = OnlineBooksPlugin()
        ctx = PluginContext("online_books", get_data_dir_fn=lambda: Path(tmp.name) / "data")
        plugin.on_load(ctx)
        plugin.on_enable()
        try:
            self.assertEqual(plugin.legado_stats()["total"], 0)
            source = make_source()
            summary = plugin.import_legado_text(json.dumps(source, ensure_ascii=False))
            self.assertEqual(summary["added"], 1)
            sid = legado_source_id(source["bookSourceUrl"])
            records = plugin.list_legado_sources(keyword="测试")
            self.assertEqual([r.source_id for r in records], [sid])
            self.assertEqual(plugin.legado_source_groups(), ["精品"])
            self.assertIsNotNone(plugin.get_legado_source(sid))
            self.assertTrue(plugin.set_legado_source_enabled(sid, True))
            self.assertTrue(plugin.get_legado_source(sid).enabled)
            batch = plugin.batch_set_legado_enabled([sid], False)
            self.assertEqual(batch["updated"], 1)
            self.assertFalse(plugin.get_legado_source(sid).enabled)

            http = FakeHttp(flow_routes())
            manager = plugin.channel_manager
            adapter = manager.get_adapter("legado")
            manager.http_client = http
            adapter.http = http
            adapter.http_client = http
            plugin.set_legado_source_enabled(sid, True)
            result = plugin.test_legado_source(sid, keyword="stars")
            self.assertTrue(result["ok"], result)
            self.assertEqual(plugin.legado_stats()["enabled"], 1)
            self.assertEqual(plugin.remove_legado_sources([sid]), 1)
            self.assertEqual(plugin.legado_stats()["total"], 0)
            plugin.import_legado_text(json.dumps(source, ensure_ascii=False))
            self.assertEqual(plugin.clear_legado_sources(), 1)
            self.assertEqual(plugin.list_legado_sources(), [])
        finally:
            plugin.on_unload()


# Task 10: pure-Python batch management and concurrent validation tests.
# Imported after local fixtures are defined because the shared cases build
# sources through ``make_source``; unittest discovers the imported classes.
from tests.legado_task10_cases import (  # noqa: F401, E402
    LegadoBatchValidationTests,
    LegadoBulkStoreTests,
)


if __name__ == "__main__":
    unittest.main()
