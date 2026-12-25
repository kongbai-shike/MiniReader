# -*- coding: utf-8 -*-
"""Regression tests for Legado engine compatibility Task 11.

The suite is pure Python/headless.  JavaScript tests are skipped when the
optional V8 runtime is absent; optional codec tests skip their one case when
that codec is not installed.
"""

from __future__ import annotations

import gzip
import importlib.util
import importlib
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bs4 import BeautifulSoup

from minireader.plugins.builtin.online_books.channels.http_client import (
    HttpClient,
    _decode_content_encoding,
)
from minireader.plugins.builtin.online_books.channels.base import ChannelError
from minireader.plugins.builtin.online_books.channels.legado import LegadoChannelAdapter
from minireader.plugins.builtin.online_books import legado_js as legado_js_module
from minireader.plugins.builtin.online_books.legado_js import (
    JSState,
    eval_js,
    js_engine_available,
)
from minireader.plugins.builtin.online_books.legado_rules import (
    _apply_cleanup,
    apply_replace_regex,
    extract_text,
    extract_texts,
)


class LegadoSelectorAndPathTests(unittest.TestCase):
    def test_css_legacy_and_xpath_selectors(self) -> None:
        soup = BeautifulSoup(
            '<div><p class="a" id="lead">1</p><span>x</span><p class="a">2</p></div>',
            "html.parser",
        )
        cases = {
            "@css:p.a@text": ["1", "2"],
            "@CSS:p.a@text": ["1", "2"],
            "tag.p@text": ["1", "2"],
            "class.a@text": ["1", "2"],
            "#lead@text": ["1"],
            "@XPATH://p[@class='a']/text()": ["1", "2"],
            "@xpath://p[@class='a']/text()": ["1", "2"],
        }
        for rule, expected in cases.items():
            with self.subTest(rule=rule):
                self.assertEqual(extract_texts(soup, rule), expected)
                self.assertEqual(extract_text(soup, rule), expected[0])

    def test_jsonpath_filter_length_slice_recursive_and_concat(self) -> None:
        data = {
            "items": [
                {"name": "a", "score": 1, "tags": ["x"]},
                {"name": "b", "score": 3, "tags": ["y", "z"]},
            ]
        }
        self.assertEqual(
            extract_texts(data, "$.items[?(@.score > 1)].name"), ["b"]
        )
        self.assertEqual(
            extract_texts(data, "$.items[?(@.name == 'a')].name"), ["a"]
        )
        self.assertEqual(extract_texts(data, "$.items.length"), ["2"])
        self.assertEqual(extract_texts(data, "$.items[0:2].name"), ["a", "b"])
        self.assertEqual(extract_texts(data, "$..name"), ["a", "b"])
        self.assertEqual(extract_texts(data, "$.items[-1].name"), ["b"])
        self.assertEqual(extract_texts(data, "$.items[*].tags[*]"), ["x", "y", "z"])
        self.assertEqual(
            extract_texts(data, "$.items[*].name%%$.items[*].score"),
            ["a", "1", "b", "3"],
        )

    def test_percent_percent_combines_html_matches(self) -> None:
        soup = BeautifulSoup(
            '<div><p class="a">1</p><span>x</span><p class="a">2</p></div>',
            "html.parser",
        )
        self.assertEqual(extract_texts(soup, "p.a@text%%span@text"), ["1", "x", "2"])
        data = {"items": [{"name": "a"}, {"name": "b"}]}
        self.assertEqual(extract_texts(data, "@json:$.items[*].name"), ["a", "b"])

    def test_regex_cleanup_flags_first_only_and_invalid_pattern(self) -> None:
        self.assertEqual(_apply_cleanup("XxXx", "(?i)x", "Z", False), "ZZZZ")
        self.assertEqual(_apply_cleanup("hello hello", "hello", "X", True), "X hello")
        self.assertEqual(_apply_cleanup("abc", "[bad", "x", False), "abc")
        self.assertEqual(
            _apply_cleanup("xHello123", "^x(?i)hello\\d+$", "ok", False), "ok"
        )
        corrected = "keep ad1 tail ad2"
        self.assertEqual(
            apply_replace_regex(corrected, "##ad\\d###"), "keep  tail ad2"
        )
        self.assertEqual(
            apply_replace_regex(corrected, "##ad\\d##X"), "keep X tail X"
        )
        self.assertEqual(
            apply_replace_regex(corrected, "##ad\\d##X###"), "keep X tail ad2"
        )


class LegadoHttpTask11Tests(unittest.TestCase):
    def test_transfer_compression_decoders_nested(self) -> None:
        original = ("书源解码测试 " * 80).encode("utf-8")
        self.assertEqual(
            _decode_content_encoding(gzip.compress(original), "gzip", None, "t"), original
        )
        if importlib.util.find_spec("brotli") is not None:
            brotli = importlib.import_module("brotli")
            self.assertEqual(
                _decode_content_encoding(brotli.compress(original), "br", None, "t"),
                original,
            )
            nested = brotli.compress(gzip.compress(original))
            self.assertEqual(
                _decode_content_encoding(nested, "gzip, br", None, "t"), original
            )
        if importlib.util.find_spec("zstandard") is not None:
            zstandard = importlib.import_module("zstandard")
            packed = zstandard.ZstdCompressor().compress(original)
            self.assertEqual(
                _decode_content_encoding(packed, "zstd", None, "t"), original
            )

    def test_cookie_store_recalls_sets_and_removes_per_host(self) -> None:
        client = HttpClient()
        client.set_cookie("https://a.test/", "sid=abc; Path=/")
        client.set_cookie("https://a.test/", "theme=dark; Path=/")
        client.set_cookie("https://b.test/", "bid=2; Path=/")
        cookie_a = client.get_cookies_for_url("https://a.test/path")
        self.assertIn("sid=abc", cookie_a)
        self.assertIn("theme=dark", cookie_a)
        self.assertEqual(client.get_cookies_for_url("https://b.test/path"), "bid=2")
        client.remove_cookies("https://a.test/path")
        self.assertEqual(client.get_cookies_for_url("https://a.test/path"), "")
        self.assertEqual(client.get_cookies_for_url("https://b.test/path"), "bid=2")

    def test_legacy_chinese_charset_fallback(self) -> None:
        encoding = HttpClient()
        data = "中文编码测试".encode("gb18030")
        self.assertEqual(
            encoding._decode_text(data, "text/html; charset=gbk"), "中文编码测试"
        )
        traditional = "這是一個繁體中文的小說閱讀網頁內容"
        raw_big5 = traditional.encode("big5")
        # No declaration and a misleading declaration must both fall through
        # to charset_normalizer and recover Big5 rather than mojibake.
        self.assertEqual(encoding._decode_text(raw_big5, "text/html"), traditional)
        self.assertEqual(
            encoding._decode_text(
                b'<meta charset="utf-8">' + raw_big5, "text/html"
            ),
            '<meta charset="utf-8">' + traditional,
        )

    def test_decompression_limit_and_unknown_encoding(self) -> None:
        bomb = gzip.compress(b"a" * 4096)
        with self.assertRaises(ChannelError) as caught:
            _decode_content_encoding(bomb, "gzip", 64, "test")
        self.assertEqual(caught.exception.code, "response_too_large")
        with self.assertRaises(ChannelError) as caught:
            _decode_content_encoding(b"data", "made-up", None, "test")
        self.assertEqual(caught.exception.code, "invalid_response")

    def test_concurrent_rate_units_and_clamped_wait(self) -> None:
        adapter = LegadoChannelAdapter.__new__(LegadoChannelAdapter)
        adapter._rate_lock = threading.Lock()
        adapter._rate_next = {}

        def record(raw: str) -> SimpleNamespace:
            return SimpleNamespace(source_id="s1", raw={"concurrentRate": raw})

        self.assertEqual(adapter._rate_for_record(record("2/1000")), 500.0)
        self.assertEqual(adapter._rate_for_record(record("1/1s")), 1000.0)
        self.assertEqual(adapter._rate_for_record(record("1/秒")), 1000.0)
        self.assertEqual(adapter._rate_for_record(record("500ms")), 500.0)
        self.assertEqual(adapter._rate_for_record(record("0")), 0.0)
        with mock.patch(
            "minireader.plugins.builtin.online_books.channels.legado.time.monotonic",
            return_value=100.0,
        ), mock.patch(
            "minireader.plugins.builtin.online_books.channels.legado.time.sleep"
        ) as sleep:
            adapter._acquire_rate(record("1/10s"))
            adapter._acquire_rate(record("1/10s"))
            sleep.assert_called_once_with(2.0)


@unittest.skipUnless(js_engine_available(), "optional py_mini_racer runtime not installed")
class LegadoJsTask11Tests(unittest.TestCase):
    def test_declarative_js_lib_metadata_is_not_executed_as_javascript(self) -> None:
        for metadata in (
            '{"crypto": "https://cdn.example/crypto-js.min.js"}',
            "https://cdn.example/code.js",
            '<script src="https://cdn.example/lib.js"></script>',
        ):
            with self.subTest(metadata=metadata):
                self.assertEqual(eval_js("1 + 2", source={"jsLib": metadata}), 3)
        self.assertEqual(
            eval_js(
                "square(5)",
                source={"jsLib": "<script>function square(n) { return n * n; }</script>"},
            ),
            25,
        )

    def test_chinese_conversion_and_java_string_factory(self) -> None:
        code = (
            "java.t2s('繁體小說測試') + '|' + java.s2t('简体小说测试') + '|' + "
            "Java.type('java.lang.String').valueOf('abc').length() + '|' + "
            "String(Java.type('java.lang.String').valueOf('xyz'))"
        )
        self.assertEqual(eval_js(code), "繁体小说测试|簡體小說測試|3|xyz")

    def test_java_arrays_and_jsoup_result_handles(self) -> None:
        self.assertEqual(
            eval_js(
                "var a = Java.type('java.util.Arrays').asList(1, 2, 3); "
                "a.size() + '|' + a.get(2)"
            ),
            "3|3",
        )
        self.assertEqual(
            eval_js(
                "Java.type('java.util.Arrays').asList(['x', 'y']).join(',')"
            ),
            "x,y",
        )
        html = (
            '<div><p id="a">A</p><p id="b" class="keep">B</p>'
            '<p id="c" class="keep skip" data-x="1">C</p></div>'
        )
        self.assertEqual(
            eval_js(
                "result.select('p.keep').not('.skip').toArray().map("
                "function(e) { return e.attr('id'); })",
                result=html,
            ),
            ["b"],
        )
        self.assertEqual(
            eval_js(
                "result.select('p.keep').not('.skip').toJSON()", result=html
            ),
            '<p id="b" class="keep">B</p>',
        )
        self.assertEqual(
            eval_js(
                "result.select('#b').previousElementSibling().attr('id') + '|' + "
                "result.select('#b').nextElementSibling().attr('data-x') + '|' + "
                "result.select('p.keep').get(1).text()",
                result=html,
            ),
            "a|1|C",
        )

    def test_source_fields_and_variables_survive_stages(self) -> None:
        state = JSState(
            source_key="https://s.test",
            source_info={"bookSourceUrl": "https://s.test", "bookSourceName": "源"},
        )
        self.assertEqual(
            eval_js(
                "source.put('token', 'abc'); source.putVariable('v', '1'); source.get('token')",
                state=state,
            ),
            "abc",
        )
        self.assertEqual(state.source_info["token"], "abc")
        self.assertEqual(eval_js("source.get('token')", state=state), "abc")
        self.assertEqual(eval_js("source.getVariable('v')", state=state), "1")
        eval_js("source.putLoginHeader('{\"X-Test\":\"1\"}'); source.putLoginInfo({uid: 7})", state=state)
        self.assertEqual(eval_js("source.getLoginHeader()", state=state), '{"X-Test":"1"}')
        self.assertEqual(eval_js("source.getLoginInfoMap().get('uid')", state=state), 7)

    def test_book_and_chapter_state_survive_stages(self) -> None:
        state = JSState(source_key="https://s.test", source_info={})
        state.book = {"title": "书", "author": "作者"}
        state.chapter = {"title": "第一章"}
        eval_js("book.setReverseToc(true); book.note = 'n'; chapter.extra = 'c'", state=state)
        self.assertTrue(state.book["reverseToc"])
        self.assertEqual(state.book["note"], "n")
        self.assertEqual(state.chapter["extra"], "c")
        self.assertEqual(eval_js("book.reverseToc + '|' + chapter.extra", state=state), "true|c")
        self.assertEqual(eval_js("book.getVariable('missing')", state=state), None)

    def test_cookie_bridge_syncs_with_http_cookie_jar(self) -> None:
        client = HttpClient()
        state = JSState(source_key="https://s.test", source_info={})
        state.cookie_get = client.get_cookies_for_url
        state.cookie_sink = client.set_cookie
        state.cookie_remove = client.remove_cookies
        val = eval_js(
            "cookie.setCookie('https://s.test/', 'sid=abc; Path=/'); cookie.getCookie('https://s.test/p')",
            state=state,
        )
        self.assertIn("sid=abc", val)
        self.assertIn("sid=abc", client.get_cookies_for_url("https://s.test/p"))
        self.assertIn("sid=abc", eval_js("cookie.getCookie('https://s.test/p')", state=state))
        eval_js("cookie.replaceCookie('https://s.test/p', 'sid=xyz; Path=/')", state=state)
        self.assertIn("sid=xyz", client.get_cookies_for_url("https://s.test/p"))
        self.assertNotIn("sid=abc", client.get_cookies_for_url("https://s.test/p"))
        eval_js("cookie.removeCookie('https://s.test/p')", state=state)
        self.assertEqual(client.get_cookies_for_url("https://s.test/p"), "")

    def test_cache_ttl_and_removal(self) -> None:
        state = JSState(source_key="https://s.test", source_info={})
        self.assertEqual(
            eval_js("cache.put('k', 'v', 1); cache.get('k')", state=state), "v"
        )
        self.assertEqual(eval_js("cache.get('k')", state=state), "v")
        eval_js("cache.put('gone', 'v', 0.05)", state=state)
        time.sleep(0.08)
        self.assertIsNone(eval_js("cache.get('gone')", state=state))
        self.assertNotIn("gone", state.cache)
        eval_js("cache.delete('k')", state=state)
        self.assertNotIn("k", state.cache)

    @unittest.skipUnless(js_engine_available(), "需要可选的 V8 运行时")
    def test_large_jsoup_element_loop_batches_replay_calls(self) -> None:
        # Regression: 推书网's TOC script walks thousands of java.getElements
        # entries.  Per-element RPC replay was quadratic and could hang.
        html = (
            "<div>"
            + "".join(
                f'<a class="item" href="/c/{i}">Title {i}</a>'
                for i in range(500)
            )
            + "</div>"
        )
        state = JSState(source_key="https://s.test", source_info={})
        script = (
            "var es = java.getElements('div a.item'); var out = [];"
            "for (var i = es.size() - 1; i >= 0; i--) {"
            " var e = es.get(i); var h = e.attr('href');"
            " if (!h || !e.hasClass('item')) { continue; }"
            " out.push(e.text() + ':' + h); }"
            "result = es.size() + '|' + out.join(',');"
        )
        with mock.patch.object(
            legado_js_module, "_rpc_jsoup", wraps=legado_js_module._rpc_jsoup
        ) as rpc:
            value = eval_js(script, result=html, state=state)
        self.assertTrue(value.startswith("500|Title 499:/c/499,Title 498:/c/498,"))
        self.assertTrue(value.endswith(",Title 0:/c/0"))
        self.assertLessEqual(rpc.call_count, 4)

    def test_optional_dependency_packaging_is_declared(self) -> None:
        spec_path = Path(__file__).resolve().parents[1] / "MiniReader.spec"
        spec_text = spec_path.read_text(encoding="utf-8")
        for module_name in (
            "brotli",
            "zstandard",
            "charset_normalizer",
            "zhconv",
        ):
            self.assertIn(module_name, spec_text)


if __name__ == "__main__":
    unittest.main()
