# -*- coding: utf-8 -*-
"""Legado 书源管理页（LegadoSourcesWidget）与 OnlineBooksDialog 的离屏测试。

覆盖静态约束、5,000 级分页前的 300+ 条大批量导入与筛选、含 JS 源拒绝、
本地/远程导入、单源诊断、主题切换、后台线程关闭，以及“搜索 → 详情 → 目录 →
加入书架 → 立即阅读 → 翻章”全链路。
"""

from __future__ import annotations

import ast
import base64
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from minireader.qt import QApplication  # noqa: E402
from minireader.ui import theme  # noqa: E402
from minireader.plugins.builtin.online_books.ui.legado_sources_widget import (  # noqa: E402
    PAGE_SIZE,
    LegadoSourcesWidget,
    _LEGADO_ORPHAN_THREADS,
)
from minireader.plugins.builtin.online_books.ui.online_books_dialog import (  # noqa: E402
    OnlineBooksDialog,
    _ORPHAN_THREADS,
)

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PACKAGE = ROOT / "minireader" / "plugins" / "builtin" / "online_books"
WIDGET_PATH = PLUGIN_PACKAGE / "ui" / "legado_sources_widget.py"
DIALOG_PATH = PLUGIN_PACKAGE / "ui" / "online_books_dialog.py"
SPEC_PATH = ROOT / "MiniReader.spec"
PLUGIN_ID = "online_books"

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

_SEARCH_HTML = """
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

_DETAIL_HTML = """
<html><body><div class="detail">
  <h1 class="title">三体</h1>
  <span class="author">刘慈欣</span><span class="status">完结</span>
  <p class="intro">地球往事三部曲</p>
  <span class="latest">第三章 三体游戏</span><span class="total">共 3 章</span>
  <img class="cover" src="/img/1.jpg"><a class="toc" href="/toc/1">目录</a>
</div></body></html>
"""

_TOC_PAGE_1 = """
<html><body>
  <div class="chapter"><a href="/chapter/1">第一章</a><span class="vip">免费</span></div>
  <div class="chapter"><a href="/chapter/2">第二章</a></div>
  <a class="next" href="/toc/1?page=2">下一页</a>
</body></html>
"""

_TOC_PAGE_2 = """
<html><body>
  <div class="chapter"><a href="/chapter/3">第三章</a><span class="vip">VIP</span></div>
  <a class="next" href="/toc/1?page=2">重复下一页</a>
</body></html>
"""

_CONTENT_PAGE_1 = (
    '<html><body><div class="content">第一页正文。广告(求月票)保留内容。</div>'
    '<a class="next" href="/chapter/1_2">下一页</a></body></html>'
)
_CONTENT_PAGE_2 = '<html><body><div class="content">第二页正文。</div></body></html>'
_CONTENT_CHAPTER_2 = '<html><body><div class="content">第二章正文。</div></body></html>'
_CONTENT_CHAPTER_3 = '<html><body><div class="content">第三章正文。</div></body></html>'


def _source(base_url: str, name: str = "UI 测试源", group: str = "精品") -> dict:
    """A complete pure-rule Legado source whose endpoints live on *base_url*."""
    return {
        "bookSourceUrl": base_url,
        "bookSourceName": name,
        "bookSourceGroup": group,
        "checkKeyWord": "stars",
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


def _js_source(base_url: str) -> dict:
    return {
        "bookSourceUrl": base_url,
        "bookSourceName": "脚本源",
        "bookSourceGroup": "待定",
        "ruleSearch": {"name": "@js: result"},
    }


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MiniReaderLegadoUITest/1.0"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send(self, body: bytes, content_type: str, status: int = 200) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:  # noqa: N802
        state = self.server.state  # type: ignore[attr-defined]
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        state.requests.append((path, query))
        if path == "/sources.json":
            delay = float(state.source_delay)
            if delay > 0:
                time.sleep(delay)
            self._send(state.source_payload, "application/json; charset=utf-8")
            return
        if path in ("/s", "/s/"):
            self._send(_SEARCH_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/img/1.jpg" or path == "/img/2.jpg":
            self._send(_TINY_PNG, "image/png")
            return
        if path == "/book/1":
            self._send(_DETAIL_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/toc/1":
            page_html = _TOC_PAGE_2 if query.get("page") == ["2"] else _TOC_PAGE_1
            self._send(page_html.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/chapter/1":
            self._send(_CONTENT_PAGE_1.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/chapter/1_2":
            self._send(_CONTENT_PAGE_2.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/chapter/2":
            self._send(_CONTENT_CHAPTER_2.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/chapter/3":
            self._send(_CONTENT_CHAPTER_3.encode("utf-8"), "text/html; charset=utf-8")
            return
        self._send(b"not found", "text/plain; charset=utf-8", status=404)


class _LegadoServer:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, list[str]]]] = []
        self.source_payload = b"[]"
        self.source_delay = 0.0
        self.httpd = _Server(("127.0.0.1", 0), _Handler)
        self.httpd.state = self  # type: ignore[attr-defined]
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
        finally:
            self.httpd.server_close()
            self._thread.join(timeout=3.0)


class LegadoUIStaticTests(unittest.TestCase):
    def _assert_qt_source(self, path: Path) -> str:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    self.assertNotIn(root, ("PySide6", "PyQt5"), alias.name)
                    self.assertNotEqual(alias.name, "minireader.qt")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                root = module.split(".")[0] if module else ""
                self.assertNotIn(root, ("PySide6", "PyQt5"), module)
        colors = re.findall(r"(?i)#(?:[0-9a-f]{8}|[0-9a-f]{6}|[0-9a-f]{3,4})\b", source)
        self.assertEqual(colors, [], f"hardcoded hex colors found in {path.name}")
        return source

    def test_static_qt_theme_imports_and_spec_hiddenimports(self) -> None:
        widget_source = self._assert_qt_source(WIDGET_PATH)
        dialog_source = self._assert_qt_source(DIALOG_PATH)
        self.assertIn("from minireader.qt import", widget_source)
        self.assertIn("theme.PALETTE", widget_source)
        self.assertIn("theme.ACTIVE_EXTRAS", widget_source)
        self.assertIn("class LegadoSourcesWidget(QWidget)", widget_source)
        self.assertIn("sourcesChanged = Signal()", widget_source)
        self.assertIn(f"PAGE_SIZE = {PAGE_SIZE}", widget_source)
        self.assertNotIn("exec_(", widget_source)
        self.assertNotIn(".exec()", widget_source)

        # Dialog integration: fifth tab, signal refresh, theme and shutdown relay.
        self.assertIn("from minireader.plugins.builtin.online_books.ui.legado_sources_widget import LegadoSourcesWidget", dialog_source)
        self.assertIn("self.legado_page = LegadoSourcesWidget(self.plugin)", dialog_source)
        self.assertIn('self.tabs.addTab(self.legado_page, "Legado 书源")', dialog_source)
        self.assertIn("self.legado_page.sourcesChanged.connect(self._on_legado_sources_changed)", dialog_source)
        self.assertIn("self._refresh_search_channels()", dialog_source)
        self.assertIn("self._refresh_channels()", dialog_source)
        self.assertIn("legado_page.apply_theme()", dialog_source)
        self.assertIn("legado_page.shutdown()", dialog_source)

        spec = SPEC_PATH.read_text(encoding="utf-8")
        for package in (
            '"bs4"',
            '"soupsieve"',
            '"lxml"',
            '"lxml.html"',
            '"lxml.etree"',
            '"minireader.plugins.builtin.online_books.ui.legado_sources_widget"',
        ):
            self.assertIn(package, spec)

    def test_pure_plugin_remains_qt_free(self) -> None:
        ui_dir = PLUGIN_PACKAGE / "ui"
        self.assertTrue((ui_dir / "legado_sources_widget.py").is_file())
        checked = 0
        for path in sorted(PLUGIN_PACKAGE.rglob("*.py")):
            # Qt is allowed only in the explicitly on-demand ui/ subtree.  Keep
            # scanning every non-UI module recursively, including inits.
            if ui_dir in path.parents:
                continue
            checked += 1
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name.split(".")[0], ("PySide6", "PyQt5", "minireader"))
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    self.assertNotIn(module.split(".")[0], ("PySide6", "PyQt5"))
                    self.assertFalse(module == "minireader.qt" or module.startswith("minireader.ui"))
        self.assertGreaterEqual(checked, 6)


class LegadoUIWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.windows: list[object] = []
        self.managers: list[object] = []
        self._tmp = tempfile.mkdtemp(prefix="mr-legado-ui-")
        self._old_env = {key: os.environ.get(key) for key in ("APPDATA", "HOME")}
        self._old_theme = theme.CURRENT
        os.environ["APPDATA"] = self._tmp
        os.environ["HOME"] = self._tmp
        self.server = _LegadoServer()

    def tearDown(self) -> None:
        for manager in self.managers:
            try:
                manager.unload_all()
            except Exception:
                pass
        self._app.processEvents()
        for window in list(self.windows):
            for timer_name in (
                "_geom_timer",
                "_progress_timer",
                "_snap_timer",
                "_leave_hide_timer",
                "_stealth_timer",
            ):
                timer = getattr(window, timer_name, None)
                if timer is not None:
                    timer.stop()
            anim = getattr(window, "_opacity_anim", None)
            if anim is not None:
                anim.stop()
            auto = getattr(window, "autoscroller", None)
            if auto is not None and hasattr(auto, "stop"):
                auto.stop()
            menu = getattr(window, "_plugins_menu", None)
            if menu is not None:
                try:
                    menu.close()
                except RuntimeError:
                    pass
            try:
                window._quit_on_close = False
                window.close()
                window.deleteLater()
            except RuntimeError:
                pass
        self.windows.clear()
        self.managers.clear()
        self._app.processEvents()
        for widget in list(self._app.topLevelWidgets()):
            if isinstance(widget, OnlineBooksDialog):
                try:
                    if not widget._closed:
                        widget.shutdown()
                    widget.close()
                    widget.deleteLater()
                except RuntimeError:
                    pass
        self._app.processEvents()
        self._drain_orphans(timeout=8.0)
        self.server.stop()
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        theme.apply_theme(self._old_theme)
        shutil.rmtree(self._tmp, ignore_errors=True)

    # ------------------------------------------------------------ helpers
    def _create_host(self):
        from minireader import __version__
        from minireader.plugins import PluginManager, PluginStateStore
        from minireader.storage import Library, ProgressStore, Settings, data_dir
        from minireader.ui.window import MiniWindow

        data_root = data_dir()
        user_dir = data_root / "plugins"
        user_dir.mkdir(parents=True, exist_ok=True)
        state_store = PluginStateStore(data_root / "plugins_state.json")
        ok, message = state_store.set_enabled(PLUGIN_ID, True)
        self.assertTrue(ok, message)
        manager = PluginManager(
            builtin_dir=PLUGIN_PACKAGE.parent,
            user_dir=user_dir,
            data_root=data_root,
            state_store=state_store,
            app_version=__version__,
        )
        self.managers.append(manager)
        window = MiniWindow(
            Settings(wheel_animation_ms=0),
            ProgressStore.load(),
            Library.load(),
            plugin_manager=manager,
        )
        window._quit_on_close = False
        window.resize(1024, 720)
        window.show()
        self._app.processEvents()
        window._geom_timer.stop()
        self.windows.append(window)
        record = manager.get_record(PLUGIN_ID)
        self.assertIsNotNone(record)
        self.assertEqual(record.status, "enabled", getattr(record, "error", ""))
        return window, manager, record.instance

    def _open_dialog(self, window) -> OnlineBooksDialog:
        menu = window._build_plugins_menu()
        action = next(
            (
                a
                for a in menu.actions()
                if not a.isSeparator() and a.text() == "在线书架 / 搜索"
            ),
            None,
        )
        self.assertIsNotNone(action)
        action.trigger()
        self._app.processEvents()
        record = window.plugin_manager.get_record(PLUGIN_ID)
        plugin = record.instance
        dialog = plugin._dialog
        self.assertIsInstance(dialog, OnlineBooksDialog)
        return dialog

    def _wait(self, predicate, *, timeout: float = 10.0, msg: str = "condition") -> None:
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            self._app.processEvents()
            try:
                if predicate():
                    self._app.processEvents()
                    return
            except Exception as exc:  # noqa: BLE001
                last_error = exc
            time.sleep(0.01)
        self._app.processEvents()
        detail = f"; last error: {last_error!r}" if last_error is not None else ""
        self.fail(f"timed out waiting for {msg}{detail}")

    def _drain_orphans(self, *, timeout: float = 8.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._app.processEvents()
            orphans = list(_ORPHAN_THREADS) + list(_LEGADO_ORPHAN_THREADS)
            if not orphans:
                return
            for thread in list(_LEGADO_ORPHAN_THREADS):
                if not thread.isRunning():
                    _LEGADO_ORPHAN_THREADS.discard(thread)
            for thread in list(_ORPHAN_THREADS):
                if not thread.isRunning():
                    _ORPHAN_THREADS.discard(thread)
            time.sleep(0.01)
        self.fail(
            "background legado threads did not finish: "
            f"{_ORPHAN_THREADS!r} {_LEGADO_ORPHAN_THREADS!r}"
        )

    def _write_source_file(self, payload: list[dict] | dict, name: str = "sources.json") -> Path:
        path = Path(self._tmp) / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def _import_file_through_ui(self, widget: LegadoSourcesWidget, payload: list[dict]) -> Path:
        path = self._write_source_file(payload)
        widget.import_file(str(path))
        self._wait(
            lambda: not widget._threads and "总书源：" in widget.stats_label.text(),
            msg="local source import completed",
        )
        return path

    def _find_source(self, plugin, keyword: str):
        matches = plugin.list_legado_sources(keyword=keyword)
        self.assertTrue(matches, f"no Legado source matched {keyword!r}")
        return matches[0]

    # ------------------------------------------- large import / paging / filters
    @mock.patch(
        "minireader.plugins.builtin.online_books.legado_store.js_engine_available",
        return_value=False,
    )
    def test_large_import_pagination_filters_batch_actions_js_reject_delete_clear_and_theme(self, _engine) -> None:
        window, manager, plugin = self._create_host()
        window.apply_theme("dark", persist=False)
        dialog = self._open_dialog(window)
        self.assertIsInstance(dialog.legado_page, LegadoSourcesWidget)
        dialog.tabs.setCurrentIndex(4)
        self._app.processEvents()
        widget = dialog.legado_page
        self.assertEqual(dialog.tabs.tabText(4), "Legado 书源")

        changed: list[int] = []
        widget.sourcesChanged.connect(lambda: changed.append(1))

        # The plugin manager imports its own private copy of the online_books
        # package, so patch the runtime flag on that loaded copy as well.
        store_module = sys.modules[type(plugin.channel_manager.legado_store).__module__]
        engine_patch = mock.patch.object(store_module, "js_engine_available", return_value=False)
        engine_patch.start()
        self.addCleanup(engine_patch.stop)

        real = _source(self.server.base_url)
        js = _js_source(f"{self.server.base_url}?js")
        bulk = [
            {
                "bookSourceUrl": f"https://bulk.example.test/source/{index:04d}",
                "bookSourceName": f"批量书源{index:04d}",
                "bookSourceGroup": "批量组",
            }
            for index in range(305)
        ]
        self._import_file_through_ui(widget, [real, js, *bulk])

        self.assertIn("新增 307", widget.status_label.text())
        self.assertIn("含 JS 1", widget.status_label.text())
        self.assertTrue(widget.stats_label.text().count("总书源：307") == 1)
        self.assertIn("纯规则可用：306", widget.stats_label.text())
        self.assertIn("含 JS：1", widget.stats_label.text())
        self.assertIn("可运行：306", widget.stats_label.text())
        # Only the current page exists as real QListWidgetItem objects.
        self.assertEqual(widget.source_list.count(), PAGE_SIZE)
        self.assertLessEqual(widget.source_list.count(), 200)
        self.assertIn("第 1 / 4 页", widget.page_label.text())
        self.assertIn("共 307 条", widget.page_label.text())
        self.assertFalse(widget.prev_btn.isEnabled())
        self.assertTrue(widget.next_btn.isEnabled())
        self.assertGreaterEqual(len(changed), 1)

        # Next / previous page controls work without materialising all 307 items.
        widget.next_btn.click()
        self._app.processEvents()
        self.assertEqual(widget.source_list.count(), PAGE_SIZE)
        self.assertIn("第 2 / 4 页", widget.page_label.text())
        self.assertTrue(widget.prev_btn.isEnabled())
        self.assertTrue(widget.next_btn.isEnabled())
        widget.next_btn.click()
        widget.next_btn.click()
        self._app.processEvents()
        self.assertEqual(widget.source_list.count(), 7)
        self.assertIn("第 4 / 4 页", widget.page_label.text())
        self.assertFalse(widget.next_btn.isEnabled())
        widget.prev_btn.click()
        widget.prev_btn.click()
        widget.prev_btn.click()
        self._app.processEvents()
        self.assertIn("第 1 / 4 页", widget.page_label.text())

        # Group + keyword (debounced on textChanged, plus Return immediate).
        group_index = widget.group_combo.findData("批量组")
        self.assertGreater(group_index, 0)
        widget.group_combo.setCurrentIndex(group_index)
        self._app.processEvents()
        self.assertEqual(len(widget._filtered_records), 305)
        self.assertEqual(widget.source_list.count(), PAGE_SIZE)
        self.assertIn("共 305 条", widget.page_label.text())

        widget.keyword_input.setText("批量书源0199")
        self._wait(lambda: len(widget._filtered_records) == 1, timeout=3.0, msg="debounced keyword filter")
        self.assertEqual(widget.source_list.count(), 1)
        self.assertIn("批量书源0199", widget.source_list.item(0).text())
        self.assertIn("共 1 条", widget.page_label.text())

        widget.keyword_input.clear()
        widget.keyword_input.returnPressed.emit()
        self._app.processEvents()
        self.assertEqual(len(widget._filtered_records), 305)
        # Restore all groups for the remaining actions.
        widget.group_combo.setCurrentIndex(widget.group_combo.findData(""))
        self._app.processEvents()
        self.assertEqual(len(widget._filtered_records), 307)
        self.assertEqual(widget.source_list.count(), PAGE_SIZE)

        # JS sources stay unchecked and the reason is shown both in list and status.
        widget.keyword_input.setText("脚本源")
        widget.keyword_input.returnPressed.emit()
        self._app.processEvents()
        self.assertEqual(widget.source_list.count(), 1)
        self.assertIn("JS不支持", widget.source_list.item(0).text())
        detail_text = (
            widget.detail_support_label.text()
            + widget.detail_error_label.text()
            + widget.detail_name_label.text()
        )
        self.assertIn("脚本源", detail_text)
        self.assertIn("含 JS 脚本（暂不支持）", widget.detail_support_label.text())
        js_record = self._find_source(plugin, "脚本源")
        self.assertFalse(js_record.enabled)
        widget.toggle_btn.click()
        self._app.processEvents()
        self.assertIn("含 JS 脚本（暂不支持）", widget.status_label.text())
        self.assertIn("无法启用", widget.status_label.text())
        self.assertFalse(plugin.get_legado_source(js_record.source_id).enabled)
        self.assertIn("JS不支持", widget.source_list.item(0).text())

        # Enable only the pure-rule sources on the current page; the hint mentions 15.
        widget.keyword_input.clear()
        widget.keyword_input.returnPressed.emit()
        self._app.processEvents()
        page_records = widget._current_page_records()
        runnable_ids = [
            record.source_id
            for record in page_records
            if bool(getattr(record, "supports_js", False))
        ]
        self.assertGreaterEqual(len(runnable_ids), 90)
        widget.enable_page_runnable_btn.click()
        self._app.processEvents()
        stats = plugin.legado_stats()
        self.assertEqual(int(stats["enabled"]), len(runnable_ids))
        self.assertGreaterEqual(int(stats["enabled"]), 90)
        self.assertGreaterEqual(int(stats["runnable_enabled"]), 90)
        self.assertIn("单次搜索最多使用前 15 个已启用的纯规则书源", widget.status_label.text())
        self.assertFalse(plugin.get_legado_source(js_record.source_id).enabled)

        widget.disable_all_btn.click()
        self._app.processEvents()
        self.assertEqual(int(plugin.legado_stats()["enabled"]), 0)
        self.assertIn("已禁用全部", widget.status_label.text())

        # Delete one selected source (single-item action).
        widget.keyword_input.setText("批量书源0000")
        widget.keyword_input.returnPressed.emit()
        self._app.processEvents()
        widget.delete_btn.click()
        self._app.processEvents()
        self.assertIn("已删除书源", widget.status_label.text())
        self.assertEqual(int(plugin.legado_stats()["total"]), 306)
        self.assertIn("总书源：306", widget.stats_label.text())
        widget.keyword_input.clear()
        widget.keyword_input.returnPressed.emit()
        self._app.processEvents()
        self.assertIn("共 306 条", widget.page_label.text())

        # Clear-all needs two clicks: first arms, second executes.
        widget.clear_all_btn.click()
        self._app.processEvents()
        self.assertEqual(widget.clear_all_btn.text(), "确认清空全部？")
        self.assertEqual(int(plugin.legado_stats()["total"]), 306)
        self.assertIn("再次点击", widget.status_label.text())
        widget.clear_all_btn.click()
        self._app.processEvents()
        self.assertEqual(int(plugin.legado_stats()["total"]), 0)
        self.assertEqual(widget.source_list.count(), 0)
        self.assertIn("已清空全部 306 条", widget.status_label.text())
        self.assertEqual(widget.clear_all_btn.text(), "清空全部")
        self.assertGreaterEqual(len(changed), 5)

        # Dark <-> light theme propagation through OnlineBooksDialog to the widget.
        dark_palette = dict(theme.PALETTE)
        dark_style = widget.styleSheet()
        self.assertIn(f"background: {dark_palette['field']}", dark_style)
        window.apply_theme("light", persist=False)
        self._app.processEvents()
        light_palette = dict(theme.PALETTE)
        self.assertNotEqual(dark_palette["field"], light_palette["field"])
        light_style = widget.styleSheet()
        self.assertNotEqual(light_style, dark_style)
        self.assertIn(f"background: {light_palette['field']}", light_style)
        self.assertIn(f"color: {light_palette['warn']}", light_style)
        window.apply_theme("dark", persist=False)
        self._app.processEvents()
        self.assertEqual(widget.styleSheet(), dark_style)

    # --------------------------------------------- URL import + single source test
    def test_url_import_enable_and_test_source_shows_search_toc_chapter_result(self) -> None:
        window, manager, plugin = self._create_host()
        dialog = self._open_dialog(window)
        dialog.tabs.setCurrentIndex(4)
        self._app.processEvents()
        widget = dialog.legado_page
        self.server.source_payload = json.dumps(
            [_source(self.server.base_url)], ensure_ascii=False
        ).encode("utf-8")

        self.assertEqual(
            widget.url_input.placeholderText(),
            "输入书源 JSON 订阅链接（http/https）",
        )
        widget.url_input.setText(f"{self.server.base_url}/sources.json")
        widget.import_url_btn.click()
        self._wait(
            lambda: not widget._threads and "总书源：1" in widget.stats_label.text(),
            msg="URL source import completed",
        )
        self.assertIn("新增 1", widget.status_label.text())
        self.assertIn("含 JS 0", widget.status_label.text())
        self.assertTrue(any(path == "/sources.json" for path, _query in self.server.requests))
        self.assertEqual(widget.source_list.count(), 1)
        record = self._find_source(plugin, "UI 测试源")
        self.assertFalse(record.enabled)
        self.assertIn("○", widget.source_list.item(0).text())
        self.assertIn("纯规则", widget.detail_support_label.text())

        # Enable the source through the UI, which also refreshes dialog tabs.
        widget.toggle_btn.click()
        self._wait(
            lambda: bool(plugin.get_legado_source(record.source_id).enabled),
            msg="source enabled through UI",
        )
        self.assertIn("已启用书源", widget.status_label.text())
        self.assertIn("✓", widget.source_list.item(0).text())

        # Test the source using its checkKeyWord (keyword box intentionally empty).
        self.assertEqual(widget.test_keyword_input.text(), "")
        widget.test_btn.click()
        self._wait(
            lambda: "测试成功" in widget.detail_test_label.text() and not widget._threads,
            msg="single-source diagnostic completed",
        )
        test_text = widget.detail_test_label.text()
        self.assertIn("测试成功", test_text)
        self.assertIn("耗时", test_text)
        self.assertIn("搜索 2 条", test_text)
        self.assertIn("目录 3 章", test_text)
        self.assertIn("首章", test_text)
        self.assertIn("三体", test_text)
        self.assertIn("测试成功", widget.status_label.text())
        self.assertEqual(widget.test_btn.text(), "测试书源")
        self.assertTrue(widget.test_btn.isEnabled())
        paths = [path for path, _query in self.server.requests]
        self.assertIn("/s", paths)
        self.assertIn("/book/1", paths)
        self.assertIn("/toc/1", paths)
        self.assertIn("/chapter/1", paths)
        search_queries = [query for path, query in self.server.requests if path == "/s"]
        self.assertTrue(search_queries)
        self.assertEqual(search_queries[-1].get("q"), ["stars"])

    # ------------------------------------------- full chain to MiniWindow.reader
    def test_search_detail_toc_add_shelf_and_read_legado_book_in_host_reader(self) -> None:
        window, manager, plugin = self._create_host()
        dialog = self._open_dialog(window)
        widget = dialog.legado_page
        dialog.tabs.setCurrentIndex(4)
        self._app.processEvents()
        self._import_file_through_ui(widget, [_source(self.server.base_url)])
        record = self._find_source(plugin, "UI 测试源")
        widget.toggle_btn.click()
        self._wait(lambda: bool(plugin.get_legado_source(record.source_id).enabled), msg="source enabled")

        # Switch to Search tab and explicitly select the Legado custom source.
        dialog.tabs.setCurrentIndex(0)
        self._app.processEvents()
        combo = dialog.search_channel_combo
        legado_index = combo.findData("legado")
        self.assertGreaterEqual(legado_index, 0)
        combo.setCurrentIndex(legado_index)
        self._app.processEvents()
        self.assertEqual(dialog._search_channel_id, "legado")
        self.assertTrue(dialog.search_btn.isEnabled())

        dialog.search_input.setText("stars")
        dialog.search_btn.click()
        self._wait(
            lambda: dialog._detail_loaded
            and not dialog._threads
            and "找到 2 本" in dialog.search_status_label.text(),
            timeout=12.0,
            msg="Legado search results and detail loaded",
        )
        self.assertEqual(dialog.search_results.count(), 2)
        self.assertIn("三体", dialog.search_results.item(0).text())
        self.assertIn("刘慈欣", dialog.search_results.item(0).text())
        self.assertEqual(dialog.detail_title_label.text(), "三体")
        self.assertIn("刘慈欣", dialog.detail_meta_label.text())
        self.assertIn("来源渠道", dialog.detail_meta_label.text())
        self.assertIn("Legado", dialog.detail_meta_label.text())
        self.assertIn("地球往事三部曲", dialog.detail_summary.toPlainText())
        self.assertIn("详情已更新", dialog.detail_status_label.text())
        meta = dialog._detail_meta
        self.assertIsNotNone(meta)
        self.assertEqual(meta.channel_id, "legado")
        self.assertEqual(meta.author, "刘慈欣")
        self.assertEqual(meta.title, "三体")

        # TOC renders three chapters parsed by the pure-rule engine.
        dialog.detail_toc_btn.click()
        self._wait(
            lambda: dialog.detail_toc_list.count() == 3 and dialog.detail_toc_list.isVisible(),
            timeout=10.0,
            msg="Legado table of contents",
        )
        self.assertEqual(
            [dialog.detail_toc_list.item(i).text() for i in range(3)],
            ["1. 第一章", "2. 第二章", "3. 第三章"],
        )
        self.assertIn("目录已加载，共 3 章", dialog.detail_status_label.text())

        # Add to the online shelf (plugin-local, not the host local library).
        dialog.detail_shelf_btn.click()
        self._app.processEvents()
        book_id = meta.id
        self.assertTrue(plugin.shelf_store.is_in_shelf(book_id))
        self.assertEqual(dialog.detail_shelf_btn.text(), "移出书架")
        self.assertIn("已加入书架", dialog.detail_status_label.text())

        # Clicking 立即阅读 opens the real MiniWindow reader with the first chapter.
        dialog.detail_read_btn.click()
        self._wait(
            lambda: not dialog.isVisible()
            and window.book is not None
            and "第一页正文" in window.reader.toPlainText(),
            timeout=12.0,
            msg="Legado first chapter shown in MiniWindow.reader",
        )
        self.assertTrue(dialog._closed)
        self.assertIsNone(plugin._dialog)
        self.assertEqual(window.book.id, book_id)
        self.assertEqual(window.book.title, "三体")
        self.assertFalse(window.book.is_local)
        reader_text = window.reader.toPlainText()
        self.assertIn("第一页正文。保留内容。", reader_text)
        self.assertIn("第二页正文。", reader_text)
        self.assertNotIn("求月票", reader_text)
        self.assertEqual(window.chapter_index, 0)

        # Chapter navigation works through the host and fetches remote chapter 2.
        window.step_chapter(1)
        self._wait(
            lambda: window.chapter_index == 1
            and "第二章正文" in window.reader.toPlainText(),
            timeout=12.0,
            msg="next chapter loaded in MiniWindow.reader",
        )
        self.assertEqual(window.book.id, book_id)
        self.assertIn("第二章正文。", window.reader.toPlainText())

    # ---------------------------------- shutdown while background work pending
    def test_close_and_plugin_disable_safely_detach_pending_background_tasks(self) -> None:
        window, manager, plugin = self._create_host()
        dialog = self._open_dialog(window)
        dialog.tabs.setCurrentIndex(4)
        self._app.processEvents()
        widget = dialog.legado_page
        self.server.source_payload = json.dumps(
            [_source(self.server.base_url)], ensure_ascii=False
        ).encode("utf-8")
        self.server.source_delay = 0.5

        widget.url_input.setText(f"{self.server.base_url}/sources.json")
        widget.import_url_btn.click()
        self._wait(lambda: bool(widget._threads), timeout=2.0, msg="background import started")
        threads = list(widget._threads.values())
        self.assertTrue(any(thread.isRunning() for thread in threads))

        # Closing the dialog detaches pending callbacks and keeps the thread alive safely.
        dialog.close_btn.click()
        self._wait(lambda: dialog._closed and widget._closed, timeout=2.0, msg="dialog closed")
        self.assertTrue(_LEGADO_ORPHAN_THREADS)
        self._drain_orphans(timeout=8.0)
        self._app.processEvents()
        self.assertEqual(_ORPHAN_THREADS, set())
        self.assertEqual(_LEGADO_ORPHAN_THREADS, set())
        self.assertTrue(any(path == "/sources.json" for path, _query in self.server.requests))
        self.assertIsNone(plugin._dialog)
        self.assertTrue(window.isVisible())

        # Re-open, start another slow task, then disable the whole plugin.
        dialog2 = self._open_dialog(window)
        self.assertIsNot(dialog2, dialog)
        dialog2.tabs.setCurrentIndex(4)
        self._app.processEvents()
        widget2 = dialog2.legado_page
        self.server.source_delay = 0.5
        widget2.url_input.setText(f"{self.server.base_url}/sources.json")
        widget2.import_url_btn.click()
        self._wait(lambda: bool(widget2._threads), timeout=2.0, msg="second background import started")
        self.assertEqual(len(widget2._threads), 1)

        record = manager.disable_plugin(PLUGIN_ID)
        self._app.processEvents()
        self.assertEqual(record.status, "disabled")
        self.assertTrue(dialog2._closed)
        self.assertTrue(widget2._closed)
        self.assertFalse(dialog2.isVisible())
        self.assertIsNone(plugin._dialog)
        self.assertTrue(window.isVisible())
        self._drain_orphans(timeout=8.0)
        self._app.processEvents()
        self.assertEqual(_LEGADO_ORPHAN_THREADS, set())
        # Late worker completions must not reopen or mutate the closed dialogs.
        self.assertFalse(dialog2.isVisible())
        self.assertIsNone(plugin._dialog)


# Task 10 offscreen UI tests: multi-select, bulk actions, concurrent validation
# progress, cancellation and shutdown thread safety.
from tests.legado_task10_cases import LegadoBulkWidgetTests  # noqa: F401, E402


if __name__ == "__main__":
    unittest.main()
