# -*- coding: utf-8 -*-
"""Regression tests for URL, inline-template and JS compatibility repairs.

These tests are pure Python (no Qt, no network).  V8-dependent tests skip when
the optional ``py_mini_racer`` runtime is not installed.
"""

from __future__ import annotations

import base64
import re
import unittest
from unittest import mock
from urllib.parse import unquote

from minireader.plugins.builtin.online_books import legado_js
from minireader.plugins.builtin.online_books.channels.http_client import HttpClient
from minireader.plugins.builtin.online_books.legado_js import (
    build_js_state,
    eval_js,
    js_engine_available,
)
from minireader.plugins.builtin.online_books.legado_rules import (
    _parse_root,
    _split_template_options,
    _split_suffix,
    build_request,
    extract_elements,
    extract_list,
    extract_text,
    extract_texts,
)


class UnicodeRequestTests(unittest.TestCase):
    def test_iri_url_is_percent_encoded_for_request_line(self) -> None:
        url = HttpClient()._prepare_url(
            "https://例子.test/书/三体?q={key}#节", {"page": "1"}
        )
        self.assertTrue(url.isascii())
        self.assertIn("xn--fsqu00a.test", url)
        self.assertIn("%E4%B9%A6/%E4%B8%89%E4%BD%93", url)
        # Existing percent escapes and parameters stay intact.
        self.assertIn("q=%7Bkey%7D&page=1", url)
        self.assertTrue(url.endswith("#%E8%8A%82"))

    def test_userinfo_host_space_and_existing_escapes(self) -> None:
        url = HttpClient()._prepare_url(
            "http://user:p@ss@例子.test/书%20名/a b?q=中文 空格&x=%E4%B8%AD", {}
        )
        self.assertTrue(url.isascii())
        self.assertIn("user:p%40ss@xn--fsqu00a.test", url)
        self.assertIn("/%E4%B9%A6%20%E5%90%8D/a%20b", url)
        self.assertIn("q=%E4%B8%AD%E6%96%87+%E7%A9%BA%E6%A0%BC", url)
        self.assertTrue(url.endswith("x=%E4%B8%AD"))

    def test_options_and_unicode_url_through_build_request(self) -> None:
        spec = build_request(
            'https://例子.test/搜索?q=三体 结束&page=2,{"charset":"gbk","method":"POST"}',
            "https://例子.test",
        )
        self.assertTrue(spec.url.isascii())
        self.assertIn("%E6%90%9C%E7%B4%A2", spec.url)
        self.assertIn("q=%E4%B8%89%E4%BD%93%20%E7%BB%93%E6%9D%9F", spec.url)
        self.assertEqual(spec.charset, "gbk")
        self.assertEqual(spec.method, "POST")
        self.assertEqual(unquote(spec.url).split("?")[1].split("&")[0], "q=三体 结束")


class InlineDollarRuleTests(unittest.TestCase):
    def test_dollar_jsonpath_inline_rule_uses_rule_engine(self) -> None:
        state = build_js_state({"bookSourceUrl": "https://s.test", "bookSourceName": "源"})
        item = {"sourceName": "某源", "sourceId": "123", "id": 7}
        for rule, expected in (
            ("{{$.sourceName}}", "某源"),
            ("{{$.sourceId}}", "123"),
            ("{{$.id}}", "7"),
        ):
            with self.subTest(rule=rule):
                self.assertEqual(extract_text(item, rule, js_state=state), expected)


class RequestOptionBoundaryTests(unittest.TestCase):
    def test_javascript_call_arguments_are_not_request_options(self) -> None:
        cases = [
            'buildRequestUrl(1203, {"keyWord": key, "page": page, "type": 0})',
            "java.get(su,{}).headers('Location')",
            'buildRequestUrl(1304, {"bookId": java.put("bid", id), "n": 1})',
        ]
        for template in cases:
            with self.subTest(template=template):
                url, options = _split_template_options(template)
                self.assertEqual(url, template)
                self.assertEqual(options, {})

    def test_trailing_json_or_legacy_options_are_still_split(self) -> None:
        url, options = _split_template_options(
            'https://example.test/search?q=a,b, {"method":"POST","body":"x,y",}'
        )
        self.assertEqual(url, "https://example.test/search?q=a,b")
        self.assertEqual(options, {"method": "POST", "body": "x,y"})
        url, options = _split_template_options("https://example.test/a,(x),{method:'GET'}")
        self.assertEqual(url, "https://example.test/a,(x)")
        self.assertEqual(options, {"method": "GET"})


class LegacyRuleCompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.node = _parse_root(
            '<html><body><ul>'
            '<li class="book odd"><a href="/1">one</a></li>'
            '<li class="book even"><a href="/2">two</a></li>'
            '<li class="book last"><a href="/3">three</a></li>'
            '</ul><div class="box"><dl><dd>DD</dd></dl></div>'
            '<table><tr><td class="info_text">作者：张三</td></tr></table>'
            '</body></html>'
        )

    def test_nested_braces_inside_inline_js_template(self) -> None:
        template = (
            '{{(function(){var info={a:1};var key="data-mid=";'
            'return "V"+info.a+key+({b:2}).b;})()}}'
        )
        self.assertEqual(extract_text({"k": "x"}, template), "V1data-mid=2")

    def test_leading_plus_order_marker_for_css_and_default_rules(self) -> None:
        self.assertEqual(extract_text(self.node, "+@css:ul li:eq(1)@text"), "two")
        self.assertEqual(extract_text(self.node, "+div.box>dl@dd@text"), "DD")

    def test_default_index_before_descendant_and_child_combinators(self) -> None:
        self.assertEqual(extract_text(self.node, "div.box.0>dl@text"), "DD")
        self.assertEqual(extract_text(self.node, "div.box.0 dl@dd@text"), "DD")
        self.assertEqual(extract_text(self.node, ".book.1@text"), "two")

    def test_legacy_exclusion_suffix_and_bracket_indexes(self) -> None:
        self.assertEqual(extract_texts(self.node, "tag.li.!0@text"), ["two", "three"])
        self.assertEqual(extract_texts(self.node, "tag.li[0,2]@text"), ["one", "three"])
        self.assertEqual(extract_text(self.node, "tag.li.!0:1@text"), "three")
        core, exclusions, _index, _filters = _split_suffix("tag.li.!0:1:2")
        self.assertEqual(core, "tag.li")
        self.assertEqual(exclusions, ["0:1:2"])

    def test_eq_pseudo_filter_and_unquoted_attribute_values(self) -> None:
        self.assertEqual(extract_text(self.node, "ul li:eq(1)@text"), "two")
        self.assertEqual(len(extract_elements(self.node, "li:eq(2)")), 1)
        self.assertEqual(
            extract_text(self.node, "[class=book odd]@text"), "one"
        )

    def test_contains_and_regex_selector_filters(self) -> None:
        self.assertEqual(
            extract_text(self.node, "td.info_text:contains(作者)@text"),
            "作者：张三",
        )
        self.assertEqual(
            extract_text(self.node, 'td.info_text:regex("作者：(.*?)")@text'),
            "作者：张三",
        )
        self.assertEqual(
            extract_text(self.node, "td.info_text:matches('张.')@text"),
            "作者：张三",
        )
        self.assertEqual(
            extract_text(self.node, 'td.info_text:regex("不存在")@text'), ""
        )


@unittest.skipUnless(js_engine_available(), "py_mini_racer is not installed")
class JSCompatibilityBridgeTests(unittest.TestCase):
    def test_jsoup_parse_select_text_attr_and_collections(self) -> None:
        html = (
            '<html><body><form action="/search">'
            '<input name="q" value="x"></form>'
            '<p class="a b">Hello <b>world</b></p>'
            "</body></html>"
        )
        script = """
            var d = org.jsoup.Jsoup.parse(result);
            var forms = d.select('form');
            var ps = d.select('p.a');
            [
                forms.attr('action'),
                ps.text(),
                d.select('p b').outerHtml(),
                forms.size(),
                forms.first().hasAttr('action'),
                ps.hasClass('b'),
                org.jsoup.Jsoup.parse('<i>a</i><i>b</i>').select('i').eq(1).text(),
                Packages.org.jsoup.Jsoup.parse('<em>pkg</em>').select('em').val()
            ].join('|')
        """
        out = eval_js(script, result=html, state=build_js_state())
        self.assertEqual(out, "/search|Hello world|<b>world</b>|1|true|true|b|")

    def test_rule_result_is_jsoup_when_script_uses_dom_methods(self) -> None:
        html = "<div><i class='vip'>v</i><p>你好</p></div>"
        self.assertEqual(
            eval_js("result.select('i').hasClass('vip') + '|' + result.select('p').text()", result=html),
            "true|你好",
        )
        # Scripts that treat the result as text keep native String behaviour.
        self.assertEqual(eval_js("result.replace(/<[^>]+>/g, '')", result=html), "v你好")

    def test_jsoup_element_data_remove_array_and_identity(self) -> None:
        html = (
            "<html><body><style>.x{color:red}</style><ol><li><a href='u'>1</a></li></ol>"
            "<p data-role='intro'>a</p><p>b</p></body></html>"
        )
        script = """
            var doc = org.jsoup.Jsoup.parse(result);
            var style = doc.select('style').first();
            var css = String(style.data());
            style.remove();
            var links = doc.select('a').toArray();
            var all = doc.getAllElements();
            var ol = doc.select('ol').first();
            var ps = doc.select('p');
            [
                css, doc.select('style').size(), links.length, links[0].text(),
                all.indexOf(ol) >= 0, all.indexOf(ps.get(0)) > all.indexOf(ol),
                all.indexOf(ps.first()) === all.indexOf(ps.get(0)),
                ps.get(0).data('role'), ps.get(0).data('missing')
            ].join('|')
        """
        self.assertEqual(
            eval_js(script, result=html),
            ".x{color:red}|0|1|1|true|true|true|intro|",
        )

    def test_source_login_header_and_info_can_be_updated_by_scripts(self) -> None:
        state = build_js_state({"bookSourceUrl": "https://example.test", "header": '{"A":"1"}'})
        out = eval_js(
            "source.putLoginHeader('{\"B\":\"2\"}'); source.putLoginInfo({token:'t'});"
            "source.getLoginHeader() + '|' + source.getLoginInfoMap().get('token')",
            state=state,
        )
        self.assertEqual(out, '{"B":"2"}|t')
        self.assertEqual(state.source_info["loginHeader"], '{"B":"2"}')
        self.assertEqual(state.source_info["loginInfo"], {"token": "t"})

    def test_html_list_rule_result_exposes_jsoup_collection_methods(self) -> None:
        items = ['<li data-n="2">B</li>', '<li data-n="1">A</li>']
        script = (
            "list = result.toArray();"
            "list.sort((a, b) => a.attr('data-n') - b.attr('data-n'));"
            "list.map(x => x.text()).join(',') + '|' + result.length + '|' + result[1].text()"
        )
        self.assertEqual(eval_js(script, result=items), "A,B|2|A")
        # Plain JSON-style lists keep native Array methods.
        self.assertEqual(eval_js("result.map(x => x + 1).join(',')", result=[1, 2]), "2,3")

    def test_java_string_list_and_elements_expose_java_collection_api(self) -> None:
        html = '<p class="authors"><a>甲</a><a>乙</a></p>'
        self.assertEqual(
            eval_js(
                "var l = java.getStringList('p.authors a@text');"
                "var out = [];"
                "for (var i = 0; i < l.size(); i++) { out.push(l.get(i)); }"
                "out.join('、') + '|' + l.isEmpty() + '|' + Array.isArray(l)",
                result=html,
            ),
            "甲、乙|false|true",
        )
        self.assertEqual(
            eval_js(
                "var els = java.getElements('p.authors a');"
                "[els.size(), els.get(1).text(), els.isEmpty(), Array.isArray(els),"
                " JSON.stringify(els)].join('|')",
                result=html,
            ),
            '2|乙|false|true|["<a>甲</a>","<a>乙</a>"]',
        )

    def test_packages_java_parser_base64_digest_cipher_and_importer(self) -> None:
        try:
            from Crypto.Cipher import AES
            from Crypto.Util.Padding import pad
        except Exception:  # noqa: BLE001
            self.skipTest("pycryptodome is not installed")
        self.assertEqual(
            eval_js(
                "Packages.org.jsoup.parser.Parser.unescapeEntities("
                "'a&amp;b&#x4e2d;', true)"
            ),
            "a&b中",
        )
        self.assertEqual(
            eval_js(
                "var encoder = Packages.java.util.Base64.getEncoder();"
                "var encoded = encoder.encodeToString("
                "new Packages.java.lang.String('hello').getBytes('UTF-8'));"
                "var decoded = Packages.java.util.Base64.getDecoder().decode(encoded);"
                "encoded + '|' + new Packages.java.lang.String(decoded, 'UTF-8').toString()"
            ),
            "aGVsbG8=|hello",
        )
        self.assertEqual(
            eval_js(
                "var md = Packages.java.security.MessageDigest.getInstance('MD5');"
                "Packages.java.util.Arrays.toString(md.digest("
                "new Packages.java.lang.String('abc').getBytes('UTF-8')))"
            ),
            "[-112, 1, 80, -104, 60, -46, 79, -80, -42, -106, 63, 125, 40, -31, 127, 114]",
        )
        key = b"0123456789abcdef"
        iv = b"abcdef0123456789"
        encrypted = AES.new(key, AES.MODE_CBC, iv).encrypt(pad("你好Legado".encode("utf-8"), 16))
        raw_b64 = base64.b64encode(iv + encrypted).decode("ascii")
        result = eval_js(
            "var raw = Packages.java.util.Base64.getDecoder().decode('" + raw_b64 + "');"
            "var iv = Packages.java.util.Arrays.copyOfRange(raw, 0, 16);"
            "var ct = Packages.java.util.Arrays.copyOfRange(raw, 16, raw.length);"
            "var key = new Packages.java.lang.String('0123456789abcdef').getBytes('UTF-8');"
            "var cipher = Packages.javax.crypto.Cipher.getInstance('AES/CBC/PKCS5Padding');"
            "cipher.init(Packages.javax.crypto.Cipher.DECRYPT_MODE,"
            "new Packages.javax.crypto.spec.SecretKeySpec(key, 'AES'),"
            "new Packages.javax.crypto.spec.IvParameterSpec(iv));"
            "new Packages.java.lang.String(cipher.doFinal(ct), 'UTF-8').toString()"
        )
        self.assertEqual(result, "你好Legado")
        self.assertEqual(
            eval_js(
                "var ji = new JavaImporter(Packages.java.util);"
                "with (ji) { Base64.getEncoder().encodeToString(" 
                "new Packages.java.lang.String('ok').getBytes('UTF-8')) }"
            ),
            "b2s=",
        )

    def test_source_variable_object_still_coerces_to_json_string(self) -> None:
        state = build_js_state(
            {"bookSourceUrl": "https://example.test", "variable": '{"s":"abc","n":2}'}
        )
        state.book_variables["s"] = "abc"
        self.assertEqual(eval_js("JSON.parse(source.getVariable()).s", state=state), "abc")
        self.assertEqual(eval_js("JSON.parse(book.getVariable()).s", state=state), "abc")

    def test_symmetric_crypto_byte_helpers_and_padding(self) -> None:
        try:
            import Crypto  # noqa: F401
        except ImportError:
            self.skipTest("pycryptodome is not installed")
        script = """
            var key = java.strToBytes('0123456789abcdef', 'US-ASCII');
            var iv = java.base64DecodeToByteArray('ZmVkY2JhOTg3NjU0MzIxMA==');
            var aes = java.createSymmetricCrypto('AES/CBC/PKCS5Padding', key, iv);
            var b64 = aes.encryptBase64('你好世界');
            var encrypted = aes.encrypt('第二轮');
            var des = java.createSymmetricCrypto('DES/CBC/PKCS5Padding', '12345678', '87654321');
            var hex = des.encryptHex('legacy');
            var zero = java.createSymmetricCrypto(
                'AES/CBC/ZeroPadding', '0123456789abcdef', 'abcdef0123456789'
            );
            [
                b64,
                aes.decryptStr(b64),
                java.bytesToStr(aes.decrypt(encrypted)),
                java.bytesToStr(des.decrypt(java.hexDecodeToByteArray(hex))),
                zero.decryptStr(zero.encryptBase64('abc')),
                java.bytesToStr(java.base64DecodeToByteArray('5L2g5aW9')),
                java.base64Encode(java.strToBytes('中文', 'UTF-8'))
            ].join('|')
        """
        out = eval_js(script)
        self.assertEqual(
            out,
            "6eAe+yy1LL9zoYTTyCiOhw==|你好世界|第二轮|legacy|abc|你好|5Lit5paH",
        )

    def test_rsa_public_encrypt_and_private_decrypt(self) -> None:
        try:
            from Crypto.PublicKey import RSA
        except ImportError:
            self.skipTest("pycryptodome is not installed")
        import base64

        key = RSA.generate(1024)
        public = base64.b64encode(key.public_key().export_key("DER")).decode("ascii")
        private = base64.b64encode(key.export_key("DER")).decode("ascii")
        script = f"""
            var pub = java.createAsymmetricCrypto('RSA/ECB/PKCS1Padding')
                .setPublicKey(java.base64DecodeToByteArray('{public}'));
            var priv = java.createAsymmetricCrypto('RSA/ECB/PKCS1Padding')
                .setPrivateKey(java.base64DecodeToByteArray('{private}'));
            var encrypted = pub.encryptBase64('{"机密" * 3}');
            encrypted + '|' + priv.decryptStr(encrypted);
        """
        encrypted, decrypted = eval_js(script).split("|", 1)
        self.assertEqual(decrypted, "机密" * 3)
        self.assertGreater(len(encrypted), 100)

    def test_java_helpers_and_source_bindings(self) -> None:
        source = {
            "bookSourceUrl": "https://s.test",
            "bookSourceName": "测试源",
            "header": '{"X-A":"1"}',
            "loginHeader": '{"Authorization":"Bearer t"}',
            "loginInfo": '{"account":"user"}',
            "variable": '{"v":2}',
        }
        state = build_js_state(source)
        script = """
            var out = [];
            out.push(java.md5Encode('a'));
            out.push(java.digestHex('abc', 'SHA-1'));
            out.push(java.base64Decode('5Lit5paH'));
            out.push(java.t2s('小说'));
            out.push(java.getWebViewUA().indexOf('Chrome/') > 0);
            out.push(java.randomUUID());
            out.push(source.bookSourceName);
            out.push(source.getVariable('v'));
            out.push(source.getLoginInfoMap().get('account'));
            out.push(source.getHeader());
            source.putVariable('token', 'abc');
            out.push(source.getVariable('token'));
            book.putVariable('z', '9');
            out.push(book.getVariable('z'));
            out.join('|');
        """
        out = eval_js(script, state=state)
        parts = out.split("|")
        self.assertEqual(parts[0], "0cc175b9c0f1b6a831c399e269772661")
        self.assertEqual(parts[1], "a9993e364706816aba3e25717850c26c9cd0d89d")
        self.assertEqual(parts[2], "中文")
        self.assertEqual(parts[3], "小说")
        self.assertEqual(parts[4], "true")
        self.assertRegex(parts[5], r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        self.assertEqual(
            parts[6:],
            ["测试源", "2", "user", '{"Authorization":"Bearer t"}', "abc", "9"],
        )
        self.assertEqual(state.source_variables.get("token"), "abc")
        self.assertEqual(state.book_variables.get("z"), "9")

    def test_replay_seed_makes_time_and_random_deterministic(self) -> None:
        def evaluate() -> str:
            with mock.patch.object(legado_js.time, "time", return_value=1700000000.25), \
                    mock.patch.object(legado_js.time, "time_ns", return_value=987654321):
                return eval_js(
                    "Date.now() + '|' + new Date().getTime() + '|' + Math.random() + '|' +"
                    " java.randomString(8) + '|' + (new Date() instanceof Date) + '|' +"
                    " new Date(0).toISOString()",
                    state=build_js_state(),
                )

        first, second = evaluate(), evaluate()
        self.assertEqual(first, second)
        now, constructed_now, random_value, random_text, is_date, epoch = first.split("|")
        self.assertEqual(now, "1700000000250")
        self.assertEqual(constructed_now, "1700000000250")
        self.assertRegex(random_value, r"^0\.\d+$")
        self.assertEqual(len(random_text), 8)
        self.assertEqual(is_date, "true")
        self.assertEqual(epoch, "1970-01-01T00:00:00.000Z")

    def test_java_get_and_post_expose_legado_response_methods(self) -> None:
        class ResponseClient:
            def __init__(self) -> None:
                self.calls = []

            def request_response(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return {
                    "body": "response-body",
                    "url": "https://legado.test/final",
                    "status": 302,
                    "headers": {"Location": "/next", "X-Multi": ["a", "b"]},
                }

        client = ResponseClient()
        script = """
            var r = java.post('https://legado.test/start', 'a=1', {'X-Test': '1'});
            [
                r.header('location'),
                r.headers('LOCATION')[0],
                r.body(),
                r.url(),
                String(r),
                r.statusCode(),
                r.headers('x-multi').join('+'),
                r.header('missing') === null,
                r.headers('missing').length,
                java.get('https://legado.test/other').toString()
            ].join('|');
        """
        self.assertEqual(
            eval_js(script, http_client=client),
            "/next|/next|response-body|https://legado.test/final|response-body|302|a+b|true|0|response-body",
        )
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(client.calls[0][1]["method"], "POST")
        self.assertEqual(client.calls[0][1]["body"], "a=1")
        self.assertFalse(client.calls[0][1]["follow_redirects"])


class DomCollectionAndCleanupRegressionTests(unittest.TestCase):
    def test_js_dom_collection_for_each_and_for_in_index(self) -> None:
        if not js_engine_available():
            self.skipTest("py_mini_racer is not installed")
        node = _parse_root(
            '<div class="box"><p class="s1">'
            '<a href="/c/1">One</a><a href="/c/2">Two</a>'
            "</p></div>"
        )
        rule_for_each = (
            'p.s1@tag.a@js:var out=[];'
            'result.forEach(function(e){out.push(e.attr("href"))});out'
        )
        rule_for_in = (
            "p.s1@tag.a@js:var $=result;var out=[];"
            "for(var i in $){out.push($[i].attr('href'))}out"
        )
        self.assertEqual(extract_elements(node, rule_for_each), ["/c/1", "/c/2"])
        self.assertEqual(extract_list(node, rule_for_in), ["/c/1", "/c/2"])

    def test_legacy_hash_regex_on_js_result(self) -> None:
        if not js_engine_available():
            self.skipTest("py_mini_racer is not installed")
        node = _parse_root(
            '<p class="s1"><a href="https://www.haitangshuwu.vip/book/123456/">书</a></p>'
        )
        rule = (
            r"p.s1@tag.a@href#https://www\.haitangshuwu\.vip/book/(\d+)(\d{3})/#"
            r"/image/$1/$1$2/$1$2s.jpg#@js:\"http://img.haitangshuwu.vip\"+result"
        )
        self.assertEqual(
            extract_text(node, rule),
            "/image/123/123456/123456s.jpg",
        )

    def test_bare_number_rule_and_css_id_prefix_survive_cleanup_split(self) -> None:
        self.assertEqual(extract_text(_parse_root("<p>x</p>"), "0"), "0")
        node = _parse_root('<div id="main"><div id="alistbox"><p>正文</p></div></div>')
        self.assertEqual(extract_text(node, "#main #alistbox p@text"), "正文")

    def test_xpath_trailing_legado_value_modifier_and_cleanup(self) -> None:
        node = _parse_root("<h3>简介</h3><div><pre>内容……多余</pre></div>")
        rule = "//h3[contains(text(),'简介')]/following-sibling::div[1]/pre@text##……"
        self.assertEqual(extract_texts(node, rule), ["内容多余"])
        self.assertEqual(extract_text(node, rule), "内容多余")

    def test_jsoup_result_supports_string_methods_alongside_selection(self) -> None:
        if not js_engine_available():
            self.skipTest("py_mini_racer is not installed")
        html = '<div id="x"><style>.a{display:none}</style><p>正文</p></div>'
        script = (
            "var a=org.jsoup.Jsoup.parse(result);"
            'a.includes("正文") + "|" + a.select("p").first().text() + "|" + '
            'a.select("style").first().data()'
        )
        self.assertEqual(eval_js(script, result=html), "true|正文|.a{display:none}")


if __name__ == "__main__":
    unittest.main()
