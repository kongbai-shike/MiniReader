# -*- coding: utf-8 -*-
"""Tests for Task 12: Legado explore discovery & manual login / Cookie sync."""

from __future__ import annotations

import ast
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from minireader.plugins.builtin.online_books.channels.http_client import HttpClient
from minireader.plugins.builtin.online_books.channels.legado import LegadoChannelAdapter
from minireader.plugins.builtin.online_books.legado_js import js_engine_available
from minireader.plugins.builtin.online_books.legado_rules import (
    legado_explore,
    parse_explore_categories,
    parse_login_ui,
)
from minireader.plugins.builtin.online_books.legado_sessions import (
    SESSION_FILENAME,
    LegadoSessionStore,
    strip_secrets,
)
from minireader.plugins.builtin.online_books.legado_store import LegadoSourceStore
from minireader.qt import QApplication, QLineEdit, Qt

ROOT = Path(__file__).resolve().parents[1]
_app = QApplication.instance() or QApplication([])


def _wait_until(predicate, timeout: float = 4.0) -> bool:
    """Pump Qt events until a worker result is delivered to the dialog."""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _app.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


class _FakeHttpClient:
    """In-memory HttpClient double with real per-host cookie storage."""

    def __init__(self, responses: dict[str, str]) -> None:
        self.responses = dict(responses)
        self.requests: list[str] = []
        self._base = HttpClient()

    def request_text_with_url(self, url: str, **_kwargs):
        self.requests.append(url)
        if url not in self.responses:
            raise AssertionError(f"Unexpected URL requested: {url}")
        return self.responses[url], url

    def get_text(self, url: str, **_kwargs) -> str:
        return self.request_text_with_url(url)[0]

    def get_cookies_for_url(self, url: str) -> str:
        return self._base.get_cookies_for_url(url)

    def set_cookie(self, url: str, raw: str) -> None:
        self._base.set_cookie(url, raw)

    def remove_cookies(self, url: str) -> None:
        self._base.remove_cookies(url)


def _explore_source(*, include_rule_explore: bool = True) -> dict:
    src: dict = {
        "bookSourceUrl": "https://explore.test",
        "bookSourceName": "发现测试源",
        "bookSourceGroup": "测试",
        "enabledCookieJar": True,
        "exploreUrl": "===分类===::\n玄幻::/cat/xuanhuan/{{page}}&&都市::/cat/dushi/{{page}}",
        "ruleSearch": {
            "bookList": "div.book",
            "name": "a.title@text",
            "bookUrl": "a.title@href",
            "author": "span.author@text",
        },
        "ruleBookInfo": {
            "name": "h1@text",
            "author": ".author@text",
            "tocUrl": "a.toc@href",
        },
        "ruleToc": {
            "chapterList": "ul.toc li a",
            "chapterName": "text",
            "chapterUrl": "href",
        },
        "ruleContent": {
            "content": "div.content@text",
        },
        "loginUrl": (
            "function login() {"
            "  var info = source.getLoginInfoMap();"
            "  var user = info && info.get ? info.get('username') : '';"
            "  cookie.setCookie('https://explore.test/', 'sid=ok_' + user + '; Path=/');"
            "  source.putLoginHeader('{\"X-User\":\"' + user + '\"}');"
            "  java.toast('登录成功：' + user);"
            "  return 'ok';"
            "}"
        ),
        "loginUi": json.dumps(
            [
                {"name": "账号", "type": "title"},
                {"name": "username", "type": "text"},
                {"name": "密码", "type": "title"},
                {"name": "password", "type": "password"},
                {"name": "登录", "type": "button", "action": "login()"},
            ],
            ensure_ascii=False,
        ),
    }
    if include_rule_explore:
        src["ruleExplore"] = {
            "bookList": "div.explore-item",
            "name": "a.name@text",
            "bookUrl": "a.name@href",
            "author": "span.writer@text",
        }
    return src


class LegadoExploreAndSessionTests(unittest.TestCase):
    def test_parse_explore_categories_line_json_and_js(self) -> None:
        line_src = {
            "bookSourceUrl": "https://explore.test",
            "exploreUrl": "===男生===::\n玄幻::/cat/1/{{page}}&&都市::/cat/2/{{page}}",
        }
        cats = parse_explore_categories(line_src)
        self.assertEqual([c["title"] for c in cats], ["===男生===", "玄幻", "都市"])
        self.assertTrue(cats[0]["is_header"])
        self.assertEqual(cats[0]["url"], "")
        self.assertFalse(cats[1]["is_header"])
        self.assertIn("/cat/1/{{page}}", cats[1]["url"])

        json_src = {
            "bookSourceUrl": "https://explore.test",
            "exploreUrl": json.dumps(
                [
                    {"title": "榜单", "url": ""},
                    {"title": "全本", "url": "/all/{{page}}", "style": {"layout_flexGrow": 1}},
                ],
                ensure_ascii=False,
            ),
        }
        cats2 = parse_explore_categories(json_src)
        self.assertEqual(len(cats2), 2)
        self.assertTrue(cats2[0]["is_header"])
        self.assertEqual(cats2[1]["title"], "全本")
        self.assertEqual(cats2[1]["style"], {"layout_flexGrow": 1})

        if js_engine_available():
            js_src = {
                "bookSourceUrl": "https://explore.test",
                "exploreUrl": "@js: JSON.stringify([{title:'脚本分类', url:'/js/{{page}}'}])",
            }
            cats3 = parse_explore_categories(js_src)
            self.assertEqual(len(cats3), 1)
            self.assertEqual(cats3[0]["title"], "脚本分类")
            self.assertIn("/js/{{page}}", cats3[0]["url"])

    def test_legado_explore_prefers_rule_explore_and_falls_back_to_search(self) -> None:
        explore_html = """
        <div class="explore-item"><a class="name" href="/b/1">发现书一</a><span class="writer">作者甲</span></div>
        <div class="book"><a class="title" href="/b/9">搜索书九</a><span class="author">作者乙</span></div>
        """
        http = _FakeHttpClient(
            {
                "https://explore.test/cat/xuanhuan/1": explore_html,
                "https://explore.test/cat/xuanhuan/2": explore_html.replace("发现书一", "第二页书"),
            }
        )
        src = _explore_source(include_rule_explore=True)
        page1 = legado_explore(src, "https://explore.test/cat/xuanhuan/{{page}}", http, page=1)
        self.assertEqual(page1[0][0].title, "发现书一")
        self.assertEqual(page1[0][0].author, "作者甲")

        page2 = legado_explore(src, "https://explore.test/cat/xuanhuan/{{page}}", http, page=2)
        self.assertEqual(page2[0][0].title, "第二页书")

        fallback_src = _explore_source(include_rule_explore=False)
        fallback = legado_explore(fallback_src, "https://explore.test/cat/xuanhuan/{{page}}", http, page=1)
        self.assertEqual(fallback[0][0].title, "搜索书九")

    def test_legado_explore_present_rule_never_falls_back_when_no_hits(self) -> None:
        """A real ruleExplore with zero matches must not bleed into ruleSearch."""
        category = "https://explore.test/cat/xuanhuan/{{page}}"
        search_shaped = (
            '<div class="book"><a class="title" href="/b/7">只供搜索规则的书</a>'
            '<span class="author">作者</span></div>'
        )
        explore_shaped = (
            '<div class="explore-item"><a class="name" href="/b/1">发现书</a>'
            '<span class="writer">作者</span></div>'
        )
        http = _FakeHttpClient(
            {
                "https://explore.test/cat/xuanhuan/1": explore_shaped,
                "https://explore.test/cat/xuanhuan/2": search_shaped,
                "https://explore.test/cat/xuanhuan/3": search_shaped,
            }
        )
        src = _explore_source(include_rule_explore=True)
        self.assertEqual(legado_explore(src, category, http, page=1)[0][0].title, "发现书")

        # The category page is non-empty and matches ruleSearch, yet the
        # configured ruleExplore found nothing: that is a legitimate empty page.
        empty_page = legado_explore(src, category, http, page=2)
        self.assertEqual(empty_page, [])
        self.assertEqual(http.requests[-1], "https://explore.test/cat/xuanhuan/2")

        # A genuinely absent/blank ruleExplore is the only fallback case.
        blank_rule = _explore_source(include_rule_explore=True)
        blank_rule["ruleExplore"] = {}
        fallback = legado_explore(blank_rule, category, http, page=3)
        self.assertEqual(fallback[0][0].title, "只供搜索规则的书")

    def test_session_store_strips_passwords_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LegadoSessionStore(tmp)
            store.update(
                "lg_demo",
                cookies={"https://explore.test/": "sid=tok123"},
                login_header='{"X-Token":"abc"}',
                login_info={
                    "username": "alice",
                    "password": "super-secret-password",
                    "nested": {"user_password": "secret2", "keep": "yes"},
                },
            )
            disk_path = Path(tmp) / SESSION_FILENAME
            self.assertTrue(disk_path.is_file())
            raw_text = disk_path.read_text(encoding="utf-8")
            self.assertNotIn("super-secret-password", raw_text)
            self.assertNotIn("secret2", raw_text)
            self.assertIn("tok123", raw_text)

            reloaded = LegadoSessionStore(tmp)
            session = reloaded.get("lg_demo")
            self.assertIsNotNone(session)
            self.assertEqual(session.cookies["https://explore.test/"], "sid=tok123")
            self.assertEqual(session.login_info["username"], "alice")
            self.assertEqual(session.login_info["nested"]["keep"], "yes")
            self.assertNotIn("password", session.login_info)

            self.assertEqual(
                strip_secrets({"passwd": "x", "pwd": "y", "ok": 1}), {"ok": 1}
            )
            reloaded.clear("lg_demo")
            self.assertIsNone(reloaded.get("lg_demo"))

    def test_adapter_explore_cookie_sync_and_login_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            src_store = LegadoSourceStore(data_dir)
            src_store.import_from_text(json.dumps([_explore_source()], ensure_ascii=False))
            rec = src_store.query_sources()[0]
            src_store.set_enabled(rec.source_id, True)

            http = _FakeHttpClient(
                {
                    "https://explore.test/cat/xuanhuan/1": (
                        '<div class="explore-item"><a class="name" href="/b/1">发现书</a>'
                        '<span class="writer">作者</span></div>'
                    )
                }
            )
            adapter = LegadoChannelAdapter(http_client=http, store=src_store, data_dir=data_dir)
            try:
                sources = adapter.list_explore_sources()
                self.assertEqual([s.source_id for s in sources], [rec.source_id])
                cats = adapter.list_explore_categories(rec.source_id)
                self.assertEqual(cats[1]["title"], "玄幻")
                books = adapter.explore_source(rec.source_id, cats[1]["url"], page=1)
                self.assertEqual(len(books), 1)
                self.assertEqual(books[0].title, "发现书")
                self.assertEqual(books[0].channel_id, "legado")

                # Cookie sync round-trip
                adapter.set_source_cookies(rec.source_id, "https://explore.test/", "sid=manual999; Path=/")
                self.assertIn("sid=manual999", adapter.get_source_cookies(rec.source_id, "https://explore.test/"))
                self.assertIn("sid=manual999", http.get_cookies_for_url("https://explore.test/"))

                # loginUi parsing
                ui_fields = adapter.get_source_login_ui(rec.source_id)
                self.assertTrue(any(f.get("type") == "password" for f in ui_fields))
                self.assertTrue(any(f.get("type") == "button" for f in ui_fields))

                if js_engine_available():
                    res = adapter.run_source_login_action(
                        rec.source_id,
                        "login()",
                        {"username": "alice", "password": "do-not-leak-password"},
                    )
                    self.assertTrue(res["ok"], res)
                    self.assertNotIn("do-not-leak-password", json.dumps(res, ensure_ascii=False))
                    self.assertIn("sid=ok_alice", adapter.get_source_cookies(rec.source_id, "https://explore.test/"))
                    disk_text = (data_dir / SESSION_FILENAME).read_text(encoding="utf-8")
                    self.assertNotIn("do-not-leak-password", disk_text)

                adapter.clear_source_session(rec.source_id)
                self.assertEqual(adapter.get_source_cookies(rec.source_id, "https://explore.test/"), "")
            finally:
                adapter.close()

    def test_adapter_session_restart_persistence_and_per_source_isolation(self) -> None:
        """Cookies survive a fresh adapter but clearing one source spares the rest."""
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            first = _explore_source()
            second = _explore_source()
            second["bookSourceUrl"] = "https://explore.test/alt"
            second["bookSourceName"] = "隔离测试源"
            src_store = LegadoSourceStore(data_dir)
            src_store.import_from_text(json.dumps([first, second], ensure_ascii=False))
            records = {rec.name: rec for rec in src_store.query_sources()}
            self.assertEqual(set(records), {"发现测试源", "隔离测试源"})
            first_id = records["发现测试源"].source_id
            second_id = records["隔离测试源"].source_id
            self.assertNotEqual(first_id, second_id)
            for rec in records.values():
                src_store.set_enabled(rec.source_id, True)

            adapter = LegadoChannelAdapter(
                http_client=HttpClient(timeout=2.0, retries=0),
                store=src_store,
                data_dir=data_dir,
            )
            try:
                adapter.set_source_cookies(first_id, "https://explore.test/", "sid=one; uid=1")
                adapter.set_source_cookies(second_id, "https://explore.test/", "sid=two; uid=2")
                self.assertIn("sid=one", adapter.get_source_cookies(first_id, "https://explore.test/"))
                self.assertIn("sid=two", adapter.get_source_cookies(second_id, "https://explore.test/"))

                adapter.clear_source_session(first_id)
                self.assertEqual(adapter.get_source_cookies(first_id, "https://explore.test/"), "")
                self.assertIn(
                    "sid=two",
                    adapter.get_source_cookies(second_id, "https://explore.test/"),
                )
            finally:
                adapter.close()

            # A new adapter must restore only the still-active source session.
            restarted = LegadoChannelAdapter(
                http_client=HttpClient(timeout=2.0, retries=0),
                store=LegadoSourceStore(data_dir),
                data_dir=data_dir,
            )
            try:
                self.assertEqual(restarted.get_source_cookies(first_id, "https://explore.test/"), "")
                self.assertIn(
                    "sid=two",
                    restarted.get_source_cookies(second_id, "https://explore.test/"),
                )
                self.assertEqual((data_dir / SESSION_FILENAME).exists(), True)
            finally:
                restarted.close()

    def test_adapter_redacts_nonstandard_password_field_and_derived_values(self) -> None:
        """Password fields with custom names must not leak via messages, headers or disk."""
        secret = "vault-code-9472-never-log"
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            src = _explore_source()
            src["bookSourceUrl"] = "https://vault.test"
            src["loginUi"] = json.dumps(
                [
                    {"name": "账号", "type": "title"},
                    {"name": "account", "type": "text"},
                    {"name": "卡密", "type": "title"},
                    {"name": "vaultCode", "type": "password"},
                    {"name": "登录", "type": "button", "action": "login()"},
                ],
                ensure_ascii=False,
            )
            src["loginUrl"] = (
                "function login() {"
                "  var code = source.getLoginInfoMap().get('vaultCode');"
                "  java.toast('登录凭据：' + code);"
                "  source.putLoginHeader('{\"X-Vault\":\"' + code + '\"}');"
                "  return '登录失败 debug=' + code;"
                "}"
                "function fail() {"
                "  var c = source.getLoginInfoMap().get('vaultCode');"
                "  java.toast('失败凭据：' + c);"
                "  throw new Error('登录异常 debug=' + c);"
                "}"
            )
            store = LegadoSourceStore(data_dir)
            store.import_from_text(json.dumps([src], ensure_ascii=False))
            rec = store.query_sources()[0]
            store.set_enabled(rec.source_id, True)
            adapter = LegadoChannelAdapter(
                http_client=_FakeHttpClient({}), store=store, data_dir=data_dir
            )
            try:
                if not js_engine_available():
                    self.skipTest("JS engine unavailable")
                fields = adapter.get_source_login_ui(rec.source_id)
                self.assertTrue(
                    any(f.get("name") == "vaultCode" and f.get("type") == "password" for f in fields)
                )
                result = adapter.run_source_login_action(
                    rec.source_id,
                    "login()",
                    {"account": "alice", "vaultCode": secret},
                )
                self.assertTrue(result.get("ok") or "message" in result, result)
                serialized = json.dumps(result, ensure_ascii=False)
                self.assertNotIn(secret, serialized)
                disk_text = (data_dir / SESSION_FILENAME).read_text(encoding="utf-8")
                self.assertNotIn(secret, disk_text)
                session = LegadoSessionStore(data_dir).get(rec.source_id)
                self.assertIsNotNone(session)
                self.assertNotIn("vaultCode", session.login_info)
                self.assertEqual(session.login_info.get("account"), "alice")
                self.assertNotIn(secret, session.login_header)

                # A thrown login action must be reported without its secret and
                # must not poison a later retry of the same source session.
                failed = adapter.run_source_login_action(
                    rec.source_id,
                    "fail()",
                    {"account": "alice", "vaultCode": secret},
                )
                self.assertFalse(failed.get("ok"), failed)
                self.assertIn("登录异常", str(failed.get("message") or ""))
                failed_text = json.dumps(failed, ensure_ascii=False)
                self.assertNotIn(secret, failed_text)
                self.assertNotIn(secret, (data_dir / SESSION_FILENAME).read_text(encoding="utf-8"))

                retried = adapter.run_source_login_action(
                    rec.source_id,
                    "login()",
                    {"account": "alice", "vaultCode": secret},
                )
                self.assertTrue(retried.get("ok"), retried)
                self.assertNotIn(secret, json.dumps(retried, ensure_ascii=False))
            finally:
                adapter.close()

    def test_parse_login_ui_json_and_js(self) -> None:
        fields = parse_login_ui(_explore_source())
        self.assertGreaterEqual(len(fields), 4)
        self.assertTrue(any(f.get("type") == "password" for f in fields))
        if js_engine_available():
            src = {
                "bookSourceUrl": "https://explore.test",
                "loginUi": '@js: JSON.stringify([{name:"user",type:"text"},{name:"go",type:"button",action:"login()"}])',
            }
            js_fields = parse_login_ui(src)
            self.assertEqual([f["type"] for f in js_fields], ["text", "button"])


class LegadoTask12UITests(unittest.TestCase):
    def test_static_boundaries_and_spec(self) -> None:
        sessions_src = (
            ROOT / "minireader" / "plugins" / "builtin" / "online_books" / "legado_sessions.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(sessions_src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], {"PySide6", "PyQt5", "PyQt6"})
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], {"PySide6", "PyQt5", "PyQt6"})

        dialog_src = (
            ROOT
            / "minireader"
            / "plugins"
            / "builtin"
            / "online_books"
            / "ui"
            / "legado_login_dialog.py"
        ).read_text(encoding="utf-8")
        self.assertNotRegex(dialog_src, r"#[0-9a-fA-F]{6}\b")
        spec_src = (ROOT / "MiniReader.spec").read_text(encoding="utf-8")
        self.assertIn("minireader.plugins.builtin.online_books.ui.legado_login_dialog", spec_src)

    def test_login_dialog_fallback_manual_cookie_clear_and_form(self) -> None:
        from minireader.plugins.builtin.online_books.ui.legado_login_dialog import LegadoLoginDialog

        class _FakePlugin:
            def __init__(self, tmp: Path) -> None:
                self.data_dir = tmp
                self.saved_cookies: list[tuple[str, str, str]] = []
                self.cleared: list[str] = []
                self.actions: list[tuple[str, str, dict]] = []

            def get_legado_source(self, sid: str):
                return {"source_id": sid, "name": "登录测试源", "url": "https://explore.test", "raw": _explore_source()}

            def set_legado_source_cookies(self, sid: str, url: str, raw: str) -> None:
                self.saved_cookies.append((sid, url, raw))

            def clear_legado_source_session(self, sid: str) -> None:
                self.cleared.append(sid)

            def get_legado_login_ui(self, sid: str):
                return parse_login_ui(_explore_source())

            def run_legado_login_action(self, sid: str, action: str, values: dict):
                self.actions.append((sid, action, dict(values)))
                return {"ok": True, "message": "登录完成，已忽略密码：" + str(values.get("password", ""))}

        with tempfile.TemporaryDirectory() as tmp:
            plugin = _FakePlugin(Path(tmp))
            with mock.patch("minireader.qt.load_qtwebengine", return_value=(None, None, None)):
                dialog = LegadoLoginDialog(plugin, "lg_login_test")
            try:
                self.assertFalse(dialog.webengine_available)
                self.assertFalse(dialog.webengine_notice_label.isHidden())
                events: list[str] = []
                dialog.sessionChanged.connect(lambda sid: events.append(sid))

                # Invalid multiline cookie rejected
                dialog.cookie_input.setText("badcookie")
                self.assertFalse(dialog.apply_manual_cookie())

                # Valid manual cookie saved without echoing secret
                dialog.cookie_input.setText("sid=secret_cookie_val; uid=7")
                self.assertTrue(dialog.apply_manual_cookie())
                self.assertEqual(plugin.saved_cookies[0][2], "sid=secret_cookie_val; uid=7")
                self.assertNotIn("secret_cookie_val", dialog.status_label.text())
                self.assertEqual(events, ["lg_login_test"])

                # Password field masked and action redacts password
                pwd_edit = dialog.input_values["password"]
                self.assertEqual(pwd_edit.echoMode(), QLineEdit.Password)
                dialog.input_values["username"].setText("bob")
                pwd_edit.setText("mySuperPwd!")
                self.assertTrue(dialog.login_buttons)
                dialog.login_buttons[0].click()
                for _ in range(40):
                    _app.processEvents()
                    if not dialog._login_running:
                        break
                    import time
                    time.sleep(0.02)
                self.assertEqual(len(plugin.actions), 1)
                self.assertNotIn("mySuperPwd!", dialog.status_label.text())

                # Clear session
                self.assertTrue(dialog.clear_session())
                self.assertEqual(plugin.cleared, ["lg_login_test"])
            finally:
                dialog.close()
                _app.processEvents()

    def test_login_dialog_redacts_with_values_submitted_before_form_edit(self) -> None:
        import threading
        import time

        from minireader.plugins.builtin.online_books.ui.legado_login_dialog import LegadoLoginDialog

        started = threading.Event()
        release = threading.Event()

        class _SlowPlugin:
            def __init__(self, tmp: Path) -> None:
                self.data_dir = tmp

            def get_legado_source(self, sid: str):
                return {"source_id": sid, "name": "登录测试源", "url": "https://explore.test", "raw": _explore_source()}

            def get_legado_login_ui(self, sid: str):
                return parse_login_ui(_explore_source())

            def run_legado_login_action(self, sid: str, action: str, values: dict):
                started.set()
                release.wait(timeout=4.0)
                return {"ok": True, "message": "完成：" + str(values.get("password", ""))}

        with tempfile.TemporaryDirectory() as tmp:
            plugin = _SlowPlugin(Path(tmp))
            with mock.patch("minireader.qt.load_qtwebengine", return_value=(None, None, None)):
                dialog = LegadoLoginDialog(plugin, "lg_slow_login")
            try:
                submitted = "firstSecret!9472"
                dialog.input_values["username"].setText("bob")
                dialog.input_values["password"].setText(submitted)
                dialog.login_buttons[0].click()
                self.assertTrue(started.wait(3.0))
                # Edit the form while the submitted action is still in flight.
                dialog.input_values["password"].setText("secondSecret!0000")
                release.set()
                for _ in range(100):
                    _app.processEvents()
                    if not dialog._login_running:
                        break
                    time.sleep(0.02)
                self.assertFalse(dialog._login_running)
                self.assertNotIn(submitted, dialog.status_label.text())
                self.assertIn("***", dialog.status_label.text())
            finally:
                release.set()
                dialog.close()
                _app.processEvents()

    def test_online_books_dialog_explore_tab(self) -> None:
        from minireader.plugins.builtin.online_books.models import OnlineBookMeta
        from minireader.plugins.builtin.online_books.ui.online_books_dialog import OnlineBooksDialog

        class _FakeExplorePlugin:
            def __init__(self) -> None:
                self.channel_manager = None
                self.calls: list[tuple] = []
                self.shelf: list[str] = []
                self.detail_calls: list[tuple[str, str]] = []
                self.prepared: list[tuple[str, dict]] = []
                self.delivered: list[object] = []

            def list_channels(self, include_disabled: bool = True):
                return []

            def list_shelf(self):
                return []

            def list_history(self):
                return []

            def legado_source_groups(self):
                return []

            def legado_stats(self):
                return {"total": 0, "pure": 0, "runnable": 0, "enabled": 0, "js": 0}

            def list_legado_sources(self, **_kwargs):
                return []

            def list_legado_explore_sources(self):
                return [{"source_id": "lg_e1", "name": "发现源A", "url": "https://explore.test"}]

            def get_legado_explore_categories(self, sid: str):
                self.calls.append(("cats", sid))
                return [
                    {"title": "分组标题", "url": "", "is_header": True, "style": {}},
                    {"title": "热门榜单", "url": "https://explore.test/hot/{{page}}", "is_header": False, "style": {}},
                ]

            def explore_legado_source(self, sid: str, url: str, *, page: int = 1):
                self.calls.append(("explore", sid, url, page))
                return [
                    OnlineBookMeta(
                        channel_id="legado",
                        remote_id=f"{sid}|https://explore.test/book/{page}",
                        title=f"发现书第{page}页",
                        author="作者",
                    )
                ]

            def add_to_shelf(self, meta) -> bool:
                self.shelf.append(meta.remote_id)
                return True

            def get_book_detail(self, channel_id: str, remote_id: str):
                self.detail_calls.append((channel_id, remote_id))
                return OnlineBookMeta(
                    channel_id=channel_id,
                    remote_id=remote_id,
                    title="详情：" + remote_id.rsplit("/", 1)[-1],
                    author="作者",
                    intro="这是发现页书籍详情。",
                )

            def prepare_online_book(self, meta, **kwargs):
                self.prepared.append((meta.remote_id, dict(kwargs)))
                return {"prepared": meta.remote_id, "kwargs": dict(kwargs)}

            def deliver_online_book(self, result) -> None:
                self.delivered.append(result)

        plugin = _FakeExplorePlugin()
        dialog = OnlineBooksDialog(plugin)
        try:
            self.assertEqual(dialog.tabs.count(), 6)
            self.assertEqual(dialog.tabs.tabText(5), "发现")
            self.assertEqual(plugin.shelf, [])
            self.assertEqual(plugin.detail_calls, [])
            dialog.tabs.setCurrentIndex(5)
            for _ in range(50):
                _app.processEvents()
                if dialog.explore_category_list.count() >= 2:
                    break
                import time
                time.sleep(0.02)
            self.assertEqual(dialog.explore_category_list.count(), 2)
            header_item = dialog.explore_category_list.item(0)
            self.assertFalse(bool(header_item.flags() & Qt.ItemIsSelectable))
            dialog._on_explore_category_clicked(header_item)
            self.assertIsNone(dialog._explore_active_category)
            self.assertEqual(dialog.explore_results_list.count(), 0)
            # Click non-header category item
            cat_item = dialog.explore_category_list.item(1)
            dialog._on_explore_category_clicked(cat_item)
            for _ in range(50):
                _app.processEvents()
                if dialog.explore_results_list.count() >= 1:
                    break
                import time
                time.sleep(0.02)
            self.assertIn("发现书第1页", dialog.explore_results_list.item(0).text())

            dialog.explore_next_btn.click()
            for _ in range(50):
                _app.processEvents()
                if (
                    dialog.explore_results_list.count() >= 1
                    and "第2页" in dialog.explore_results_list.item(0).text()
                ):
                    break
                import time
                time.sleep(0.02)
            self.assertIn("发现书第2页", dialog.explore_results_list.item(0).text())

            # Actions stay disabled until a real result row is selected.
            dialog.explore_results_list.setCurrentRow(-1)
            self.assertFalse(dialog.explore_detail_btn.isEnabled())
            self.assertFalse(dialog.explore_shelf_btn.isEnabled())
            self.assertFalse(dialog.explore_read_btn.isEnabled())
            self.assertTrue(dialog.explore_prev_btn.isEnabled())
            self.assertTrue(dialog.explore_next_btn.isEnabled())
            dialog.explore_results_list.setCurrentRow(0)
            _app.processEvents()
            self.assertTrue(dialog.explore_detail_btn.isEnabled())
            self.assertTrue(dialog.explore_shelf_btn.isEnabled())
            self.assertTrue(dialog.explore_read_btn.isEnabled())

            # 加入书架 writes through the plugin without leaving explore.
            expected_remote = "lg_e1|https://explore.test/book/2"
            dialog.explore_shelf_btn.click()
            _app.processEvents()
            self.assertEqual(plugin.shelf, [expected_remote])
            self.assertIn("已将", dialog.explore_status_label.text())
            self.assertEqual(dialog.tabs.currentIndex(), 5)

            # 详情 switches to the detail tab and loads metadata asynchronously.
            dialog.explore_detail_btn.click()
            self.assertTrue(
                _wait_until(
                    lambda: dialog._detail_loaded
                    and dialog.detail_title_label.text() == "详情：2"
                )
            )
            self.assertEqual(plugin.detail_calls, [("legado", expected_remote)])
            self.assertIs(dialog.tabs.currentWidget(), dialog.search_page)
            self.assertEqual(dialog.detail_summary.toPlainText(), "这是发现页书籍详情。")

            # 开始阅读 from the explore selection goes through the host deliver path.
            dialog.explore_read_btn.click()
            self.assertTrue(
                _wait_until(lambda: bool(plugin.delivered) and dialog._closed)
            )
            self.assertEqual(plugin.prepared[0][0], expected_remote)
            self.assertEqual(
                plugin.prepared[0][1],
                {"chapter_index": None, "offset": 0, "restore_progress": True},
            )
            self.assertEqual(plugin.delivered[0]["prepared"], expected_remote)
        finally:
            dialog.shutdown()
            dialog.close()
            _app.processEvents()

    def test_online_books_dialog_explore_ignores_stale_async_results(self) -> None:
        from minireader.plugins.builtin.online_books.models import OnlineBookMeta
        from minireader.plugins.builtin.online_books.ui.online_books_dialog import OnlineBooksDialog

        class _FakeExplorePlugin:
            channel_manager = None

            def list_channels(self, include_disabled: bool = True):
                return []

            def list_shelf(self):
                return []

            def list_history(self):
                return []

            def legado_source_groups(self):
                return []

            def legado_stats(self):
                return {"total": 0, "pure": 0, "runnable": 0, "enabled": 0, "js": 0}

            def list_legado_sources(self, **_kwargs):
                return []

            def list_legado_explore_sources(self):
                return []

            def get_legado_explore_categories(self, sid: str):
                return []

            def explore_legado_source(self, sid: str, url: str, *, page: int = 1):
                return []

        plugin = _FakeExplorePlugin()
        dialog = OnlineBooksDialog(plugin)
        queued: list[tuple] = []

        def fake_start(kind, _work, done, failed):
            queued.append((kind, done, failed))

        dialog._start_task = fake_start
        try:
            dialog.tabs.setCurrentIndex(5)
            self.assertEqual([item[0] for item in queued], ["explore_sources"])
            _, source_done, _ = queued.pop()
            source_done([{"source_id": "s1", "name": "源一"}])
            self.assertEqual([item[0] for item in queued], ["explore_categories"])
            _, stale_category_done, _ = queued.pop()

            # Switching away invalidates the old source's pending categories.
            dialog._on_explore_source_changed(-1)
            stale_category_done(
                [{"title": "旧分类", "url": "https://explore.test/old/{{page}}"}]
            )
            self.assertEqual(dialog.explore_category_list.count(), 0)
            self.assertEqual(dialog._explore_categories, [])

            # Two overlapping category requests for the same current source.
            dialog._explore_source_id = "s2"
            dialog._load_explore_categories("s2")
            _, stale_done, _ = queued.pop()
            dialog._load_explore_categories("s2")
            _, current_done, _ = queued.pop()
            stale_done(
                [{"title": "迟到旧分类", "url": "https://explore.test/stale/{{page}}"}]
            )
            self.assertEqual(dialog.explore_category_list.count(), 0)
            current_done(
                [
                    {"title": "分组", "url": "", "is_header": True},
                    {"title": "新分类", "url": "https://explore.test/new/{{page}}"},
                ]
            )
            self.assertEqual(dialog.explore_category_list.count(), 2)
            self.assertEqual(dialog.explore_category_list.item(1).text(), "新分类")

            # Header rows do nothing; a normal row starts a paginated request.
            dialog._on_explore_category_clicked(dialog.explore_category_list.item(0))
            self.assertEqual(queued, [])
            dialog._on_explore_category_clicked(dialog.explore_category_list.item(1))
            self.assertEqual([item[0] for item in queued], ["explore_results"])
            _, stale_results_done, stale_results_failed = queued.pop()
            self.assertTrue(dialog._explore_busy)

            # Selecting another category makes the first page request stale.
            dialog._explore_active_category = {
                "title": "另一个新分类",
                "url": "https://explore.test/other/{{page}}",
                "is_header": False,
            }
            dialog._load_explore_results()
            _, current_results_done, _ = queued.pop()
            stale_results_done(
                [
                    OnlineBookMeta(
                        channel_id="legado", remote_id="stale-book", title="迟到旧结果"
                    )
                ]
            )
            self.assertEqual(dialog.explore_results_list.count(), 0)
            self.assertTrue(dialog._explore_busy)
            stale_results_failed("late failure")
            self.assertTrue(dialog._explore_busy)
            self.assertEqual(dialog.explore_results_list.count(), 0)

            current_results_done(
                [
                    OnlineBookMeta(
                        channel_id="legado", remote_id="fresh-book", title="最新结果"
                    )
                ]
            )
            self.assertEqual(dialog.explore_results_list.count(), 1)
            self.assertIn("最新结果", dialog.explore_results_list.item(0).text())
            self.assertFalse(dialog._explore_busy)
            self.assertTrue(dialog.explore_next_btn.isEnabled())
        finally:
            dialog.shutdown()
            dialog.close()
            _app.processEvents()


if __name__ == "__main__":
    unittest.main()
