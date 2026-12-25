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

        dialog_src = (ROOT / "minireader" / "ui" / "legado_login_dialog.py").read_text(
            encoding="utf-8"
        )
        self.assertNotRegex(dialog_src, r"#[0-9a-fA-F]{6}\b")
        spec_src = (ROOT / "MiniReader.spec").read_text(encoding="utf-8")
        self.assertIn("minireader.ui.legado_login_dialog", spec_src)

    def test_login_dialog_fallback_manual_cookie_clear_and_form(self) -> None:
        from minireader.ui.legado_login_dialog import LegadoLoginDialog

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

    def test_online_books_dialog_explore_tab(self) -> None:
        from minireader.plugins.builtin.online_books.models import OnlineBookMeta
        from minireader.ui.online_books_dialog import OnlineBooksDialog

        class _FakeExplorePlugin:
            def __init__(self) -> None:
                self.channel_manager = None
                self.calls: list[tuple] = []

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

        plugin = _FakeExplorePlugin()
        dialog = OnlineBooksDialog(plugin)
        try:
            self.assertEqual(dialog.tabs.count(), 6)
            self.assertEqual(dialog.tabs.tabText(5), "发现")
            dialog.tabs.setCurrentIndex(5)
            for _ in range(50):
                _app.processEvents()
                if dialog.explore_category_list.count() >= 2:
                    break
                import time
                time.sleep(0.02)
            self.assertEqual(dialog.explore_category_list.count(), 2)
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
        finally:
            dialog.shutdown()
            dialog.close()
            _app.processEvents()


if __name__ == "__main__":
    unittest.main()
