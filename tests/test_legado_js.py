# -*- coding: utf-8 -*-
"""Headless tests for the pure-Python MiniRacer (V8) Legado JS layer.

No Qt, no real network and no desktop is required.  Native-V8 tests are
skipped cleanly when ``py_mini_racer`` is unavailable; the no-runtime fallback
and custom-factory tests always run.
"""

from __future__ import annotations

import ast
import base64
import copy
import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bs4 import BeautifulSoup

from minireader.plugins.builtin.online_books import legado_js
from minireader.plugins.builtin.online_books.channels.base import ChannelError
from minireader.plugins.builtin.online_books.legado_js import (
    JS_RUNTIME_UNAVAILABLE_MESSAGE,
    JSState,
    eval_js,
    js_engine_available,
    js_engine_override,
)
from minireader.plugins.builtin.online_books.legado_rules import (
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
)
from tests.test_legado_sources import FakeHttp, flow_routes, make_source

ROOT = Path(__file__).resolve().parents[1]
JS_MODULE_PATH = ROOT / "minireader" / "plugins" / "builtin" / "online_books" / "legado_js.py"
SPEC_PATH = ROOT / "MiniReader.spec"
REAL_DATASET = Path(
    r"C:\Users\pc\Downloads\（10月13日更新）800个超级精品源合集"
    r"\（10月13日更新）800个超级精品源合集.json"
)
HAS_RUNTIME = js_engine_available()


class JSFactoryAndStaticTests(unittest.TestCase):
    """Always-run checks that do not need the native V8 runtime."""

    def test_no_qt_import_and_no_process_or_dynamic_code_helpers(self) -> None:
        source = JS_MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        forbidden_import_roots = {"PySide6", "PyQt5", "PyQt6", "minireader"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], forbidden_import_roots)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], forbidden_import_roots)
        # JS host bridge must not expose Python's process/filesystem helpers.
        for name in ("subprocess", "os.system", "Popen"):
            self.assertNotIn(name, source.split("globalThis", 1)[-1])

    def test_optional_runtime_override_and_restore(self) -> None:
        before = js_engine_available()
        with js_engine_override(None):
            self.assertFalse(js_engine_available())
        self.assertEqual(js_engine_available(), before)

    def test_missing_runtime_raises_channel_error_not_system_error(self) -> None:
        with js_engine_override(None):
            self.assertFalse(js_engine_available())
            with self.assertRaises(ChannelError) as caught:
                eval_js("return 'never'")
        self.assertEqual(caught.exception.code, "unsupported_js")
        self.assertEqual(caught.exception.message, JS_RUNTIME_UNAVAILABLE_MESSAGE)
        self.assertIn("JS", caught.exception.message)

    def test_custom_factory_is_used_and_closed(self) -> None:
        class DummyEngine:
            def __init__(self) -> None:
                self.closed = False
                self.eval_calls = 0

            def eval(self, code: str, timeout_sec: float = 5.0) -> str:
                self.eval_calls += 1
                if self.eval_calls == 1:
                    return json.dumps({"type": "value", "value": 42})
                # The bridge also polls ``__minireader_rpc_pending`` after a
                # normal evaluation; real V8 returns undefined there.
                return None

            def close(self) -> None:
                self.closed = True

        engines: list[DummyEngine] = []

        def factory() -> DummyEngine:
            engine = DummyEngine()
            engines.append(engine)
            return engine

        with js_engine_override(factory):
            self.assertTrue(js_engine_available())
            self.assertEqual(eval_js("anything"), 42)
        self.assertEqual(len(engines), 1)
        self.assertTrue(engines[0].closed)

    def test_js_module_never_imports_qt(self) -> None:
        for path in (JS_MODULE_PATH,):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?m)^\s*(from|import)\s+(PySide6|PyQt5|PyQt6|minireader\.qt)\b")

    def test_spec_collects_native_runtime_files_when_available(self) -> None:
        if not SPEC_PATH.is_file():
            self.skipTest("MiniReader.spec not present")
        spec = SPEC_PATH.read_text(encoding="utf-8")
        self.assertIn("py_mini_racer", spec)
        self.assertIn("collect_dynamic_libs", spec)
        self.assertIn("collect_data_files", spec)


@unittest.skipUnless(HAS_RUNTIME, "py_mini_racer / V8 is not installed in this environment")
class NativeJSRuntimeTests(unittest.TestCase):
    """Real MiniRacer execution: values, variables, isolation and failures."""

    def test_values_and_legado_variables(self) -> None:
        self.assertEqual(eval_js("1 + 2"), 3)
        self.assertEqual(eval_js("'星' + '辰'"), "星辰")
        self.assertTrue(eval_js("true && 3 > 2"))
        self.assertIsNone(eval_js("undefined"))
        self.assertEqual(eval_js("JSON.stringify({a:1,b:['x',null]})"), '{"a":1,"b":["x",null]}')
        self.assertEqual(eval_js("[1, 2, 3].map(function(x){return x * 2})"), [2, 4, 6])

    def test_result_and_named_variables_are_injected(self) -> None:
        script = (
            "result + '|' + baseUrl + '|' + key + '|' + page + '|' + "
            "src + '|' + extra"
        )
        out = eval_js(
            script,
            result="R",
            base_url="https://legado.test/book/1",
            key="三 体",
            page=3,
            src="正文",
            variables={"extra": "E"},
        )
        self.assertEqual(out, "R|https://legado.test/book/1|三 体|3|正文|E")

    def test_unprefixed_helper_names_are_aliases(self) -> None:
        self.assertEqual(eval_js("md5Encode('hello')"), hashlib.md5(b"hello").hexdigest())
        self.assertEqual(eval_js("base64Decode('aGVsbG8=')"), "hello")
        self.assertEqual(eval_js("getString('$.s', '{\"s\":\"星\"}')"), "星")

    def test_sandbox_has_no_process_require_or_java_reflection(self) -> None:
        checks = {
            "process": "typeof process",
            "require": "typeof require",
            "java.lang": "typeof java.lang",
            "java.process": "typeof java.process",
            "module": "typeof module",
            "globalThis.process": "typeof globalThis.process",
        }
        for label, script in checks.items():
            with self.subTest(label=label):
                self.assertEqual(eval_js(script), "undefined")
        # Our controlled helper set exists, and cannot reach Python modules.
        self.assertEqual(eval_js("typeof java.ajax"), "function")
        self.assertEqual(eval_js("typeof source.getVariable"), "function")
        self.assertEqual(
            eval_js("globalThis.constructor.constructor('return typeof process')()"),
            "undefined",
        )

    def test_file_ftp_and_scheme_less_http_requests_are_rejected(self) -> None:
        http = FakeHttp()
        with self.assertRaises(ChannelError) as caught:
            eval_js("java.ajax('file:///C:/Windows/win.ini')", http_client=http)
        self.assertEqual(caught.exception.code, "invalid_url")
        with self.assertRaises(ChannelError) as caught:
            eval_js("java.ajax('ftp://legado.test/book')", http_client=http)
        self.assertEqual(caught.exception.code, "invalid_url")
        with self.assertRaises(ChannelError) as caught:
            eval_js(
                "java.ajax('javascript:alert(1)')",
                base_url="https://legado.test/",
                http_client=http,
            )
        self.assertEqual(caught.exception.code, "invalid_url")
        self.assertEqual(http.calls, [])

    def test_infinite_loop_times_out_and_runtime_recovers(self) -> None:
        with self.assertRaises(ChannelError) as caught:
            eval_js("while (true) {}", timeout_sec=0.08)
        self.assertEqual(caught.exception.code, "js_error")
        self.assertIn("超时", caught.exception.message)
        self.assertEqual(eval_js("20 + 22"), 42)

    def test_runtime_error_is_wrapped_without_leaking_raw_exception(self) -> None:
        with self.assertRaises(ChannelError) as caught:
            eval_js("throw new Error('boom-runtime-message')")
        self.assertEqual(caught.exception.code, "js_error")
        self.assertIn("JS 执行失败", caught.exception.message)
        self.assertIn("boom-runtime-message", caught.exception.message)

    def test_invalid_timeout_argument_is_controlled_error(self) -> None:
        for value in (0, -1, float("inf"), float("nan")):
            with self.subTest(value=value):
                with self.assertRaises(ChannelError) as caught:
                    eval_js("1", timeout_sec=value)
                self.assertEqual(caught.exception.code, "js_error")


@unittest.skipUnless(HAS_RUNTIME, "py_mini_racer / V8 is not installed in this environment")
class LegadoJSHelperTests(unittest.TestCase):
    """Legado-compatible state, HTTP, crypto and selection helpers."""

    def setUp(self) -> None:
        self.state = JSState()
        self.source = {
            "bookSourceUrl": "https://legado.test",
            "variable": json.dumps({"token": "abc", "count": 2}),
        }
        self.http = FakeHttp(
            {
                "https://legado.test/api/text": "hello api",
                "https://legado.test/api/post": "POSTED",
                "https://legado.test/search": "SEARCHED",
            }
        )

    def run_js(self, script: str, **kwargs):
        kwargs.setdefault("state", self.state)
        kwargs.setdefault("source", self.source)
        kwargs.setdefault("http_client", self.http)
        kwargs.setdefault("base_url", "https://legado.test/")
        return eval_js(script, **kwargs)

    def test_source_variables_and_key(self) -> None:
        self.assertEqual(self.run_js("source.getKey()"), "https://legado.test")
        self.assertEqual(self.run_js("source.getVariable()"), {"token": "abc", "count": 2})
        self.assertEqual(self.run_js("source.getVariable().token"), "abc")
        self.assertEqual(
            self.run_js("source.putVariable('token', 'xyz'); source.getVariable().token"),
            "xyz",
        )
        self.assertEqual(self.state.source_variables["token"], "xyz")
        self.assertEqual(
            self.run_js("source.putVariable({added: true}); source.getVariable().added"),
            True,
        )

    def test_java_put_and_get_persist_across_evaluations(self) -> None:
        self.run_js("java.put('k', 'v'); java.put('n', 3);")
        self.assertEqual(self.state.java_values["k"], "v")
        self.assertEqual(self.run_js("java.get('k')"), "v")
        self.assertEqual(self.run_js("java.get('n') + 1"), 4)
        self.assertIsNone(self.run_js("java.get('missing-key')"))

    def test_cookie_round_trip_and_remove(self) -> None:
        self.run_js("cookie.setCookie('https://legado.test', 'a=b; c=d')")
        self.assertEqual(self.state.cookies["https://legado.test"], "a=b; c=d")
        self.assertEqual(self.run_js("cookie.getCookie('https://legado.test')"), "a=b; c=d")
        self.assertEqual(self.run_js("cookie.getCookie('https://legado.test', 'a')"), "b")
        self.assertEqual(self.run_js("cookie.getCookie('https://legado.test', 'c')"), "d")
        self.run_js("cookie.removeCookie('https://legado.test')")
        self.assertNotIn("https://legado.test", self.state.cookies)
        self.assertEqual(self.run_js("cookie.getCookie('https://legado.test')"), "")

    def test_cache_round_trip(self) -> None:
        self.run_js("cache.put('key', 'value', 60)")
        self.assertEqual(self.state.cache["key"], "value")
        self.assertEqual(self.run_js("cache.get('key')"), "value")
        self.assertIsNone(self.run_js("cache.get('missing-key')"))

    def test_java_log_and_toast_collect_messages(self) -> None:
        self.run_js("java.log('first'); java.log('second'); java.toast('提示')")
        self.assertEqual(self.state.logs, ["first", "second", "提示"])

    def test_http_ajax_connect_get_and_post(self) -> None:
        self.assertEqual(self.run_js("java.ajax('https://legado.test/api/text')"), "hello api")
        self.assertEqual(self.run_js("java.connect('https://legado.test/api/text')"), "hello api")
        self.assertEqual(
            self.run_js("java.get('https://legado.test/api/text', {'X-Get': 'yes'})"),
            "hello api",
        )
        self.assertEqual(
            self.run_js("java.post('https://legado.test/api/post', 'a=1&b=2', {'X-Post': 'yes'})"),
            "POSTED",
        )
        self.assertEqual(
            self.run_js("java.ajax('/search')"),
            "SEARCHED",
        )
        calls = self.http.calls
        self.assertEqual(len(calls), 5)
        self.assertEqual(calls[0]["method"], "GET")
        self.assertEqual(calls[0]["url"], "https://legado.test/api/text")
        self.assertEqual(calls[1]["method"], "GET")
        self.assertEqual(calls[2]["method"], "GET")
        self.assertEqual(calls[2]["headers"], {"X-Get": "yes"})
        self.assertEqual(calls[3]["method"], "POST")
        self.assertEqual(calls[3]["url"], "https://legado.test/api/post")
        self.assertEqual(calls[3]["body"], "a=1&b=2")
        self.assertEqual(calls[3]["headers"], {"X-Post": "yes"})
        self.assertEqual(calls[4]["url"], "https://legado.test/search")

    def test_md5_base64_hex_and_time_helpers(self) -> None:
        hello_md5 = hashlib.md5(b"hello").hexdigest()
        self.assertEqual(self.run_js("java.md5Encode('hello')"), hello_md5)
        self.assertEqual(self.run_js("java.md5Encode16('hello')"), hello_md5[8:24])
        self.assertEqual(self.run_js("java.base64Encode('三体')"), "5LiJ5L2T")
        self.assertEqual(self.run_js("java.base64Decode('5LiJ5L2T')"), "三体")
        self.assertEqual(self.run_js("java.hexDecodeToString('e4b889e4bd93')"), "三体")
        self.assertEqual(self.run_js("java.encodeURI('a b')"), "a%20b")
        formatted = self.run_js("java.timeFormat(1700000000000)")
        self.assertRegex(formatted, r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}$")

    def test_cryptojs_hashes_and_encodings(self) -> None:
        self.assertEqual(
            self.run_js("CryptoJS.MD5('hello').toString()"),
            hashlib.md5(b"hello").hexdigest(),
        )
        self.assertEqual(
            self.run_js("CryptoJS.SHA256('hello').toString()"),
            hashlib.sha256(b"hello").hexdigest(),
        )
        self.assertEqual(
            self.run_js("CryptoJS.enc.Base64.stringify(CryptoJS.enc.Utf8.parse('hello'))"),
            "aGVsbG8=",
        )
        self.assertEqual(
            self.run_js("CryptoJS.enc.Utf8.stringify(CryptoJS.enc.Base64.parse('aGVsbG8='))"),
            "hello",
        )

    def test_java_get_string_and_get_string_list_with_content(self) -> None:
        self.assertEqual(
            self.run_js("java.getString('tag.p@text', '<html><p>本地内容</p></html>')"),
            "本地内容",
        )
        self.assertEqual(
            self.run_js("java.getString('$.s', '{\"s\":\"星\"}')"),
            "星",
        )
        self.assertEqual(
            self.run_js("java.getStringList('tag.li@text', '<ul><li>A</li><li>B</li></ul>')"),
            ["A", "B"],
        )

    def test_java_get_elements_reads_global_result(self) -> None:
        html = '<html><a href="/1">A</a><a href="/2">B</a></html>'
        out = self.run_js("java.getElements('tag.a')", result=html)
        self.assertEqual(out, ['<a href="/1">A</a>', '<a href="/2">B</a>'])
        self.assertEqual(self.run_js("java.getElements('tag.a').length", result=html), 2)

    def test_java_set_content_and_returned_elements_are_serializable(self) -> None:
        html = '<html><li class="book">A</li><li class="book">B</li></html>'
        out = self.run_js(
            "java.setContent(result);"
            "var items = java.getElement('li.book');"
            "items.length + '|' + items.first().text()",
            result=html,
        )
        self.assertEqual(out, "2|A")
        self.assertEqual(
            self.run_js(
                "java.setContent('<ul><li class=\"book\">C</li></ul>');"
                "java.getElement('li.book');"
            ),
            ['<li class="book">C</li>'],
        )

    def test_chapter_json_exposes_legado_bean_methods(self) -> None:
        self.state.chapter = {
            "title": "第一章 开端",
            "url": "https://legado.test/c/1",
            "index": 2,
            "bookUrl": "https://legado.test/b/1",
            "isVip": True,
            "isVolume": False,
        }
        out = self.run_js(
            "chapter.getTitle() + '|' + chapter.getUrl() + '|' + chapter.getIndex()"
            " + '|' + chapter.isVip() + '|' + chapter.isVolume()"
            " + '|' + chapter.isPay() + '|' + chapter.getBookUrl()"
            " + '|' + JSON.stringify(chapter)"
        )
        self.assertEqual(
            out,
            "第一章 开端|https://legado.test/c/1|2|true|false|false"
            "|https://legado.test/b/1|"
            '{"title":"第一章 开端","url":"https://legado.test/c/1",'
            '"index":2,"bookUrl":"https://legado.test/b/1"}',
        )

    def test_nashorn_java_string_methods_and_java_importer(self) -> None:
        digest = hashlib.md5(b"abc").hexdigest()
        self.assertEqual(
            self.run_js(
                "String(java.md5Encode('abc')) + '|' + java.md5Encode('abc').length()"
                " + '|' + JSON.stringify(java.md5Encode('abc'))"
            ),
            f"{digest}|32|\"{digest}\"",
        )
        self.assertEqual(
            self.run_js("java.md5Encode('abc').getBytes().length"),
            32,
        )
        self.assertEqual(
            self.run_js(
                "var imp = new JavaImporter();"
                "imp.importPackage(Packages.java.lang, Packages.javax.crypto.spec,"
                " Packages.javax.crypto, Packages.java.util);"
                "with (imp) { function probe() {"
                "  var key = SecretKeySpec([1,2,3], 'AES');"
                "  return typeof SecretKeySpec + '/' + typeof Cipher + '/'"
                "    + key.getAlgorithm() + '/' + Integer.parseInt('ff', 16);"
                "} } probe();"
            ),
            "function/object/AES/255",
        )
        self.assertEqual(
            self.run_js("String(new Packages.java.lang.String([65,66,67], 'UTF-8'))"),
            "ABC",
        )

    def test_nashorn_legacy_aes_decoder_compatibility(self) -> None:
        """Old book sources ship an AES decoder written for Rhino/Nashorn.

        The decoder relies on Java String methods (``.length()``, ``.getBytes``),
        ``with (javaImporter)`` closures, Java constructor calls without ``new``
        and ``Integer.parseInt``.  Reproduce the decoder from the real source
        family and verify an actual AES/CBC round trip instead of only checking
        that helper names exist.
        """

        first = b"0123456789abcdef"
        last = b"fedcba9876543210"
        key = hashlib.sha256(first).digest()
        md5hex = hashlib.md5(last).hexdigest().encode("ascii")
        iv = bytes((~(a ^ b)) & 0xFF for a, b in zip(md5hex, last))
        plain = "Nashorn AES 兼容测试".encode("utf-8")
        pad = 16 - len(plain) % 16
        aes, *_ = legado_js._crypto_modules()
        cipher = aes.new(key, aes.MODE_CBC, iv=iv).encrypt(plain + bytes([pad]) * pad)
        token = base64.b64encode(first + cipher + last).decode("ascii")
        decoder = """
            var imp = new JavaImporter();
            imp.importPackage(Packages.java.lang, Packages.javax.crypto.spec,
                Packages.javax.crypto, Packages.java.util, Packages.java.io);
            with (imp) {
                function decode(str) {
                    data = java.base64DecodeToByteArray(str);
                    datas = Arrays.copyOfRange(data, 16, data.length - 16);
                    k = String(Arrays.copyOfRange(data, 0, 16));
                    k = java.digestHex(k, 'sha-256');
                    ks = [];
                    length = k.length();
                    i = 0; i2 = 0;
                    while (i < length) {
                        i3 = i + 2;
                        ks[i2] = intToByte(Integer.parseInt(k.substring(i, i3), 16));
                        i2++; i = i3;
                    }
                    i = String(Arrays.copyOfRange(data, data.length - 16, data.length));
                    v = java.md5Encode(i);
                    bytes = i.getBytes(); bytes2 = v.getBytes();
                    ivs = [];
                    for (i = 0; i < 16; i++) ivs[i] = (bytes2[i] ^ bytes[i]) ^ (-1);
                    key = SecretKeySpec(ks, 'AES');
                    iv = IvParameterSpec(ivs);
                    var cipher = Cipher.getInstance('AES/CBC/PKCS5Padding');
                    cipher.init(2, key, iv);
                    return String(cipher.doFinal(datas));
                }
            }
            function intToByte(i) {
                var b = i & 0xFF;
                return b >= 128 ? -1 * (128 - b % 128) : b;
            }
            decode('__TOKEN__');
        """.replace("__TOKEN__", token)
        self.assertEqual(self.run_js(decoder), "Nashorn AES 兼容测试")

    def test_legacy_jsoup_collections_siblings_sorting_and_attributes(self) -> None:
        html = (
            '<html><body><ul class="books">'
            '<li data-order="20"><a href="b" data-id="2">Second</a></li>'
            '<li data-order="10"><a href="a" data-id="1">First</a></li>'
            '</ul><p>Intro</p><div class="after">Tail</div></body></html>'
        )
        script = r"""
var list = org.jsoup.Jsoup.parse(result).select('li');
list.sort(function (a, b) { return +a.attr('data-order') - +b.attr('data-order'); });
var ordered = list.map(function (el) { return el.select('a').text(); }).join(',');
var pair = String(list.first().select('a').attributes()[0]);
var intro = org.jsoup.Jsoup.parse(result).selectFirst('p');
var sibling = intro.nextElementSibling().text();
var collected = java.getElements('li').html();
var firstLink = java.getElements('li a').selectFirst('a').attr('href');
ordered + '|' + pair + '|' + sibling + '|' + (collected.indexOf('<a') >= 0) + '|' + firstLink;
"""
        self.assertEqual(
            eval_js(script, result=html),
            'First,Second|href="a"|Tail|true|b',
        )

    def test_legacy_hmac_connect_chain_and_rhino_string_declarations(self) -> None:
        expected64 = base64.b64encode(
            hmac.new(b"secret", b"payload", hashlib.sha256).digest()
        ).decode("ascii")
        expected_hex = hmac.new(b"secret", b"payload", hashlib.sha256).hexdigest()
        self.assertEqual(
            eval_js(
                "java.HMacBase64('payload', 'HmacSHA256', 'secret') + '|' +"
                " java.HMacHex('payload', 'HmacSHA256', 'secret')"
            ),
            expected64 + "|" + expected_hex,
        )
        chain = eval_js(
            "var raw = java.connect('https://legado.test/api/text');"
            "raw.raw().request().url() + '|' + raw.raw().body().string() + '|' + raw",
            http_client=FakeHttp({"https://legado.test/api/text": "hello api"}),
        )
        self.assertEqual(
            chain, "https://legado.test/api/text|hello api|hello api"
        )
        digest = hashlib.md5(b"abc").hexdigest()
        legacy = (
            "function f(key, iv) {\n"
            "    let key = 'override';\n"
            "    let iv = 'override';\n"
            "    return key + iv;\n"
            "}\n"
            "var source = 'x';\n"
            "java.md5Encode('abc').slice(8, 24) + '|' +\n"
            " 'a-b-c'.replaceAll(/-/g, '+') + '|' + f();"
        )
        self.assertEqual(
            eval_js(legacy), digest[8:24] + "|a+b+c|overrideoverride"
        )

    def test_jsoup_regex_pseudos_and_regex_attribute_selectors(self) -> None:
        html = (
            '<div class="wrap">'
            '<p style="text-align:center">noise</p>'
            '<p class="keep">Hello <b>World</b></p>'
            '<a><span>分类</span></a><a><span>其他</span></a>'
            '<a href="#skip">skip</a><a href="/good">good</a>'
            '<img alt="cover">'
            "</div>"
        )
        script = r"""
var r = org.jsoup.Jsoup.parse(result);
var styled = r.select('p[style~=(?i)text-align:center|color:red]');
var longText = r.select('p:matches([\\s\\S]{5,})');
var own = r.select('a:has(>:last-child:matchesOwn(^分类$))');
var negated = r.select('p:not(:matchesOwn(^noise$))');
var leftovers = r.select('[data-mr-regex-0-b7e4]');
var emptyCompare = r.select('img[alt*=]');
var notHash = r.select('a:not([href~=^#])');
book.setReverseToc(true);
styled.size() + '|' + longText.size() + '|' + own.text() + '|' +
    negated.attr('class') + '|' + leftovers.size() + '|' +
    emptyCompare.size() + '|' + book.reverseToc + '|' + notHash.size();
"""
        self.assertEqual(eval_js(script, result=html), "1|2|分类|keep|0|1|true|3")


@unittest.skipUnless(HAS_RUNTIME, "py_mini_racer / V8 is not installed in this environment")
class LegadoJSRuleChainTests(unittest.TestCase):
    """JS chains in every reading stage, both marker syntaxes and cleanup."""

    def test_js_markers_inline_and_cleanup_chains(self) -> None:
        soup = BeautifulSoup('<a href="/book/1">三体</a>', "html.parser")
        self.assertEqual(extract_text(soup, "tag.a@text@js:return result + '[JS]'##\\[JS\\]##"), "三体")
        self.assertEqual(extract_text(soup, "tag.a@text<js>return result + '·标签';</js>##·标签##"), "三体")
        self.assertEqual(extract_text(soup, "tag.a@text@{{ result + '·模板' }}##·模板##"), "三体")
        self.assertEqual(extract_text(soup, "tag.a@text@{{ result.toUpperCase() + '！' }}"), "三体！")
        self.assertEqual(extract_text(soup, "tag.a@text##三体##星辰"), "星辰")

    def test_js_search_url_template_and_options(self) -> None:
        base = "https://legado.test"
        tag_url = (
            "https://legado.test/s?q={{key}}&page={{page-1}}"
            "&token=<js>return 'abc';</js>"
        )
        spec = build_request(tag_url, base, key="stars", page=3, source=make_source())
        self.assertEqual(spec.url, "https://legado.test/s?q=stars&page=2&token=abc")
        self.assertEqual(spec.method, "GET")
        inline_url = "https://legado.test/s?q={{key}}&page={{page}}&token={{ 'abc' + '-inline' }}"
        spec2 = build_request(inline_url, base, key="stars", page=1, source=make_source())
        self.assertEqual(spec2.url, "https://legado.test/s?q=stars&page=1&token=abc-inline")

    def test_source_detection_only_counts_core_explicit_runtime_fields(self) -> None:
        source = make_source()
        self.assertFalse(source_uses_js(source))
        source["exploreUrl"] = "@js:return []"
        self.assertFalse(source_uses_js(source))
        source["ruleContent"]["content"] = "class.content@text@js:return result"
        self.assertTrue(source_uses_js(source))

    def test_full_reading_flow_with_js_at_every_stage(self) -> None:
        source = copy.deepcopy(make_source())
        source["ruleSearch"].update(
            {
                "name": "tag.a@text@js:return result + '·搜索'",
                "author": "class.author@text<js>return result.trim() + '·作者';</js>",
                "kind": "class.kind@text@{{ result + '·模板' }}",
                "lastChapter": "class.last@text@js:return result + '·尾章'",
                "coverUrl": "tag.img@src@js:return result",
                "bookUrl": "tag.a@href@js:return result",
            }
        )
        source["ruleBookInfo"].update(
            {
                "name": "class.title@text@js:return result + '（JS）'",
                "author": "class.author@text@js:return result + '·详情'",
                "status": "class.status@text<js>return result + '-已读';</js>",
                "intro": "class.intro@text@{{ result + '·模板简介' }}",
                "latestChapter": "class.latest@text@js:return result + '·最新'",
                "totalChapters": "class.total@text@js:return result.replace(/[^0-9]/g, '')",
                "coverUrl": "class.cover@src@js:return result",
                "tocUrl": "class.toc@href@js:return result",
            }
        )
        source["ruleToc"].update(
            {
                "chapterName": "tag.a@text@js:return result + '·目录'",
                "chapterUrl": "tag.a@href@js:return result",
                "isVip": "class.vip@text@js:return result === 'VIP'",
                "nextTocUrl": "class.next@href@js:return result || ''",
            }
        )
        source["ruleContent"].update(
            {
                "content": "class.content@text@js:return result + '（JS）'",
                "nextContentUrl": "class.next@href@js:return result",
            }
        )
        self.assertTrue(source_uses_js(source))

        http = FakeHttp(flow_routes())
        found = legado_search(source, "stars", http, page=1)
        self.assertEqual([meta.title for meta, _url in found], ["三体·搜索", "球状闪电·搜索"])
        meta, book_url = found[0]
        self.assertEqual(book_url, "https://legado.test/book/1")
        self.assertEqual(meta.author, "刘慈欣·作者")
        self.assertEqual(meta.category, "科幻·模板")
        self.assertEqual(meta.latest_chapter, "第一章 科学边界·尾章")
        self.assertEqual(meta.cover_url, "https://legado.test/img/1.jpg")

        detail, toc_url = legado_book_info(source, book_url, http)
        self.assertEqual(detail.title, "三体（JS）")
        self.assertEqual(detail.author, "刘慈欣·详情")
        self.assertEqual(detail.status, "完结-已读")
        self.assertEqual(detail.intro, "地球往事三部曲·模板简介")
        self.assertEqual(detail.latest_chapter, "第三章 三体游戏·最新")
        self.assertEqual(detail.total_chapters, 3)
        self.assertEqual(detail.cover_url, "https://legado.test/img/1.jpg")
        self.assertEqual(toc_url, "https://legado.test/toc/1")

        chapters = legado_toc(source, toc_url, http)
        self.assertEqual(
            [chapter.title for chapter in chapters],
            ["第一章·目录", "第二章·目录", "第三章·目录"],
        )
        self.assertEqual([chapter.index for chapter in chapters], [0, 1, 2])
        self.assertEqual(chapters[0].chapter_id, "https://legado.test/chapter/1")
        self.assertFalse(chapters[0].is_vip)
        self.assertFalse(chapters[1].is_vip)
        self.assertTrue(chapters[2].is_vip)

        content = legado_content(source, chapters[0].chapter_id, http)
        self.assertEqual(content, "第一页正文。保留内容。（JS）\n第二页正文。（JS）")

    def test_js_source_fails_cleanly_when_runtime_is_missing(self) -> None:
        source = copy.deepcopy(make_source())
        source["ruleSearch"]["name"] = "tag.a@text@js:return result + '·JS'"
        http = FakeHttp(flow_routes())
        with js_engine_override(None):
            with self.assertRaises(ChannelError) as caught:
                legado_search(source, "stars", http)
        self.assertEqual(caught.exception.code, "unsupported_js")
        # Search has already fetched the list page before extracting its first
        # JS field; the script failure is reported as a controlled ChannelError.
        self.assertEqual(len(http.calls), 1)


class LegadoSelectorAndRuntimeFallbackTests(unittest.TestCase):
    """Colon multi-index rules and explicit runtime-present/absent store modes."""

    def test_colon_multi_index_selectors(self) -> None:
        soup = BeautifulSoup(
            '<ul><li class="item">零</li><li class="item">一</li>'
            '<li class="item">二</li><li class="item">三</li></ul>',
            "html.parser",
        )
        self.assertEqual(
            extract_elements(soup, "class.item.1:2:3@text"), ["一", "二", "三"]
        )
        self.assertEqual(extract_elements(soup, "class.item.0:2@text"), ["零", "二"])
        self.assertEqual(extract_elements(soup, "class.item.-1:0@text"), ["三", "零"])
        # A bang suffix keeps excluding individual indices, including three.
        self.assertEqual(extract_elements(soup, "class.item!0:1:2@text"), ["三"])

    def _js_source(self) -> str:
        return json.dumps(
            {
                "bookSourceUrl": "https://js-runtime.example.test",
                "bookSourceName": "JS 运行模式书源",
                "searchUrl": "/s",
                "ruleSearch": {"name": "@js: result"},
            },
            ensure_ascii=False,
        )

    def test_unavailable_runtime_marks_supports_false_and_rejects_enable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                "minireader.plugins.builtin.online_books.legado_store.js_engine_available",
                return_value=False,
            ):
                store = LegadoSourceStore(Path(tmp) / "legado")
                try:
                    summary = store.import_from_text(
                        self._js_source(), default_enabled=True
                    )
                    record = store.query_sources(limit=None)[0]
                    stats = store.stats()
                    self.assertEqual(summary["js"], 1)
                    self.assertEqual(summary["runnable"], 0)
                    self.assertTrue(record.uses_js)
                    self.assertFalse(record.supports_js)
                    self.assertFalse(record.enabled)
                    self.assertTrue(record.unsupported_reason)
                    self.assertEqual(stats["unsupported"], 1)
                    self.assertEqual(store.query_sources(pure_only=True, limit=None), [])
                    self.assertFalse(store.set_enabled(record.source_id, True))
                    self.assertEqual(store.query_sources(enabled_only=True), [])
                finally:
                    store.close()

    @unittest.skipUnless(HAS_RUNTIME, "requires the optional mini-racer V8 runtime")
    def test_available_runtime_allows_enabling_a_js_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LegadoSourceStore(Path(tmp) / "legado")
            try:
                summary = store.import_from_text(self._js_source(), default_enabled=True)
                record = store.query_sources(limit=None)[0]
                self.assertEqual(summary["runnable"], 1)
                self.assertTrue(record.uses_js)
                self.assertTrue(record.supports_js)
                self.assertTrue(record.enabled)
                self.assertEqual(record.unsupported_reason, "")
                self.assertTrue(store.set_enabled(record.source_id, False))
                self.assertTrue(store.set_enabled(record.source_id, True))
                self.assertEqual(store.query_sources(enabled_only=True)[0].source_id, record.source_id)
                self.assertEqual(store.query_sources(pure_only=True, limit=None), [])
            finally:
                store.close()

    def test_reload_clears_stale_js_unsupported_error_when_runtime_returns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                "minireader.plugins.builtin.online_books.legado_store.js_engine_available",
                return_value=False,
            ):
                store = LegadoSourceStore(Path(tmp) / "legado")
                try:
                    # Updating an existing JS source in a runtime-less process
                    # records the unsupported marker as its last error.
                    store.import_from_text(self._js_source(), default_enabled=True)
                    store.import_from_text(self._js_source(), default_enabled=True)
                    record = store.query_sources(limit=None)[0]
                    self.assertEqual(record.last_error, JS_UNSUPPORTED_REASON)
                finally:
                    store.close()
            with mock.patch(
                "minireader.plugins.builtin.online_books.legado_store.js_engine_available",
                return_value=True,
            ):
                reloaded = LegadoSourceStore(Path(tmp) / "legado")
                try:
                    record = reloaded.query_sources(limit=None)[0]
                    self.assertTrue(record.uses_js)
                    self.assertTrue(record.supports_js)
                    self.assertEqual(record.last_error, "")
                    self.assertEqual(reloaded.stats()["errors"], 0)
                finally:
                    reloaded.close()


@unittest.skipUnless(HAS_RUNTIME, "py_mini_racer / V8 is not installed in this environment")
class LegadoP0CompatTests(unittest.TestCase):
    """Generic Legado JS compatibility: result Map, java.getCookie, headers & connect."""

    def test_result_plain_object_has_non_enumerable_map_methods(self) -> None:
        raw = {"abstract": "简介", "zero": 0, "empty": "", "flag": False}
        out = eval_js(
            """
            var ref = result;
            var initialKeys = Object.keys(result);
            var initialJson = JSON.stringify(result);
            var entryPairs = result.entrySet().map(function (e) {
              return [e.getKey(), e.getValue()];
            });
            var putRet = result.put("extra", "新");
            var sizeAfterPut = result.size();
            var removed = result.remove("extra");
            var removedMissing = result.remove("missing");
            return {
              sameRef: ref === result,
              initialKeys: initialKeys,
              initialJson: initialJson,
              abs: result.get("abstract"),
              zero: result.get("zero"),
              empty: result.get("empty"),
              flag: result.get("flag"),
              missingIsNull: result.get("missing") === null,
              hasAbs: result.containsKey("abstract"),
              hasMissing: result.containsKey("missing"),
              isEmpty: result.isEmpty(),
              keySet: result.keySet(),
              values: result.values(),
              entryPairs: entryPairs,
              putRet: putRet,
              sizeAfterPut: sizeAfterPut,
              removed: removed,
              removedMissingIsNull: removedMissing === null,
              finalKeys: Object.keys(result),
              finalJson: JSON.stringify(result)
            };
            """,
            result=raw,
        )
        self.assertTrue(out["sameRef"])
        self.assertEqual(out["initialKeys"], ["abstract", "zero", "empty", "flag"])
        self.assertEqual(json.loads(out["initialJson"]), raw)
        self.assertEqual(out["abs"], "简介")
        self.assertEqual(out["zero"], 0)
        self.assertEqual(out["empty"], "")
        self.assertIs(out["flag"], False)
        self.assertTrue(out["missingIsNull"])
        self.assertTrue(out["hasAbs"])
        self.assertFalse(out["hasMissing"])
        self.assertFalse(out["isEmpty"])
        self.assertEqual(out["keySet"], ["abstract", "zero", "empty", "flag"])
        self.assertEqual(out["values"], ["简介", 0, "", False])
        self.assertEqual(
            out["entryPairs"],
            [["abstract", "简介"], ["zero", 0], ["empty", ""], ["flag", False]],
        )
        self.assertEqual(out["putRet"], "新")
        self.assertEqual(out["sizeAfterPut"], 5)
        self.assertEqual(out["removed"], "新")
        self.assertTrue(out["removedMissingIsNull"])
        self.assertEqual(out["finalKeys"], ["abstract", "zero", "empty", "flag"])
        self.assertEqual(json.loads(out["finalJson"]), raw)

    def test_result_map_methods_do_not_clobber_own_json_fields(self) -> None:
        out = eval_js(
            """
            return {
              sizeField: result.size,
              getField: result.get,
              hasSize: result.containsKey("size"),
              keys: Object.keys(result)
            };
            """,
            result={"size": "100万字", "get": "literal"},
        )
        self.assertEqual(out["sizeField"], "100万字")
        self.assertEqual(out["getField"], "literal")
        self.assertTrue(out["hasSize"])
        self.assertEqual(out["keys"], ["size", "get"])

    def test_java_get_cookie_forwards_both_arguments(self) -> None:
        state = JSState()
        out = eval_js(
            """
            cookie.setCookie("https://legado.test", "sessionid=abc123; theme=dark");
            return {
              all: java.getCookie("https://legado.test"),
              sid: java.getCookie("https://legado.test", "sessionid"),
              theme: java.getCookie("https://legado.test", "theme"),
              missing: java.getCookie("https://legado.test", "nope")
            };
            """,
            state=state,
        )
        self.assertEqual(out["all"], "sessionid=abc123; theme=dark")
        self.assertEqual(out["sid"], "abc123")
        self.assertEqual(out["theme"], "dark")
        self.assertEqual(out["missing"], "")

    def test_source_header_merged_and_connect_accepts_second_headers_arg(self) -> None:
        class ResponseFakeHttp(FakeHttp):
            def request_response(
                self,
                url: str,
                *,
                method: str = "GET",
                body: str | None = None,
                headers: dict | None = None,
                encoding: str | None = None,
                channel_id: str | None = None,
                follow_redirects: bool = False,
            ) -> dict:
                text, final_url = self.request_text_with_url(
                    url,
                    method=method,
                    body=body,
                    headers=headers,
                    encoding=encoding,
                    channel_id=channel_id,
                )
                return {
                    "body": text,
                    "url": final_url,
                    "status": 200,
                    "headers": {},
                }

        http = ResponseFakeHttp(
            {
                "https://legado.test/ajax": "AJAX",
                "https://legado.test/get1": "GET1",
                "https://legado.test/get2": "GET2",
                "https://legado.test/post": "POST",
                "https://legado.test/conn1": "CONN1",
                "https://legado.test/conn2": "CONN2",
                "https://legado.test/conn3": "CONN3",
            }
        )
        source = {
            "bookSourceUrl": "https://legado.test",
            "header": json.dumps(
                {
                    "Referer": "https://origin.test/",
                    "User-Agent": "SourceUA",
                    "X-From": "source",
                }
            ),
        }
        out = eval_js(
            """
            var a = java.ajax("https://legado.test/ajax");
            var g1 = java.get("https://legado.test/get1").body();
            var g2 = java.get("https://legado.test/get2", {
              referer: "https://override-get.test/",
              "X-Only": "get"
            }).body();
            var p = java.post("https://legado.test/post", "a=1", {
              "X-From": "post"
            }).body();
            var c1 = java.connect("https://legado.test/conn1").body().string();
            var c2resp = java.connect(
              "https://legado.test/conn2",
              '{"referer":"https://override-conn.test/","Authorization":"Bearer tok"}'
            );
            var c3resp = java.connect(
              "https://legado.test/conn3",
              { Authorization: "Bearer obj" }
            );
            return {
              a: a,
              g1: g1,
              g2: g2,
              p: p,
              c1: c1,
              c2: c2resp.body().string(),
              c2Raw: c2resp.raw().string(),
              c2Str: c2resp.string(),
              c2BytesLen: c2resp.body().bytes().length,
              c3: c3resp.body().string()
            };
            """,
            source=source,
            http_client=http,
        )
        self.assertEqual(out["a"], "AJAX")
        self.assertEqual(out["g1"], "GET1")
        self.assertEqual(out["g2"], "GET2")
        self.assertEqual(out["p"], "POST")
        self.assertEqual(out["c1"], "CONN1")
        self.assertEqual(out["c2"], "CONN2")
        self.assertEqual(out["c2Raw"], "CONN2")
        self.assertEqual(out["c2Str"], "CONN2")
        self.assertEqual(out["c2BytesLen"], 5)
        self.assertEqual(out["c3"], "CONN3")

        by_url = {call["url"]: call["headers"] for call in http.calls}
        self.assertEqual(
            by_url["https://legado.test/ajax"],
            {
                "Referer": "https://origin.test/",
                "User-Agent": "SourceUA",
                "X-From": "source",
            },
        )
        self.assertEqual(
            by_url["https://legado.test/get1"],
            {
                "Referer": "https://origin.test/",
                "User-Agent": "SourceUA",
                "X-From": "source",
            },
        )
        self.assertEqual(
            by_url["https://legado.test/get2"],
            {
                "User-Agent": "SourceUA",
                "X-From": "source",
                "referer": "https://override-get.test/",
                "X-Only": "get",
            },
        )
        self.assertEqual(
            by_url["https://legado.test/post"],
            {
                "Referer": "https://origin.test/",
                "User-Agent": "SourceUA",
                "X-From": "post",
            },
        )
        self.assertEqual(
            by_url["https://legado.test/conn1"],
            {
                "Referer": "https://origin.test/",
                "User-Agent": "SourceUA",
                "X-From": "source",
            },
        )
        self.assertEqual(
            by_url["https://legado.test/conn2"],
            {
                "User-Agent": "SourceUA",
                "X-From": "source",
                "referer": "https://override-conn.test/",
                "Authorization": "Bearer tok",
            },
        )
        self.assertEqual(
            by_url["https://legado.test/conn3"],
            {
                "Referer": "https://origin.test/",
                "User-Agent": "SourceUA",
                "X-From": "source",
                "Authorization": "Bearer obj",
            },
        )

    def test_source_header_dict_and_invalid_json_handled_cleanly(self) -> None:
        http = FakeHttp(
            {
                "https://legado.test/dict": "DICT",
                "https://legado.test/bad": "BAD",
            }
        )
        eval_js(
            'java.ajax("https://legado.test/dict")',
            source={"header": {"X-Dict": "yes"}},
            http_client=http,
        )
        eval_js(
            'java.connect("https://legado.test/bad", \'{"X-Explicit":"ok"}\')',
            source={"header": "{not-json"},
            http_client=http,
        )
        self.assertEqual(http.calls[0]["headers"], {"X-Dict": "yes"})
        self.assertEqual(http.calls[1]["headers"], {"X-Explicit": "ok"})


@unittest.skipUnless(HAS_RUNTIME, "py_mini_racer / V8 is not installed in this environment")
class LegadoTaskBCompatTests(unittest.TestCase):
    """Task B: five high-priority generic Legado JS shims."""

    def test_source_remove_login_info_and_header_clear_state(self) -> None:
        state = JSState()
        source = {
            "bookSourceUrl": "https://legado.test",
            "loginHeader": '{"Authorization":"Bearer abc"}',
            "loginInfo": {"user": "demo"},
        }
        out = eval_js(
            """
            var beforeHdr = source.getLoginHeader();
            var beforeInfo = source.getLoginInfoMap().get("user");
            source.removeLoginHeader();
            source.removeLoginInfo();
            return {
              beforeHdr: beforeHdr,
              beforeInfo: beforeInfo,
              afterHdr: source.getLoginHeader(),
              afterInfoEmpty: source.getLoginInfoMap().isEmpty()
            };
            """,
            source=source,
            state=state,
        )
        self.assertEqual(out["beforeHdr"], '{"Authorization":"Bearer abc"}')
        self.assertEqual(out["beforeInfo"], "demo")
        self.assertEqual(out["afterHdr"], "")
        self.assertTrue(out["afterInfoEmpty"])
        self.assertEqual(state.source_info.get("loginHeader"), "")
        self.assertEqual(state.source_info.get("loginInfo"), {})

        persisted = eval_js(
            "({h: source.getLoginHeader(), empty: source.getLoginInfoMap().isEmpty()})",
            source={"bookSourceUrl": "https://legado.test"},
            state=state,
        )
        self.assertEqual(persisted["h"], "")
        self.assertTrue(persisted["empty"])

    def test_url_encoder_and_decoder_utf8_gbk_and_defaults(self) -> None:
        out = eval_js(
            """
            var encDef = Packages.java.net.URLEncoder.encode("三体 小说");
            var decDef = Packages.java.net.URLDecoder.decode(encDef);
            var encGbk = Packages.java.net.URLEncoder.encode("中文", "GBK");
            var decGbk = Packages.java.net.URLDecoder.decode(encGbk, "GBK");
            var decViaType = Java.type("java.net.URLDecoder").decode("%E4%B8%89%E4%BD%93+1", "UTF-8");
            var emptyEnc = Packages.java.net.URLEncoder.encode("");
            var emptyDec = Packages.java.net.URLDecoder.decode("");
            return {
              encDef: encDef,
              decDef: decDef,
              encGbk: encGbk,
              decGbk: decGbk,
              decViaType: decViaType,
              emptyEnc: emptyEnc,
              emptyDec: emptyDec
            };
            """
        )
        self.assertEqual(out["encDef"], "%E4%B8%89%E4%BD%93+%E5%B0%8F%E8%AF%B4")
        self.assertEqual(out["decDef"], "三体 小说")
        self.assertEqual(out["encGbk"], "%D6%D0%CE%C4")
        self.assertEqual(out["decGbk"], "中文")
        self.assertEqual(out["decViaType"], "三体 1")
        self.assertEqual(out["emptyEnc"], "")
        self.assertEqual(out["emptyDec"], "")

    def test_java_head_returns_response_and_merges_source_headers(self) -> None:
        class HeadFakeHttp(FakeHttp):
            def request_response(
                self,
                url: str,
                *,
                method: str = "GET",
                body: str | None = None,
                headers: dict | None = None,
                encoding: str | None = None,
                channel_id: str | None = None,
                follow_redirects: bool = False,
            ) -> dict:
                self.calls.append(
                    {"url": url, "method": method, "headers": dict(headers or {})}
                )
                return {
                    "body": "",
                    "url": url,
                    "status": 200,
                    "headers": {"Content-Length": ["128"]},
                }

        http = HeadFakeHttp()
        source = {
            "bookSourceUrl": "https://legado.test",
            "header": json.dumps({"Referer": "https://default.test/", "User-Agent": "SourceUA"}),
        }
        out = eval_js(
            """
            var r = java.head("https://legado.test/item", { referer: "https://head.test/" });
            return {
              status: r.statusCode(),
              body: r.body(),
              len: r.header("Content-Length")
            };
            """,
            source=source,
            http_client=http,
        )
        self.assertEqual(out, {"status": 200, "body": "", "len": "128"})
        self.assertEqual(http.calls[0]["method"], "HEAD")
        self.assertEqual(
            http.calls[0]["headers"],
            {"User-Agent": "SourceUA", "referer": "https://head.test/"},
        )

    def test_java_split_not_blank_edges(self) -> None:
        out = eval_js(
            """
            return {
              csv: java.splitNotBlank("玄幻, , 都市,  ,科幻", ","),
              ws: java.splitNotBlank("甲   乙\\t丙\\n"),
              empty: java.splitNotBlank("", ","),
              blank: java.splitNotBlank("   ", ","),
              nil: java.splitNotBlank(null, ","),
              multi: java.splitNotBlank("a,b; c , ; d", ",", ";"),
              literalBadRegex: java.splitNotBlank("x[y[ ", "[")
            };
            """
        )
        self.assertEqual(out["csv"], ["玄幻", "都市", "科幻"])
        self.assertEqual(out["ws"], ["甲", "乙", "丙"])
        self.assertEqual(out["empty"], [])
        self.assertEqual(out["blank"], [])
        self.assertEqual(out["nil"], [])
        self.assertEqual(out["multi"], ["a", "b", "c", "d"])
        self.assertEqual(out["literalBadRegex"], ["x", "y"])

    def test_java_from_html_and_to_url(self) -> None:
        out = eval_js(
            """
            var u = java.toURL("https://legado.test/book/42?lang=zh#top");
            return {
              decoded: java.fromHtml("A &amp; B &lt;tag&gt; &quot;hi&quot; &#x4e2d;"),
              empty: java.fromHtml(""),
              proto: u.getProtocol(),
              host: u.getHost(),
              path: u.getPath(),
              query: u.getQuery(),
              ref: u.getRef(),
              full: u.toString()
            };
            """
        )
        self.assertEqual(out["decoded"], 'A & B <tag> "hi" 中')
        self.assertEqual(out["empty"], "")
        self.assertEqual(out["proto"], "https")
        self.assertEqual(out["host"], "legado.test")
        self.assertEqual(out["path"], "/book/42")
        self.assertEqual(out["query"], "lang=zh")
        self.assertEqual(out["ref"], "top")
        self.assertEqual(out["full"], "https://legado.test/book/42?lang=zh#top")


@unittest.skipUnless(HAS_RUNTIME, "py_mini_racer / V8 is not installed in this environment")
class LegadoTaskFCompatTests(unittest.TestCase):
    """Task F: five medium-priority generic Legado JS shims."""

    def test_simple_date_format_locale_and_java_date_including_invalid(self) -> None:
        out = eval_js(
            """
            var sdf = new Packages.java.text.SimpleDateFormat("yyyy-MM-dd HH:mm", Packages.java.util.Locale.CHINA);
            sdf.setTimeZone("UTC");
            var formatted = sdf.format(new Packages.java.util.Date(1704067200000));
            var literalFmt = new Packages.java.text.SimpleDateFormat("yyyy'年'MM'月'dd'日'");
            literalFmt.setTimeZone("UTC+8");
            var shanghai = literalFmt.format(1704067200);
            var invalid = sdf.format("not-a-date");
            var nanVal = sdf.format(NaN);
            return {
              formatted: formatted,
              shanghai: shanghai,
              invalid: invalid,
              nanVal: nanVal,
              localeStr: Packages.java.util.Locale.CHINA.toString()
            };
            """
        )
        self.assertEqual(out["formatted"], "2024-01-01 00:00")
        self.assertEqual(out["shanghai"], "2024年01月01日")
        self.assertEqual(out["invalid"], "")
        self.assertEqual(out["nanVal"], "")
        self.assertEqual(out["localeStr"], "zh_CN")

    def test_java_time_format_utc_with_timezone_offsets(self) -> None:
        out = eval_js(
            """
            return {
              utc: java.timeFormatUTC(1704067200000, "yyyy-MM-dd HH:mm", 0),
              plus8: java.timeFormatUTC(1704067200000, "yyyy-MM-dd HH:mm", 8),
              minus5: java.timeFormatUTC(1704067200000, "yyyy-MM-dd HH:mm", -5),
              strOffset: java.timeFormatUTC(1704067200000, "yyyy-MM-dd HH:mm", "UTC+05:30"),
              invalid: java.timeFormatUTC("bad", "yyyy-MM-dd HH:mm", 8)
            };
            """
        )
        self.assertEqual(out["utc"], "2024-01-01 00:00")
        self.assertEqual(out["plus8"], "2024-01-01 08:00")
        self.assertEqual(out["minus5"], "2023-12-31 19:00")
        self.assertEqual(out["strOffset"], "2024-01-01 05:30")
        self.assertEqual(out["invalid"], "")

    def test_pattern_compile_matcher_find_group_and_mismatch(self) -> None:
        out = eval_js(
            """
            var p = Packages.java.util.regex.Pattern.compile("book-(\\\\d+)(?:-([a-z]+))?", Packages.java.util.regex.Pattern.CASE_INSENSITIVE);
            var m = p.matcher("id=BOOK-12-ab, id=book-34");
            var hits = [];
            while (m.find()) {
              hits.push([m.group(0), m.group(1), m.group(2)]);
            }
            var miss = p.matcher("nothing here").find();
            var fullOk = Packages.java.util.regex.Pattern.compile("^\\\\d+$").matcher("12345").matches();
            var fullBad = Packages.java.util.regex.Pattern.compile("^\\\\d+$").matcher("12a").matches();
            return {
              hits: hits,
              groupCount: m.groupCount(),
              miss: miss,
              fullOk: fullOk,
              fullBad: fullBad
            };
            """
        )
        self.assertEqual(
            out["hits"],
            [["BOOK-12-ab", "12", "ab"], ["book-34", "34", None]],
        )
        self.assertEqual(out["groupCount"], 2)
        self.assertFalse(out["miss"])
        self.assertTrue(out["fullOk"])
        self.assertFalse(out["fullBad"])

    def test_linked_hashmap_hashset_and_collections_sort_reverse(self) -> None:
        out = eval_js(
            """
            var lhm = new Packages.java.util.LinkedHashMap();
            lhm.put("10", "ten");
            lhm.put("2", "two");
            lhm.put("a", "alpha");
            lhm.put("10", "TEN");
            var hs = new Packages.java.util.HashSet();
            var add1 = hs.add("x");
            var add2 = hs.add("x");
            hs.add("y");
            var nums = [3, 1, 2];
            Packages.java.util.Collections.sort(nums);
            var empty = [];
            Packages.java.util.Collections.sort(empty);
            var rev = ["a", "b", "c"];
            Packages.java.util.Collections.reverse(rev);
            return {
              keys: lhm.keySet(),
              ten: lhm.get("10"),
              add1: add1,
              add2: add2,
              setSize: hs.size(),
              hasY: hs.contains("y"),
              nums: nums,
              empty: empty,
              rev: rev
            };
            """
        )
        self.assertEqual(out["keys"], ["10", "2", "a"])
        self.assertEqual(out["ten"], "TEN")
        self.assertTrue(out["add1"])
        self.assertFalse(out["add2"])
        self.assertEqual(out["setSize"], 2)
        self.assertTrue(out["hasY"])
        self.assertEqual(out["nums"], [1, 2, 3])
        self.assertEqual(out["empty"], [])
        self.assertEqual(out["rev"], ["c", "b", "a"])

    def test_book_dur_chapter_index_and_title_are_read_only_with_defaults(self) -> None:
        defaults = eval_js(
            """
            book.durChapterIndex = 99;
            book.durChapterTitle = "hacked";
            return { idx: book.durChapterIndex, title: book.durChapterTitle };
            """
        )
        self.assertEqual(defaults, {"idx": 0, "title": ""})

        state = JSState()
        state.chapter = {"index": 7, "title": "第七章 试炼"}
        from_chapter = eval_js(
            "({idx: book.durChapterIndex, title: book.durChapterTitle})",
            state=state,
        )
        self.assertEqual(from_chapter, {"idx": 7, "title": "第七章 试炼"})

        state2 = JSState()
        state2.book = {"durChapterIndex": 12, "durChapterTitle": "第十二章"}
        state2.chapter = {"index": 3, "title": "第三章"}
        from_book = eval_js(
            "({idx: book.durChapterIndex, title: book.durChapterTitle})",
            state=state2,
        )
        self.assertEqual(from_book, {"idx": 12, "title": "第十二章"})


class LegadoStdJavaCompatTests(unittest.TestCase):
    """Generic Java/Rhino stdlib and Legado JsExtensions sandbox shims."""

    def test_big_integer_arithmetic_bitwise_and_bytes(self) -> None:
        result = eval_js(
            """
            var BI = Packages.java.math.BigInteger;
            var max64 = new BI("18446744073709551615");
            var one = BI.ONE;
            var shifted = max64.xor(one).shiftRight(2).and(new BI("ff", 16));
            var fromBytes = new BI([-128]);
            var modNeg = new BI("-3").mod(new BI("5"));
            var viaType = Java.type("java.math.BigInteger").valueOf(42);
            ({
                shifted: shifted.toString(),
                intVal: new BI("2147483648").intValue(),
                fromBytes: fromBytes.toString(),
                toBytes: new BI("255").toByteArray(),
                modNeg: modNeg.toString(),
                viaType: viaType.add(BI.TEN).toString(16),
                bitLen: max64.bitLength(),
                eq: new BI("123").equals(BI.valueOf(123)),
                cmp: BI.ZERO.compareTo(BI.ONE),
                pow: new BI("2").pow(70).toString(),
                testBit: new BI("5").testBit(2),
                setBit: new BI("4").setBit(0).toString(),
                andNot: new BI("7").andNot(new BI("2")).toString(),
                notVal: new BI("0").not().toString(),
            })
            """
        )
        self.assertEqual(result["shifted"], "255")
        self.assertEqual(result["intVal"], -2147483648)
        self.assertEqual(result["fromBytes"], "-128")
        self.assertEqual(result["toBytes"], [0, -1])
        self.assertEqual(result["modNeg"], "2")
        self.assertEqual(result["viaType"], "34")
        self.assertEqual(result["bitLen"], 64)
        self.assertTrue(result["eq"])
        self.assertEqual(result["cmp"], -1)
        self.assertEqual(result["pow"], str(2**70))
        self.assertTrue(result["testBit"])
        self.assertEqual(result["setBit"], "5")
        self.assertEqual(result["andNot"], "5")
        self.assertEqual(result["notVal"], "-1")

        with self.assertRaises(ChannelError):
            eval_js('new Packages.java.math.BigInteger("not-a-number")')

    def test_secure_random_fills_byte_arrays_and_scalar_helpers(self) -> None:
        result = eval_js(
            """
            var SR = Java.type("java.security.SecureRandom");
            var rng = new SR();
            var a = new Array(32).fill(0);
            var b = new Array(32).fill(0);
            rng.nextBytes(a);
            rng.nextBytes(b);
            var seed = rng.generateSeed(16);
            ({
                a: a,
                b: b,
                seedLen: seed.length,
                bounded: rng.nextInt(100),
                flag: rng.nextBoolean(),
            })
            """
        )
        self.assertEqual(len(result["a"]), 32)
        self.assertEqual(len(result["b"]), 32)
        self.assertTrue(all(-128 <= x <= 127 for x in result["a"]))
        self.assertNotEqual(result["a"], result["b"])
        self.assertEqual(result["seedLen"], 16)
        self.assertTrue(0 <= result["bounded"] < 100)
        self.assertIsInstance(result["flag"], bool)

    def test_byte_array_input_stream_and_gzip_input_stream_roundtrip(self) -> None:
        import gzip

        payload = "摸鱼阅读器 GZIP 流解压测试 🚀".encode("utf-8")
        compressed = [b - 256 if b > 127 else b for b in gzip.compress(payload)]
        result = eval_js(
            """
            var BAIS = Packages.java.io.ByteArrayInputStream;
            var GZIP = Java.type("java.util.zip.GZIPInputStream");
            var BAOS = Packages.java.io.ByteArrayOutputStream;
            var bais = new BAIS(result);
            var gz = new GZIP(bais);
            var out = new BAOS();
            var buf = new Array(8);
            var n;
            while ((n = gz.read(buf)) !== -1) {
                out.write(buf.slice(0, n));
            }
            gz.close();
            out.toString("UTF-8");
            """,
            result=compressed,
        )
        self.assertEqual(result, "摸鱼阅读器 GZIP 流解压测试 🚀")

        with self.assertRaises(ChannelError):
            eval_js(
                """
                var gz = new Packages.java.util.zip.GZIPInputStream(
                    new Packages.java.io.ByteArrayInputStream([1, 2, 3, 4])
                );
                gz.read([0, 0]);
                """
            )

    def test_byte_array_input_stream_offset_mark_reset_and_skip(self) -> None:
        result = eval_js(
            """
            var bais = new Packages.java.io.ByteArrayInputStream([10, 20, 30, 40, 50], 1, 3);
            var first = bais.read();
            bais.mark(10);
            var skipped = bais.skip(1);
            var afterSkip = bais.read();
            bais.reset();
            var rest = bais.readAllBytes();
            ({first: first, skipped: skipped, afterSkip: afterSkip, rest: rest, avail: bais.available()})
            """
        )
        self.assertEqual(
            result,
            {"first": 20, "skipped": 1, "afterSkip": 40, "rest": [30, 40], "avail": 0},
        )

    def test_download_file_read_txt_file_sandbox_and_open_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = JSState(cache_dir=Path(tmp))
            result = eval_js(
                """
                var path = java.downloadFile("hello sandbox 缓存", "https://example.invalid/state.json");
                var readBack = java.readTxtFile(path);
                var missing = java.readTxtFile("does/not/exist.txt");
                var traversal = java.readTxtFile("../outside.txt");
                var absAttempt = java.readTxtFile("/etc/passwd");
                java.openUrl("https://example.invalid/login");
                ({path: path, readBack: readBack, missing: missing, traversal: traversal, absAttempt: absAttempt})
                """,
                state=state,
            )
            self.assertTrue(result["path"].startswith("cache/"))
            self.assertEqual(result["readBack"], "hello sandbox 缓存")
            self.assertEqual(result["missing"], "")
            self.assertEqual(result["traversal"], "")
            self.assertEqual(result["absAttempt"], "")
            self.assertIn("[openUrl] https://example.invalid/login", state.logs)
            # Persists inside sandboxed cache_dir so a fresh JSState reads it back.
            disk_file = Path(tmp) / result["path"]
            self.assertTrue(disk_file.is_file())
            fresh = JSState(cache_dir=Path(tmp))
            self.assertEqual(
                eval_js(f'java.readTxtFile("{result["path"]}")', state=fresh),
                "hello sandbox 缓存",
            )
        # In-memory state (cache_dir=None) also supports same-script write+read.
        mem_state = JSState()
        self.assertEqual(
            eval_js(
                'var p = java.downloadFile("mem-only", "https://example.invalid/m.json"); java.readTxtFile(p);',
                state=mem_state,
            ),
            "mem-only",
        )

    def test_inline_template_js_receives_node_with_map_get(self) -> None:
        from minireader.plugins.builtin.online_books.legado_rules import legado_search

        source = {
            "bookSourceUrl": "https://example.invalid",
            "bookSourceName": "InlineResultSource",
            "searchUrl": "https://example.invalid/search?q={{key}}",
            "ruleSearch": {
                "bookList": "$.items[*]",
                "name": "$.title",
                "author": "$.author",
                "bookUrl": "https://example.invalid/book/{{$.id}}",
                "intro": "{{String(result.get('abstract') || '').trim()}}",
            },
        }
        payload = json.dumps({
            "items": [
                {"id": "1", "title": "书甲", "author": "作者", "abstract": "  简介正文  "}
            ]
        })
        fake = FakeHttp({
            "https://example.invalid/search?q=%E6%B5%8B%E8%AF%95": payload,
        })
        hits = legado_search(
            source,
            "测试",
            http_client=fake,
            js_state=JSState(),
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][0].intro, "简介正文")


class RealLegadoDatasetTests(unittest.TestCase):
    """Acceptance counts against the user-provided real 852-source dataset."""

    @unittest.skipUnless(REAL_DATASET.is_file(), "real Legado dataset not installed")
    def test_real_dataset_import_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LegadoSourceStore(Path(tmp) / "plugin_data")
            try:
                text = REAL_DATASET.read_text(encoding="utf-8-sig")
                summary = store.import_from_text(text)
                stats = store.stats()
            finally:
                store.close()
        self.assertEqual(summary["imported"], 852)
        self.assertEqual(summary["js"], 485)
        self.assertEqual(summary["pure"], 367)
        self.assertEqual(summary["runnable"], 852)
        self.assertEqual(stats["total"], 852)
        self.assertEqual(stats["js"], 485)
        self.assertEqual(stats["pure"], 367)
        self.assertEqual(stats["unsupported"], 0)
        self.assertEqual(stats["errors"], 0)

    def test_build_default_import_does_not_switch_enabled(self) -> None:
        # Store-independent check mirroring the legacy import defaults.
        with tempfile.TemporaryDirectory() as tmp:
            store = LegadoSourceStore(Path(tmp) / "plugin_data")
            try:
                summary = store.import_from_text(json.dumps([make_source()]))
                self.assertEqual(summary["imported"], 1)
                self.assertEqual(store.stats()["enabled"], 0)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
