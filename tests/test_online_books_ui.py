# -*- coding: utf-8 -*-
"""在线书架界面（OnlineBooksDialog）与宿主联动的离屏 Qt 测试。

覆盖真实 MiniWindow 顶栏入口、Gutendex 本地模拟 HTTP 服务、主题切换、
搜索/详情/目录/正文阅读、书架与历史管理、渠道配置与生命周期清理。
"""

from __future__ import annotations

import ast
import base64
import json
import os
import re
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from minireader.qt import QApplication, QCheckBox, QLineEdit, Qt  # noqa: E402
from minireader.ui import theme  # noqa: E402
from minireader.plugins.builtin.online_books.ui.online_books_dialog import (  # noqa: E402
    OnlineBooksDialog,
    _ORPHAN_THREADS,
)

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PACKAGE = ROOT / "minireader" / "plugins" / "builtin" / "online_books"
DIALOG_PATH = PLUGIN_PACKAGE / "ui" / "online_books_dialog.py"
PLUGIN_ID = "online_books"
ENTRY = (PLUGIN_ID, "online_books_open")

_GUTENBERG_TEXT = """The Project Gutenberg eBook of Pride and Prejudice

*** START OF THE PROJECT GUTENBERG EBOOK PRIDE AND PREJUDICE ***

Chapter I

It is a truth universally acknowledged, that a single man in possession
of a good fortune, must be in want of a wife.

Chapter II

Mr. Bennet was among the earliest of those who waited on Mr. Bingley.

Chapter III

Not all that Mrs. Bennet, however, with the assistance of her five
daughters, could ask on the subject.

*** END OF THE PROJECT GUTENBERG EBOOK PRIDE AND PREJUDICE ***
"""

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class _MockHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MiniReaderMock/1.0"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        state = self.server.state  # type: ignore[attr-defined]
        parsed = urlsplit(self.path)
        path = parsed.path
        state.requests.append((path, parse_qs(parsed.query)))
        delay = float(state.delays.get(path, 0.0))
        if delay > 0:
            time.sleep(delay)
        route = state.routes.get(path)
        if route is None:
            body = b"not found"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        status, content_type, payload = route
        if callable(payload):
            payload = payload()
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass


class _MockGutendex:
    """Tiny local Gutendex-compatible server (search/detail/text/cover)."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, list[str]]]] = []
        self.delays: dict[str, float] = {}
        self.routes: dict[str, tuple[int, str, object]] = {}
        self.httpd = _MockHTTPServer(("127.0.0.1", 0), _MockHandler)
        self.httpd.state = self  # type: ignore[attr-defined]
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.book = {
            "id": 1342,
            "title": "Pride and Prejudice",
            "authors": [{"name": "Jane Austen", "birth_year": 1775, "death_year": 1817}],
            "summaries": ["A classic novel for online UI tests."],
            "bookshelves": ["Best Books Ever Listings", "Romance"],
            "copyright": False,
            "formats": {
                "text/plain; charset=utf-8": f"{self.base_url}/files/1342.txt",
                "image/jpeg": f"{self.base_url}/covers/1342.jpg",
            },
        }
        self.routes = {
            "/books": (
                200,
                "application/json; charset=utf-8",
                lambda: json.dumps({"count": 1, "results": [self.book]}, ensure_ascii=False),
            ),
            "/books/1342": (
                200,
                "application/json; charset=utf-8",
                lambda: json.dumps(self.book, ensure_ascii=False),
            ),
            "/files/1342.txt": (200, "text/plain; charset=utf-8", _GUTENBERG_TEXT),
            "/covers/1342.jpg": (200, "image/png", _TINY_PNG),
        }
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


class OnlineBooksDialogStaticTests(unittest.TestCase):
    def test_dialog_uses_host_qt_binding_and_theme_without_hardcoded_hex(self) -> None:
        source = DIALOG_PATH.read_text(encoding="utf-8")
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
        self.assertIn("from minireader.qt import", source)
        self.assertIn("theme.PALETTE", source)
        self.assertIn("theme.ACTIVE_EXTRAS", source)
        colors = re.findall(r"(?i)#(?:[0-9a-f]{8}|[0-9a-f]{6}|[0-9a-f]{3,4})\b", source)
        self.assertEqual(colors, [])
        self.assertNotIn("exec_(", source)
        self.assertNotIn(".exec()", source)
        # The builtin plugin keeps Qt out of its module import graph: the UI
        # module is imported lazily only when the entry is actually invoked.
        plugin_source = (PLUGIN_PACKAGE / "plugin.py").read_text(encoding="utf-8")
        plugin_tree = ast.parse(plugin_source)
        for node in ast.walk(plugin_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], ("PySide6", "PyQt5", "minireader"))
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                self.assertNotIn(module.split(".")[0], ("PySide6", "PyQt5"))
                self.assertNotIn("minireader.qt", module)
                self.assertFalse(module.startswith("minireader.ui"))
        self.assertIn('import_module(\n                    "minireader.plugins.builtin.online_books.ui.online_books_dialog"\n                )', plugin_source)


class OnlineBooksDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.windows: list[object] = []
        self.managers: list[object] = []
        self._tmp = tempfile.mkdtemp(prefix="mr-online-ui-")
        self._old_env = {key: os.environ.get(key) for key in ("APPDATA", "HOME")}
        self._old_theme = theme.CURRENT
        os.environ["APPDATA"] = self._tmp
        os.environ["HOME"] = self._tmp
        self.server = _MockGutendex()

    def tearDown(self) -> None:
        # Detach dialogs before the windows that own them go away.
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
            plugin = getattr(window, "plugin_manager", None)
            if plugin is not None:
                try:
                    plugin.unload_all()
                except Exception:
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
    def _create_host(self, *, configure: bool = True, enable: bool = True):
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
        # Showing/resizing the host arms its geometry-save debounce. This test
        # uses the host only to reach the online plugin and then asserts that
        # host preference files stay byte-identical, so stop that unrelated
        # background save while the test runs.
        window._geom_timer.stop()
        self.windows.append(window)
        record = manager.get_record(PLUGIN_ID)
        self.assertIsNotNone(record)
        self.assertEqual(record.status, "enabled", getattr(record, "error", ""))
        plugin = record.instance
        # Keep these legacy UI scenarios deterministic: they exercise the
        # original three channels.  The built-in Legado channel is covered by
        # its own dedicated tests.
        plugin.channel_manager.disable_channel("legado")
        if configure:
            plugin.channel_manager.configure_channel(
                "gutendex", {"base_url": self.server.base_url}
            )
            if enable:
                self.assertTrue(plugin.channel_manager.enable_channel("gutendex"))
        return window, manager, plugin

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
        self.assertIsNotNone(record)
        plugin = record.instance
        dialog = plugin._dialog
        self.assertIsInstance(dialog, OnlineBooksDialog)
        return dialog

    def _wait(self, predicate, *, timeout: float = 8.0, msg: str = "condition") -> None:
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            self._app.processEvents()
            try:
                if predicate():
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
            orphans = list(_ORPHAN_THREADS)
            if not orphans:
                return
            for thread in orphans:
                if not thread.isRunning():
                    _ORPHAN_THREADS.discard(thread)
            time.sleep(0.01)
        self.fail(f"background dialog threads did not finish: {_ORPHAN_THREADS!r}")

    def _click_channel(self, dialog: OnlineBooksDialog, channel_id: str) -> None:
        row = next(
            index
            for index, info in enumerate(dialog._channel_infos)
            if str(info.get("id") or "") == channel_id
        )
        dialog.channel_list.setCurrentRow(row)
        self._app.processEvents()
        self.assertEqual(dialog._selected_channel_id, channel_id)

    def _search_mock_book(self, dialog: OnlineBooksDialog, query: str = "Pride") -> None:
        dialog.search_input.setText(query)
        self.assertTrue(dialog.search_btn.isEnabled())
        dialog.search_btn.click()
        self._wait(
            lambda: dialog._detail_loaded and not dialog._threads and not _ORPHAN_THREADS,
            msg="search results, detail and cover loaded",
        )
        self._app.processEvents()

    # ------------------------------------------------- theme / lifecycle
    def test_menu_opens_non_modal_dialog_reuses_it_and_tracks_theme(self) -> None:
        window, manager, plugin = self._create_host(configure=False)
        window.apply_theme("dark", persist=False)
        self._app.processEvents()
        dialog = self._open_dialog(window)
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.isModal())
        self.assertIs(dialog.parent(), window)
        self.assertTrue(bool(dialog.windowFlags() & Qt.Tool))
        self.assertEqual(
            [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())],
            ["搜索与发现", "在线书架", "阅读历史", "渠道管理", "Legado 书源", "发现"],
        )
        self.assertIs(dialog.legado_page, dialog.tabs.widget(4))
        self.assertEqual(dialog.objectName(), "OnlineBooksDialog")
        self.assertIn("就绪", window._last_plugin_message)
        dark_style = dialog.styleSheet()
        self.assertIn(f"background: {theme.PALETTE['bg']}", dark_style)
        self.assertIn(f"color: {theme.PALETTE['fg']}", dark_style)

        window.apply_theme("light", persist=False)
        self._app.processEvents()
        light_style = dialog.styleSheet()
        self.assertNotEqual(dark_style, light_style)
        self.assertIn(f"background: {theme.PALETTE['bg']}", light_style)
        self.assertTrue(dialog.isVisible())

        # Triggering the entry again raises the same live window.
        again = self._open_dialog(window)
        self.assertIs(again, dialog)
        self.assertEqual(len([w for w in self._app.topLevelWidgets() if isinstance(w, OnlineBooksDialog) and w.isVisible()]), 1)

        # The close button closes cleanly and clears the plugin's reference.
        dialog.close_btn.click()
        self._app.processEvents()
        self.assertFalse(dialog.isVisible())
        self.assertTrue(dialog._closed)
        self.assertIsNone(plugin._dialog)

        reopened = self._open_dialog(window)
        self.assertIsNot(reopened, dialog)
        self.assertTrue(reopened.isVisible())
        self.assertIs(plugin._dialog, reopened)

        # Disabling the plugin closes any live dialog and removes the host entry.
        record = manager.disable_plugin(PLUGIN_ID)
        self._app.processEvents()
        self.assertEqual(record.status, "disabled")
        self.assertTrue(reopened._closed)
        self.assertFalse(reopened.isVisible())
        self.assertIsNone(plugin._dialog)
        self.assertNotIn(ENTRY, window._plugin_entries)
        self.assertTrue(window.isVisible())
        labels = [
            a.text()
            for a in window._build_plugins_menu().actions()
            if not a.isSeparator()
        ]
        self.assertNotIn("在线书架 / 搜索", labels)

        # Re-enabling opens a fresh dialog; unloading closes it too.
        record = manager.enable_plugin(PLUGIN_ID)
        self._app.processEvents()
        self.assertEqual(record.status, "enabled")
        self.assertIn(ENTRY, window._plugin_entries)
        unloaded_dialog = self._open_dialog(window)
        self.assertIsNot(unloaded_dialog, reopened)
        self.assertTrue(unloaded_dialog.isVisible())
        record = manager.unload_plugin(PLUGIN_ID)
        self._app.processEvents()
        self.assertEqual(record.status, "discovered")
        self.assertIsNone(record.instance)
        self.assertTrue(unloaded_dialog._closed)
        self.assertFalse(unloaded_dialog.isVisible())
        self.assertIsNone(plugin._dialog)
        self.assertTrue(window.isVisible())

    # ------------------------------------------- full read flow with mock
    def test_search_detail_toc_read_navigate_shelf_and_history_are_isolated(self) -> None:
        from minireader.plugins.builtin.online_books.models import make_online_book_id
        from minireader.storage import data_dir

        window, manager, plugin = self._create_host()
        dialog = self._open_dialog(window)
        data_root = data_dir()
        host_files = {
            name: (data_root / name).read_bytes() if (data_root / name).exists() else None
            for name in ("settings.json", "library.json", "progress.json")
        }

        # Search.
        self.assertEqual(dialog.search_mode_combo.count(), 2)
        self.assertEqual(
            [dialog.search_mode_combo.itemData(i) for i in range(2)], ["title", "author"]
        )
        self.assertEqual(dialog.search_channel_combo.count(), 2)
        self.assertEqual(dialog.search_channel_combo.itemData(0), "")
        self.assertEqual(dialog.search_channel_combo.itemData(1), "gutendex")
        self.assertTrue(dialog.search_btn.isEnabled())
        self._search_mock_book(dialog, "Pride")
        search_request = next(
            (query for path, query in self.server.requests if path == "/books"), {}
        )
        self.assertEqual(search_request.get("search"), ["Pride"])
        self.assertEqual(dialog.search_results.count(), 1)
        item_text = dialog.search_results.item(0).text()
        self.assertIn("Pride and Prejudice", item_text)
        self.assertIn("Jane Austen", item_text)
        self.assertIn("分类：Best Books Ever Listings, Romance", item_text)
        self.assertIn("找到 1 本", dialog.search_status_label.text())
        # The first result is auto-selected and its detail loaded.
        self.assertTrue(dialog._detail_loaded)
        self.assertEqual(dialog.detail_title_label.text(), "Pride and Prejudice")
        self.assertIn("Jane Austen", dialog.detail_meta_label.text())
        self.assertIn("来源渠道：Project Gutenberg（Gutendex）", dialog.detail_meta_label.text())
        self.assertIn("公有领域", dialog.detail_meta_label.text())
        self.assertIn("分类：Best Books Ever Listings, Romance", dialog.detail_meta_label.text())
        self.assertIn("更新时间：未知", dialog.detail_meta_label.text())
        self.assertEqual(
            dialog.detail_summary.toPlainText(), "A classic novel for online UI tests."
        )
        self.assertIn("详情已更新", dialog.detail_status_label.text())
        self.assertFalse(dialog.detail_cover_label.pixmap().isNull())
        self.assertEqual(dialog.detail_shelf_btn.text(), "加入书架")
        self.assertTrue(dialog.detail_shelf_btn.isEnabled())
        self.assertEqual(dialog.detail_read_btn.text(), "立即阅读")
        self.assertTrue(dialog.detail_read_btn.isEnabled())
        self.assertTrue(dialog.detail_toc_btn.isEnabled())

        # Add to plugin shelf (not the local library).
        dialog.detail_shelf_btn.click()
        self._app.processEvents()
        book_id = make_online_book_id("gutendex", "1342")
        self.assertTrue(plugin.shelf_store.is_in_shelf(book_id))
        self.assertEqual(dialog.detail_shelf_btn.text(), "移出书架")
        self.assertTrue(dialog.detail_shelf_btn.isEnabled())
        self.assertIn("已加入书架", dialog.detail_status_label.text())
        self.assertEqual(dialog.shelf_list.count(), 1)
        self.assertIn("Pride and Prejudice", dialog.shelf_list.item(0).text())
        # The detail button toggles back to “加入书架” and removes the shelf record.
        dialog.detail_shelf_btn.click()
        self._app.processEvents()
        self.assertFalse(plugin.shelf_store.is_in_shelf(book_id))
        self.assertEqual(dialog.detail_shelf_btn.text(), "加入书架")
        self.assertEqual(dialog.shelf_list.count(), 0)
        self.assertIn("已移出书架", dialog.detail_status_label.text())
        dialog.detail_shelf_btn.click()
        self._app.processEvents()
        self.assertTrue(plugin.shelf_store.is_in_shelf(book_id))
        self.assertEqual(dialog.detail_shelf_btn.text(), "移出书架")
        self.assertEqual(dialog.shelf_list.count(), 1)

        # Table of contents.
        dialog.detail_toc_btn.click()
        self._wait(
            lambda: dialog.detail_toc_list.count() == 3 and dialog.detail_toc_list.isVisible(),
            msg="table of contents",
        )
        self.assertEqual(
            [dialog.detail_toc_list.item(i).text() for i in range(3)],
            ["1. Chapter I", "2. Chapter II", "3. Chapter III"],
        )
        self.assertIn("目录已加载，共 3 章", dialog.detail_status_label.text())
        self.assertTrue(dialog.detail_toc_list.isVisible())

        # Reading a concrete chapter opens the host reader and closes the dialog.
        second = dialog.detail_toc_list.item(1)
        dialog.detail_toc_list.itemClicked.emit(second)
        self._wait(
            lambda: not dialog.isVisible()
            and window.book is not None
            and "Mr. Bennet was among the earliest" in window.reader.toPlainText(),
            timeout=10.0,
            msg="online chapter II in host reader",
        )
        self.assertTrue(dialog._closed)
        self.assertIsNone(plugin._dialog)
        book = window.book
        self.assertEqual(book.id, book_id)
        self.assertEqual(book.title, "Pride and Prejudice")
        self.assertEqual(book.author, "Jane Austen")
        self.assertFalse(book.is_local)
        self.assertEqual(window.chapter_index, 1)
        self.assertEqual(window.toc_panel.model.source_count(), 3)
        self.assertIn("Chapter II", window.toc_panel.model.title_at(1))
        self.assertIn("Mr. Bennet was among the earliest", window.reader.toPlainText())

        # Navigate to the next chapter through the host and persist progress
        # only inside the plugin's own data directory.
        window.step_chapter(1)
        self._wait(
            lambda: window.chapter_index == 2
            and "Not all that Mrs. Bennet" in window.reader.toPlainText(),
            timeout=10.0,
            msg="online chapter III in host reader",
        )
        window.persist_progress()
        self._app.processEvents()
        saved = plugin.shelf_store.get_progress(book_id)
        self.assertIsNotNone(saved)
        self.assertEqual(int(saved.chapter), 2)
        history_entries = plugin.shelf_store.list_history_entries()
        self.assertTrue(history_entries)
        self.assertEqual(history_entries[0].id, book_id)
        self.assertEqual(int(history_entries[0].chapter), 2)

        # Host settings/library/progress are untouched and never name the online book.
        after = {
            name: (data_root / name).read_bytes() if (data_root / name).exists() else None
            for name in ("settings.json", "library.json", "progress.json")
        }
        self.assertEqual(after, host_files)
        for name in ("settings.json", "library.json", "progress.json"):
            path = data_root / name
            if path.exists():
                content = path.read_text(encoding="utf-8")
                self.assertNotIn(book_id, content)
                self.assertNotIn("Pride and Prejudice", content)
        self.assertNotEqual(window.settings.last_book, book_id)
        # ProgressStore.get() hands back a default Progress rather than None,
        # so assert against the host's persisted map without touching it.
        self.assertNotIn(book_id, window.progress.by_id)
        self.assertNotEqual(window.progress.last_book, book_id)
        self.assertTrue((plugin.data_dir / "shelf.json").exists())
        self.assertIn(str(plugin.data_dir), str(plugin.cache_store.cache_dir if hasattr(plugin.cache_store, "cache_dir") else plugin.data_dir))

        # Shelf "continue reading" restores the saved chapter (III) from the plugin store.
        dialog2 = self._open_dialog(window)
        self.assertEqual(dialog2.shelf_list.count(), 1)
        shelf_text = dialog2.shelf_list.item(0).text()
        self.assertIn("Pride and Prejudice", shelf_text)
        self.assertIn("最近阅读：", shelf_text)
        self.assertRegex(shelf_text, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")
        self.assertIn("共 1 本", dialog2.shelf_summary_label.text())
        dialog2.tabs.setCurrentIndex(1)
        self._app.processEvents()
        self.assertTrue(dialog2.shelf_continue_btn.isEnabled())
        self.assertTrue(dialog2.shelf_remove_btn.isEnabled())
        # Double-clicking a shelf row is the quick path to continue reading.
        dialog2.shelf_list.itemDoubleClicked.emit(dialog2.shelf_list.item(0))
        self._wait(
            lambda: dialog2._closed
            and window.book is not None
            and window.book is not book
            and window.chapter_index == 2
            and "Not all that Mrs. Bennet" in window.reader.toPlainText(),
            timeout=10.0,
            msg="shelf continue reading at saved chapter",
        )
        self.assertFalse(dialog2.isVisible())
        self.assertIsNone(plugin._dialog)
        self.assertEqual(window.book.id, book_id)

        # History tab and management.
        dialog3 = self._open_dialog(window)
        dialog3.tabs.setCurrentIndex(2)
        self._app.processEvents()
        self.assertEqual(dialog3.history_list.count(), 1)
        history_text = dialog3.history_list.item(0).text()
        self.assertIn("Pride and Prejudice", history_text)
        self.assertIn("第 3 章", history_text)
        self.assertIn("阅读于：", history_text)
        self.assertRegex(history_text, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")
        self.assertTrue(dialog3.history_continue_btn.isEnabled())
        self.assertTrue(dialog3.history_remove_btn.isEnabled())
        self.assertEqual(dialog3.history_add_shelf_btn.text(), "已在书架")
        self.assertFalse(dialog3.history_add_shelf_btn.isEnabled())
        dialog3.history_remove_btn.click()
        self._app.processEvents()
        self.assertEqual(dialog3.history_list.count(), 0)
        self.assertIn("已删除阅读记录", dialog3.history_status_label.text())
        self.assertEqual(plugin.shelf_store.list_history_entries(), [])
        self.assertTrue(plugin.shelf_store.is_in_shelf(book_id))

        # Shelf tab remove.
        dialog3.tabs.setCurrentIndex(1)
        self._app.processEvents()
        self.assertEqual(dialog3.shelf_list.count(), 1)
        self.assertTrue(dialog3.shelf_remove_btn.isEnabled())
        dialog3.shelf_remove_btn.click()
        self._app.processEvents()
        self.assertEqual(dialog3.shelf_list.count(), 0)
        self.assertIn("已移出书架", dialog3.shelf_status_label.text())
        self.assertFalse(plugin.shelf_store.is_in_shelf(book_id))
        self.assertEqual(dialog3.shelf_summary_label.text().count("共 0 本"), 1)
        # A closed dialog without pending work can be dismissed cleanly.
        dialog3.close_btn.click()
        self._app.processEvents()
        self.assertTrue(dialog3._closed)
        self.assertIsNone(plugin._dialog)

    # ------------------------------------------------ channel management
    def test_channel_tab_lists_builtin_channels_and_manages_config_and_state(self) -> None:
        window, manager, plugin = self._create_host(configure=False)
        dialog = self._open_dialog(window)
        dialog.tabs.setCurrentIndex(3)
        self._app.processEvents()

        self.assertEqual(len(dialog._channel_infos), 4)
        ids = {str(info.get("id") or "") for info in dialog._channel_infos}
        self.assertEqual(ids, {"gutendex", "custom_json", "qidian", "legado"})
        self.assertIn("qidian", ids)
        channel_manager = plugin.channel_manager

        # Qidian is a compliance placeholder: unavailable, clearly explained, not enable-able.
        self._click_channel(dialog, "qidian")
        qidian = channel_manager.get_channel("qidian")
        self.assertFalse(qidian.manifest.available)
        self.assertTrue(qidian.manifest.capabilities.get("requires_auth"))
        self.assertFalse(dialog.channel_enable_btn.isEnabled())
        self.assertFalse(dialog.channel_disable_btn.isEnabled())
        self.assertIn("起点", dialog.channel_name_label.text())
        self.assertIn("占位", dialog.channel_name_label.text())
        self.assertIn("状态：不可用", dialog.channel_meta_label.text())
        self.assertTrue(dialog.channel_compliance_label.isVisible())
        self.assertIn("待官方合规接入", dialog.channel_compliance_label.text())
        self.assertIn("不绕过登录", dialog.channel_compliance_label.text())
        self.assertIn("需要登录：是", dialog.channel_caps_label.text())
        qidian_row = next(
            i for i, info in enumerate(dialog._channel_infos) if info.get("id") == "qidian"
        )
        self.assertIn("不可用", dialog.channel_list.item(qidian_row).text())
        self.assertNotIn("异常", dialog.channel_list.item(qidian_row).text())
        initial_rows = {
            str(info.get("id")): dialog.channel_list.item(i).text()
            for i, info in enumerate(dialog._channel_infos)
        }
        # Gutendex ships with a default public base_url, so it is configured
        # but parked until the user enables it. custom_json has no base_url yet.
        self.assertIn("未启用", initial_rows["gutendex"])
        self.assertIn("未配置", initial_rows["custom_json"])

        # Secret-looking schema fields are masked even without secret=True.
        dialog._rebuild_channel_form(
            {
                "config_schema": {
                    "base_url": {"type": "text", "label": "API 地址"},
                    "api_token": {"type": "text", "label": "访问令牌"},
                    "password": {"type": "text", "secret": True, "label": "密码"},
                    "note": {"type": "text", "label": "备注"},
                },
                "config": {
                    "base_url": "https://secret.example.invalid",
                    "api_token": "******",
                    "password": "",
                    "note": "plain",
                },
            }
        )
        self.assertEqual(
            dialog._channel_fields["api_token"][1].echoMode(), QLineEdit.Password
        )
        self.assertEqual(
            dialog._channel_fields["password"][1].echoMode(), QLineEdit.Password
        )
        self.assertNotEqual(
            dialog._channel_fields["base_url"][1].echoMode(), QLineEdit.Password
        )
        self.assertNotEqual(
            dialog._channel_fields["note"][1].echoMode(), QLineEdit.Password
        )

        # Gutendex: save config through the real form widgets, then enable/check/disable.
        self._click_channel(dialog, "gutendex")
        self.assertTrue(dialog.channel_enable_btn.isEnabled())
        self.assertFalse(dialog.channel_disable_btn.isEnabled())
        self.assertTrue(dialog.channel_check_btn.isEnabled())
        self.assertTrue(dialog.channel_save_btn.isEnabled())
        self.assertIn("base_url", dialog._channel_fields)
        kind, edit = dialog._channel_fields["base_url"]
        self.assertEqual(kind, "text")
        self.assertIsInstance(edit, QLineEdit)
        edit.setText(self.server.base_url + "/")
        dialog.channel_save_btn.click()
        self._wait(
            lambda: dialog.channel_status_label.text() == "渠道配置已保存。",
            msg="channel config saved",
        )
        info = channel_manager.get_channel("gutendex")
        self.assertEqual(info.config["base_url"], self.server.base_url)
        self.assertFalse(info.enabled)

        dialog.channel_enable_btn.click()
        self._wait(
            lambda: dialog.channel_status_label.text() == "渠道已启用。",
            msg="channel enabled",
        )
        self.assertTrue(plugin.channel_manager.is_enabled("gutendex"))
        current = next(i for i in dialog._channel_infos if i.get("id") == "gutendex")
        self.assertTrue(current.get("enabled"))
        self.assertTrue(dialog.channel_disable_btn.isEnabled())
        self.assertFalse(dialog.channel_enable_btn.isEnabled())
        row = dialog.channel_list.currentRow()
        self.assertIn("可用", dialog.channel_list.item(row).text())
        self.assertNotIn("不可用", dialog.channel_list.item(row).text())
        self.assertIn("状态：可用", dialog.channel_meta_label.text())

        dialog.channel_check_btn.click()
        self._wait(
            lambda: dialog.channel_status_label.text().startswith("渠道状态检测正常"),
            msg="channel check",
        )
        self.assertIn("最近自检：正常", dialog.channel_health_label.text())

        dialog.channel_disable_btn.click()
        self._wait(
            lambda: dialog.channel_status_label.text() == "渠道已禁用。",
            msg="channel disabled",
        )
        self.assertFalse(plugin.channel_manager.is_enabled("gutendex"))
        self.assertTrue(dialog.channel_enable_btn.isEnabled())
        self.assertFalse(dialog.channel_disable_btn.isEnabled())
        row = next(
            i for i, info in enumerate(dialog._channel_infos) if info.get("id") == "gutendex"
        )
        self.assertIn("未启用", dialog.channel_list.item(row).text())

        # Custom JSON channel exposes its editable base_url and persists it.
        self._click_channel(dialog, "custom_json")
        self.assertIn("base_url", dialog._channel_fields)
        kind, custom_edit = dialog._channel_fields["base_url"]
        self.assertEqual(kind, "text")
        custom_edit.setText("https://custom.example.invalid/api")
        dialog.channel_save_btn.click()
        self._wait(
            lambda: dialog.channel_status_label.text() == "渠道配置已保存。",
            msg="custom_json config saved",
        )
        custom = channel_manager.get_channel("custom_json")
        self.assertEqual(custom.config["base_url"], "https://custom.example.invalid/api")
        self.assertFalse(custom.enabled)

        # A failed enable surfaces the channel's diagnostic without crashing the UI.
        self._click_channel(dialog, "gutendex")
        _kind, invalid_edit = dialog._channel_fields["base_url"]
        invalid_edit.setText("not a url")
        dialog.channel_save_btn.click()
        self._wait(
            lambda: dialog.channel_status_label.text().startswith("保存配置失败："),
            msg="invalid config error surfaced",
        )
        self.assertIn("保存配置失败", dialog.channel_status_label.text())
        self.assertIn("URL", dialog.channel_status_label.text())
        # Restore a valid config so the channel is usable again.
        _kind, restore_edit = dialog._channel_fields["base_url"]
        restore_edit.setText(self.server.base_url)
        dialog.channel_save_btn.click()
        self._wait(
            lambda: dialog.channel_status_label.text() == "渠道配置已保存。",
            msg="valid config restored",
        )
        self.assertFalse(plugin.channel_manager.is_enabled("gutendex"))
        dialog.close_btn.click()
        self._app.processEvents()
        self.assertTrue(dialog._closed)

    # --------------------------------------- search options / partial errors
    def test_search_mode_channel_filter_and_partial_error_hint(self) -> None:
        self.server.delays.clear()
        window, manager, plugin = self._create_host()
        dialog = self._open_dialog(window)

        # Selecting one specific channel narrows the filter to exactly that id.
        self.assertEqual(dialog._checked_search_channel_ids(), ["gutendex"])
        dialog.search_channel_combo.setCurrentIndex(1)
        self._app.processEvents()
        self.assertEqual(dialog.search_channel_combo.currentData(), "gutendex")
        self.assertEqual(dialog._checked_search_channel_ids(), ["gutendex"])

        calls: list[tuple[str, dict]] = []
        original_search = plugin.search_books

        def spy(query: str, **kwargs):
            calls.append((query, dict(kwargs)))
            return original_search(query, **kwargs)

        plugin.search_books = spy  # type: ignore[method-assign]
        try:
            # 按作者检索会携带 by="author" 走渠道（Gutendex 使用 author: 前缀）。
            dialog.search_mode_combo.setCurrentIndex(1)
            dialog.search_input.setText("Jane Austen")
            dialog.search_btn.click()
            self._wait(
                lambda: len(calls) == 1
                and dialog._detail_loaded
                and dialog.search_results.count() == 1
                and not dialog._tasks
                and not dialog._threads,
                msg="author search finished with one result",
            )
            self.assertIn("找到 1 本", dialog.search_status_label.text())
            self.assertEqual(calls[0][0], "Jane Austen")
            self.assertEqual(calls[0][1].get("by"), "author")
            self.assertEqual(calls[0][1].get("channel_ids"), ["gutendex"])
            self.assertTrue(window.isVisible())

            # A partial channel failure does not block successful results, but is
            # surfaced as a non-modal inline hint on the result status label.
            infos = dialog._channel_info_map()
            degraded = dict(infos["gutendex"])
            degraded["last_error"] = "第二个镜像请求超时"
            dialog._channel_info_map = lambda: {"gutendex": degraded}  # type: ignore[method-assign]
            dialog.search_mode_combo.setCurrentIndex(0)
            dialog.search_input.setText("Pride")
            dialog.search_btn.click()
            self._wait(
                lambda: len(calls) == 2
                and dialog.search_results.count() == 1
                and not dialog._tasks
                and not dialog._threads,
                msg="search with partial error hint",
            )
            status_text = dialog.search_status_label.text()
            self.assertEqual(dialog.search_results.count(), 1)
            self.assertIn("找到 1 本", status_text)
            self.assertIn("部分渠道可能出错", status_text)
            self.assertIn("Gutendex", status_text)
            self.assertIn("第二个镜像请求超时", status_text)
            self.assertEqual(calls[-1][1].get("by"), "title")
            self.assertEqual(calls[-1][1].get("channel_ids"), ["gutendex"])
            self.assertTrue(dialog.search_results.item(0).toolTip())
        finally:
            plugin.search_books = original_search  # type: ignore[method-assign]
            dialog.close_btn.click()
            self._app.processEvents()

    # ------------------------------------------------- exception safety
    def test_search_without_query_or_enabled_channel_is_reported_and_never_crashes(self) -> None:
        window, manager, plugin = self._create_host(configure=False)
        dialog = self._open_dialog(window)
        # No channel is enabled yet: no search checkboxes and search disabled.
        self.assertEqual(dialog._search_checkboxes, {})
        self.assertEqual(dialog.search_channel_combo.count(), 1)
        self.assertFalse(dialog.search_channel_combo.isEnabled())
        self.assertFalse(dialog.search_btn.isEnabled())
        dialog.search_input.setText("Pride")
        dialog._on_search_requested()
        self._app.processEvents()
        self.assertIn("暂无已启用的可用在线渠道", dialog.search_status_label.text())
        self.assertEqual(dialog.search_results.count(), 0)
        self.assertTrue(window.isVisible())
        dialog.close()
        self._app.processEvents()

    # -------------------------------------------- cancellation / late data
    def test_disable_plugin_during_pending_search_discards_late_result_and_cleans_threads(self) -> None:
        window, manager, plugin = self._create_host()
        dialog = self._open_dialog(window)
        self.server.delays["/books"] = 0.9
        dialog.search_input.setText("Slow")
        dialog.search_btn.click()
        self._wait(
            lambda: any(path == "/books" for path, _query in self.server.requests),
            timeout=3.0,
            msg="slow search request in flight",
        )
        self.assertEqual(dialog.search_results.count(), 0)
        self.assertFalse(dialog.search_btn.isEnabled())

        # Disable plugin while the worker is blocked in the mock HTTP server.
        record = manager.disable_plugin(PLUGIN_ID)
        self._app.processEvents()
        self.assertEqual(record.status, "disabled")
        self.assertTrue(dialog._closed)
        self.assertFalse(dialog.isVisible())
        self.assertIsNone(plugin._dialog)
        self.assertEqual(dialog._tasks, {})
        self.assertEqual(dialog._latest, {})
        self.assertEqual(dialog._threads, {})
        self.assertTrue(window.isVisible())
        self.assertNotIn(ENTRY, window._plugin_entries)

        # Wait for the orphan worker to finish; its queued result must not reach the closed UI.
        self._drain_orphans(timeout=8.0)
        self._app.processEvents()
        self.assertEqual(dialog.search_results.count(), 0)
        self.assertEqual(dialog._search_results, [])
        self.assertNotIn("找到", dialog.search_status_label.text())
        self.assertTrue(dialog._closed)
        self.assertIs(manager.get_record(PLUGIN_ID).instance, plugin)

        # Re-enabling after the cancelled task starts cleanly with a fresh dialog.
        self.server.delays.clear()
        record = manager.enable_plugin(PLUGIN_ID)
        self._app.processEvents()
        self.assertEqual(record.status, "enabled")
        fresh = self._open_dialog(window)
        self.assertIsNot(fresh, dialog)
        self.assertTrue(fresh.isVisible())
        self.assertTrue(fresh.search_btn.isEnabled())
        fresh.close_btn.click()
        self._app.processEvents()
        self.assertTrue(fresh._closed)

    def test_local_books_appear_on_shelf_isolated_from_online_store(self) -> None:
        window, _manager, plugin = self._create_host()
        with tempfile.TemporaryDirectory() as tmp:
            local_file = Path(tmp) / "external_novel.txt"
            local_file.write_text("第一章 开端\n\n这是外部导入的本地小说内容。\n", encoding="utf-8")

            dialog = self._open_dialog(window)
            try:
                self.assertEqual(dialog.shelf_list.count(), 0)
                self.assertTrue(dialog.add_local_book(str(local_file)))
                self.assertEqual(dialog.shelf_list.count(), 1)
                row_text = dialog.shelf_list.item(0).text()
                self.assertIn("[本地]", row_text)
                self.assertIn("external_novel", row_text)
                self.assertIn("本地 1 本", dialog.shelf_summary_label.text())

                # Online shelf_store must NOT contain the local book.
                self.assertEqual(plugin.shelf_store.list_shelf_entries(), [])

                # Filter modes work.
                online_idx = dialog.shelf_filter_combo.findData("online")
                local_idx = dialog.shelf_filter_combo.findData("local")
                all_idx = dialog.shelf_filter_combo.findData("all")
                dialog.shelf_filter_combo.setCurrentIndex(online_idx)
                self._app.processEvents()
                self.assertEqual(dialog.shelf_list.count(), 0)
                dialog.shelf_filter_combo.setCurrentIndex(local_idx)
                self._app.processEvents()
                self.assertEqual(dialog.shelf_list.count(), 1)
                dialog.shelf_filter_combo.setCurrentIndex(all_idx)
                self._app.processEvents()
                self.assertEqual(dialog.shelf_list.count(), 1)

                # Removing a local book drops only the index record, never the file on disk.
                dialog.shelf_list.setCurrentRow(0)
                dialog.shelf_remove_btn.click()
                self._app.processEvents()
                self.assertEqual(dialog.shelf_list.count(), 0)
                self.assertEqual(window.library.books, [])
                self.assertTrue(local_file.is_file())
            finally:
                dialog.close()
                self._app.processEvents()


if __name__ == "__main__":
    unittest.main()
