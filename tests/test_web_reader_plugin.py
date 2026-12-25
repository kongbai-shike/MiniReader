"""Tests for the built-in ``web_reader`` (摸鱼网页小窗) plugin.

The pure-Python part can run headless without any Qt binding.  The integration
part uses the real MiniWindow host plus a local HTTP server and an offscreen
QtWebEngine view; set ``QT_QPA_PLATFORM=offscreen`` (the module also defaults
it for convenience) and pass ``QTWEBENGINE_CHROMIUM_FLAGS='--disable-gpu
--no-sandbox'`` when running on a machine without a usable GPU.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

# These must be in place before QtWebEngine initialises its Chromium process.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu --no-sandbox")
os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")

from minireader.app_paths import user_data_dir
from minireader.plugins import (
    PluginManager,
    PluginStateStore,
    STATUS_DISABLED,
    STATUS_DISCOVERED,
    STATUS_ENABLED,
    STATUS_ERROR,
    STATUS_LOADED,
    load_manifest,
)
from minireader.plugins.builtin import web_reader as web_reader_pkg
from minireader.plugins.builtin.web_reader import plugin as web_reader_plugin
from minireader.plugins.builtin.web_reader import storage as web_reader_storage

ROOT = Path(__file__).resolve().parents[1]
BUILTIN_DIR = ROOT / "minireader" / "plugins" / "builtin"
WEB_READER_DIR = BUILTIN_DIR / "web_reader"
PLUGIN_ID = "web_reader"
ENTRY_ID = "web_reader_open"

_ENV_KEYS = ("APPDATA", "HOME", "USERPROFILE", "XDG_CONFIG_HOME")


def _save_env() -> dict[str, str | None]:
    return {key: os.environ.get(key) for key in _ENV_KEYS}


def _restore_env(saved: dict[str, str | None]) -> None:
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _make_manager(state_path: Path, user_dir: Path) -> PluginManager:
    return PluginManager(
        builtin_dir=BUILTIN_DIR,
        user_dir=user_dir,
        app_version="1.0.1",
        state_store=PluginStateStore(state_path),
    )


class WebReaderManifestAndPureLogicTests(unittest.TestCase):
    """Manifest, URL policy, configuration and lifecycle - no Qt widgets."""

    def setUp(self) -> None:
        self._saved_env = _save_env()
        self.addCleanup(_restore_env, self._saved_env)
        self.root = Path(tempfile.mkdtemp(prefix="mr-web-reader-pure-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        os.environ["APPDATA"] = str(self.root)
        os.environ["HOME"] = str(self.root)
        os.environ["USERPROFILE"] = str(self.root)
        self.user_dir = self.root / "user_plugins"
        self.user_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = user_data_dir() / "plugins_state.json"

    def test_manifest_is_loaded_and_required_fields_are_valid(self) -> None:
        manifest = load_manifest(WEB_READER_DIR)
        self.assertEqual(manifest.id, "web_reader")
        self.assertEqual(manifest.name, "摸鱼网页小窗")
        self.assertEqual(manifest.version, "1.0.0")
        self.assertEqual(manifest.author, "MiniReader")
        self.assertEqual(manifest.min_app_version, "1.0.1")
        self.assertEqual(manifest.entry, "plugin:create_plugin")
        self.assertIsInstance(manifest.capabilities, tuple)
        self.assertIn("web_reader", manifest.capabilities)
        self.assertIn("tool_panel", manifest.capabilities)
        self.assertIsInstance(manifest.settings_schema, dict)
        self.assertTrue(manifest.description)
        self.assertTrue(web_reader_pkg.__doc__)

    def test_package_has_no_qt_or_host_ui_imports(self) -> None:
        """The plugin package stays importable in a plain Python environment."""
        forbidden_roots = {
            "PySide6",
            "PyQt5",
            "PyQt6",
            "PySide2",
            "PySide",
            "minireader.qt",
            "minireader.ui",
        }
        offenders: list[str] = []
        ui_dir = WEB_READER_DIR / "ui"
        checked = 0
        for path in sorted(WEB_READER_DIR.rglob("*.py")):
            # Only modules below the on-demand UI package may import Qt or
            # host UI.  Keep checking every shell/storage/init module.
            if ui_dir in path.parents:
                continue
            checked += 1
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                modules: list[str] = []
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                    if node.module is None or node.module == "minireader":
                        modules.extend(f"{node.module or ''}.{alias.name}".strip(".") for alias in node.names)
                for module in modules:
                    if any(module == root or module.startswith(root + ".") for root in forbidden_roots):
                        offenders.append(f"{path.relative_to(WEB_READER_DIR)}:{node.lineno}: {module}")
        self.assertEqual(offenders, [], "web_reader package must not import Qt/UI modules")
        self.assertGreaterEqual(checked, 3)
        self.assertTrue((ui_dir / "web_reader_dialog.py").is_file())

        def imported_modules(path: Path) -> list[str]:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            modules: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    modules.append(node.module or "")
                    if node.module is None:
                        modules.extend(alias.name for alias in node.names)
            return modules

        package_imports = imported_modules(WEB_READER_DIR / "__init__.py")
        ui_imports = [
            name for name in package_imports
            if name == "ui" or name.endswith(".ui") or ".ui." in name
        ]
        self.assertEqual(ui_imports, [], "web_reader top-level init must stay lazy about ui/")
        ui_init = ui_dir / "__init__.py"
        self.assertTrue(ui_init.is_file())
        self.assertEqual(imported_modules(ui_init), [], "web_reader/ui/__init__.py must stay import-free")
        self.assertEqual(web_reader_plugin.PLUGIN_ID, PLUGIN_ID)

    def test_web_url_validation_and_normalisation(self) -> None:
        valid = {
            "www.qidian.com": "https://www.qidian.com",
            "example.com/a?x=1#frag": "https://example.com/a?x=1#frag",
            "HTTP://Example.COM/Book?x=1": "http://Example.COM/Book?x=1",
            "http://127.0.0.1:8080/book": "http://127.0.0.1:8080/book",
            "localhost:8000/book": "https://localhost:8000/book",
            "http://[::1]:8000/read": "http://[::1]:8000/read",
            "  https://weread.qq.com/web/  ": "https://weread.qq.com/web/",
        }
        for raw, expected in valid.items():
            with self.subTest(raw=raw):
                self.assertEqual(web_reader_storage.normalize_web_url(raw), expected)
                self.assertTrue(web_reader_storage.is_web_url(raw))

        invalid: list[object] = [
            "",
            "   ",
            None,
            123,
            "javascript:alert(1)",
            "JavaScript:alert(1)",
            "data:text/html,<h1>x</h1>",
            "file:///C:/Windows/win.ini",
            "ftp://example.com/a",
            "about:blank",
            "mailto:someone@example.com",
            "https://user:password@example.com/book",
            "https://example.com/a b",
            "https://example.com/a\nb",
            "https://example.com\\@evil.example/",
            "https://bad host.example/book",
            "http://example.com:99999/book",
            "http://example.com:0/book",
            "https://example.com/" + "a" * 5000,
        ]
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises((ValueError, TypeError)):
                    web_reader_storage.normalize_web_url(raw)
                self.assertFalse(web_reader_storage.is_web_url(raw))

    def test_default_config_and_sanitisation_are_defensive(self) -> None:
        defaults = web_reader_storage.default_config()
        bookmarks = defaults["bookmarks"]
        self.assertEqual(len(bookmarks), 4)
        self.assertEqual(
            [item["url"] for item in bookmarks],
            [
                "https://www.qidian.com",
                "https://weread.qq.com",
                "https://www.jjwxc.net",
                "https://fanqienovel.com",
            ],
        )
        self.assertEqual([item["title"] for item in bookmarks], ["起点中文网", "微信读书", "晋江文学城", "番茄小说"])
        # Mutating one returned copy must not affect another.
        bookmarks[0]["url"] = "https://mutated.example"
        self.assertEqual(
            web_reader_storage.default_bookmarks()[0]["url"], "https://www.qidian.com"
        )

        sanitized = web_reader_storage.sanitize_config(
            {
                "opacity": 5,
                "always_on_top": "yes",
                "compact_mode": True,
                "window_size": [10, 99999],
                "bookmarks": [
                    "not-a-dict",
                    {"title": " 自定义\x00 ", "url": "Example.com/custom"},
                    {"title": "重复项", "url": "https://Example.com/custom"},
                    {"url": "javascript:alert(1)"},
                    {"title": "", "url": "www.example.org"},
                ],
                "last_url": "file:///C:/Windows/win.ini",
            }
        )
        self.assertEqual(sanitized["opacity"], 1.0)
        self.assertIs(sanitized["always_on_top"], True)  # non-bool falls back to default
        self.assertIs(sanitized["compact_mode"], True)
        self.assertEqual(sanitized["window_size"], [560, 4096])
        self.assertEqual(
            sanitized["bookmarks"],
            [
                {"title": "自定义", "url": "https://Example.com/custom"},
                {"title": "example.org", "url": "https://www.example.org"},
            ],
        )
        self.assertEqual(sanitized["last_url"], "")

        clamped_low = web_reader_storage.sanitize_config({"opacity": -2, "bookmarks": []})
        self.assertEqual(clamped_low["opacity"], 0.2)
        self.assertEqual(clamped_low["bookmarks"], [])
        self.assertEqual(
            web_reader_storage.sanitize_config({"opacity": float("nan")})["opacity"], 0.95
        )
        self.assertEqual(
            web_reader_storage.sanitize_config({"opacity": True})["opacity"], 0.95
        )
        self.assertEqual(
            web_reader_storage.sanitize_config({"window_size": [True, 500]})["window_size"],
            [860, 640],
        )
        self.assertEqual(
            web_reader_storage.sanitize_config({"opacity": "0.456"})["opacity"], 0.46
        )

    def test_plugin_lifecycle_and_persistent_user_data_through_manager(self) -> None:
        manager = _make_manager(self.state_path, self.user_dir)
        records = manager.discover()
        record = manager.get_record(PLUGIN_ID)
        self.assertIsNotNone(record)
        self.assertIn(record, records)
        self.assertEqual(record.source, "builtin")
        self.assertEqual(record.status, STATUS_DISCOVERED)
        self.assertEqual(record.error, "")

        loaded = manager.load_plugin(PLUGIN_ID)
        self.assertEqual(loaded.status, STATUS_LOADED, loaded.error)
        self.assertIn(PLUGIN_ID, manager.records)
        plugin = loaded.instance
        # The manager imports each plugin under an isolated module name, so
        # compare the public surface rather than class identity.
        self.assertEqual(type(plugin).__name__, "WebReaderPlugin")
        for method in (
            "on_load", "on_enable", "on_disable", "on_unload",
            "add_bookmark", "remove_bookmark", "is_bookmarked",
            "set_last_url", "set_opacity", "set_always_on_top",
            "set_compact_mode", "set_window_size", "get_status",
        ):
            self.assertTrue(callable(getattr(plugin, method, None)), method)

        enabled = manager.enable_plugin(PLUGIN_ID)
        self.assertEqual(enabled.status, STATUS_ENABLED, enabled.error)
        specs = manager.get_entries()
        self.assertEqual([spec.entry_id for spec in specs], [ENTRY_ID])
        self.assertEqual(specs[0].label, "摸鱼网页小窗")
        self.assertEqual(specs[0].plugin_id, PLUGIN_ID)
        self.assertEqual(len(plugin.bookmarks), 4)

        self.assertTrue(plugin.add_bookmark("测试站点", "example.com/read?from=test"))
        self.assertTrue(plugin.is_bookmarked("https://example.com/read?from=test"))
        self.assertTrue(plugin.add_bookmark("改名后的站点", "https://example.com/read?from=test"))
        self.assertEqual(
            [item["title"] for item in plugin.bookmarks if item["url"].endswith("from=test")],
            ["改名后的站点"],
        )
        self.assertFalse(plugin.add_bookmark("bad", "javascript:alert(1)"))
        self.assertFalse(plugin.remove_bookmark("https://example.com/not-there"))
        self.assertTrue(plugin.set_last_url("example.com/read?from=test"))
        self.assertTrue(plugin.set_opacity(0.444))
        self.assertEqual(plugin.opacity, 0.44)
        self.assertTrue(plugin.set_always_on_top(False))
        self.assertTrue(plugin.set_compact_mode(True))
        self.assertTrue(plugin.set_window_size(1000, 700))
        self.assertEqual(plugin.window_size, (1000, 700))

        # Everything lives in plugin-owned files under user_data_dir, never in
        # the host's settings.json / library.json / progress.json.
        data_dir = user_data_dir() / "plugin_data" / PLUGIN_ID
        self.assertEqual(Path(plugin.data_dir), data_dir)
        config_path = data_dir / "config.json"
        self.assertTrue(config_path.is_file())
        stored = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["last_url"], "https://example.com/read?from=test")
        self.assertAlmostEqual(stored["opacity"], 0.44)
        self.assertIs(stored["always_on_top"], False)
        self.assertIs(stored["compact_mode"], True)
        self.assertEqual(stored["window_size"], [1000, 700])
        self.assertIn(
            {"title": "改名后的站点", "url": "https://example.com/read?from=test"},
            stored["bookmarks"],
        )
        self.assertTrue(self.state_path.is_file())
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertIs(state["plugins"][PLUGIN_ID]["enabled"], True)
        for untouched in ("settings.json", "library.json", "progress.json"):
            self.assertFalse((user_data_dir() / untouched).exists())
        self.assertNotIn("bookmarks", self.state_path.read_text(encoding="utf-8"))

        status = plugin.get_status()
        self.assertEqual(status["plugin_id"], PLUGIN_ID)
        self.assertEqual(status["bookmarks"], 5)
        self.assertEqual(status["mode"], "embedded_official_browser_shell")
        self.assertIs(status["compact_mode"], True)

        disabled = manager.disable_plugin(PLUGIN_ID)
        self.assertEqual(disabled.status, STATUS_DISABLED, disabled.error)
        self.assertEqual(manager.get_entries(), [])
        unloaded = manager.unload_plugin(PLUGIN_ID)
        self.assertEqual(unloaded.status, STATUS_DISCOVERED)

        # A fresh load restores the per-plugin config from disk.
        reloaded = manager.load_plugin(PLUGIN_ID)
        self.assertEqual(reloaded.status, STATUS_LOADED, reloaded.error)
        second = reloaded.instance
        self.assertIsNot(second, plugin)
        self.assertEqual(second.last_url, "https://example.com/read?from=test")
        self.assertAlmostEqual(second.opacity, 0.44)
        self.assertIs(second.always_on_top, False)
        self.assertIs(second.compact_mode, True)
        self.assertEqual(second.window_size, (1000, 700))
        self.assertEqual(len(second.bookmarks), 5)
        self.assertTrue(second.is_bookmarked("https://example.com/read?from=test"))
        self.assertEqual(
            manager.enable_plugin(PLUGIN_ID).status,
            STATUS_ENABLED,
        )

    def test_manager_reports_incompatible_app_version_as_plugin_error(self) -> None:
        old_manager = PluginManager(
            builtin_dir=BUILTIN_DIR,
            user_dir=self.user_dir,
            app_version="1.0.0",
            state_store=PluginStateStore(self.state_path),
        )
        old_manager.discover()
        record = old_manager.load_plugin(PLUGIN_ID)
        self.assertEqual(record.status, STATUS_ERROR)
        self.assertTrue(record.error)
        self.assertIn("version", record.error.lower())

    def test_invalid_plugin_id_and_bad_manifest_raise_manifest_error(self) -> None:
        from minireader.plugins.manifest import PluginManifestError

        temp_dir = self.root / "bad_manifest"
        temp_dir.mkdir()
        self.assertEqual(web_reader_storage.PLUGIN_ID, PLUGIN_ID)
        with self.assertRaises(PluginManifestError):
            load_manifest(temp_dir)
        (temp_dir / "plugin.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(PluginManifestError):
            load_manifest(temp_dir)
        (temp_dir / "plugin.json").write_text(
            json.dumps(
                {
                    "id": "../escape",
                    "name": "Bad",
                    "version": "1.0.0",
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(PluginManifestError):
            load_manifest(temp_dir)


class _BookHandler(BaseHTTPRequestHandler):
    """Tiny local official-page stand-in; no external network is touched."""

    pages = {
        "/book": (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>WebReader 测试书页</title></head><body>"
            "<h1 id='book-title'>测试书页</h1>"
            "<p id='marker'>BOOK_HOME_MARKER</p>"
            "<a id='next-link' href='/chapter/2'>下一章</a>"
            "<a id='new-tab-link' href='/chapter/3' target='_blank'>新窗口打开</a>"
            "<a id='mail-link' href='mailto:someone@example.com'>邮件</a>"
            "</body></html>"
        ),
        "/chapter/2": (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>WebReader 第二章</title></head><body>"
            "<p id='marker'>CHAPTER_TWO_MARKER</p></body></html>"
        ),
        "/chapter/3": (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>WebReader 新窗口章节</title></head><body>"
            "<p id='marker'>BLANK_TARGET_MARKER</p></body></html>"
        ),
    }

    def do_GET(self) -> None:  # noqa: N802 - stdlib callback name
        path = urlsplit(self.path).path
        body = self.pages.get(path)
        if body is None:
            self.send_response(404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        payload = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, _format: str, *args: object) -> None:  # noqa: A003
        return


class WebReaderOffscreenIntegrationTests(unittest.TestCase):
    """Real Qt host + real QtWebEngine against a local HTTP server."""

    @classmethod
    def setUpClass(cls) -> None:
        from minireader.qt import QApplication

        cls.app = QApplication.instance() or QApplication([])
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _BookHandler)
        cls.httpd.daemon_threads = True
        cls.http_thread = threading.Thread(
            target=cls.httpd.serve_forever,
            name="web-reader-test-http",
            daemon=True,
        )
        cls.http_thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        from minireader.plugins.builtin.web_reader.ui import web_reader_dialog as ui_module
        import minireader.ui.theme as theme_module
        import minireader.qt as host_qt

        cls.ui = ui_module
        cls.theme = theme_module
        cls.host_qt = host_qt

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        finally:
            cls.http_thread.join(timeout=5)

    def setUp(self) -> None:
        from minireader.plugins.builtin.web_reader.plugin import (
            ENGINE_UNAVAILABLE_MESSAGE,
            READY_MESSAGE,
        )
        from minireader.ui import theme

        self._saved_env = _save_env()
        self._old_theme = theme.CURRENT
        self.root = Path(tempfile.mkdtemp(prefix="mr-web-reader-ui-"))
        os.environ["APPDATA"] = str(self.root)
        os.environ["HOME"] = str(self.root)
        os.environ["USERPROFILE"] = str(self.root)
        self.user_dir = self.root / "user_plugins"
        self.user_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = user_data_dir() / "plugins_state.json"
        self.engine_unavailable_message = ENGINE_UNAVAILABLE_MESSAGE
        self.ready_message = READY_MESSAGE
        self.windows: list[object] = []
        self.dialogs: list[object] = []
        self.managers: list[PluginManager] = []

    def tearDown(self) -> None:
        for dialog in list(self.dialogs):
            try:
                dialog.close()
            except RuntimeError:
                pass
        self._pump(0.05)
        for window in list(self.windows):
            try:
                self._dispose_window(window)
            except RuntimeError:
                pass
        for manager in list(self.managers):
            try:
                record = manager.get_record(PLUGIN_ID)
                if record is not None and record.status in (STATUS_ENABLED, STATUS_LOADED):
                    manager.unload_plugin(PLUGIN_ID)
            except Exception:
                pass
        self._pump(0.1)
        try:
            self.theme.apply_theme(self._old_theme)
        except Exception:
            pass
        _restore_env(self._saved_env)
        shutil.rmtree(str(self.root), ignore_errors=True)

    # -- helpers -------------------------------------------------------------

    def _pump(self, seconds: float = 0.0) -> None:
        from minireader.qt import QtCore

        if seconds > 0:
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                self.app.processEvents()
                # deleteLater() from WebEngine teardown is a DeferredDelete
                # event. Flush it explicitly so the profile is destroyed only
                # after its pages (and never left to interpreter shutdown).
                QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
                time.sleep(0.01)
        else:
            self.app.processEvents()
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)

    def _wait_until(self, predicate, timeout: float = 25.0, message: str = "condition") -> None:
        deadline = time.monotonic() + timeout
        last_error = ""
        while time.monotonic() < deadline:
            self.app.processEvents()
            try:
                if predicate():
                    return
            except Exception as exc:  # pragma: no cover - diagnostic only
                last_error = repr(exc)
            time.sleep(0.02)
        self.fail(f"timed out after {timeout:.0f}s waiting for {message}; last error: {last_error}")

    def _make_host(self):
        from minireader.storage import Library, ProgressStore, Settings
        from minireader.ui.window import MiniWindow

        manager = _make_manager(self.state_path, self.user_dir)
        self.managers.append(manager)
        window = MiniWindow(
            Settings(wheel_animation_ms=0),
            ProgressStore.load(),
            Library.load(),
            plugin_manager=manager,
        )
        window._quit_on_close = False
        window.resize(480, 360)
        window.show()
        self._pump(0.05)
        self.windows.append(window)
        window.apply_theme("dark", persist=False)
        self._pump(0.02)
        return window, manager

    def _dispose_window(self, window) -> None:
        window._quit_on_close = False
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
        try:
            window.close()
        except RuntimeError:
            pass
        try:
            window.deleteLater()
        except RuntimeError:
            pass
        self._pump(0.03)
        if window in self.windows:
            self.windows.remove(window)

    def _enable_reader(self, manager: PluginManager):
        loaded = manager.load_plugin(PLUGIN_ID)
        self.assertEqual(loaded.status, STATUS_LOADED, loaded.error)
        enabled = manager.enable_plugin(PLUGIN_ID)
        self.assertEqual(enabled.status, STATUS_ENABLED, enabled.error)
        self.assertEqual(type(enabled.instance).__name__, "WebReaderPlugin")
        for method in ("add_bookmark", "is_bookmarked", "set_last_url", "get_status"):
            self.assertTrue(callable(getattr(enabled.instance, method, None)), method)
        return enabled.instance

    def _reader_entry_action(self, window):
        menu = window._build_plugins_menu()
        candidates = [
            action
            for action in menu.actions()
            if not action.isSeparator()
            and action.text() == web_reader_plugin.ENTRY_LABEL
            and action.isEnabled()
        ]
        self.assertEqual(
            [action.text() for action in candidates],
            [web_reader_plugin.ENTRY_LABEL],
            [action.text() for action in menu.actions()],
        )
        return candidates[0]

    def _read_body_text(self, dialog, expected_contains: str) -> str:
        result: dict[str, object] = {"value": None}

        def _callback(value: object) -> None:
            result["value"] = value

        dialog.view.page().runJavaScript(
            "document.body ? document.body.innerText : ''", _callback
        )
        self._wait_until(
            lambda: result["value"] is not None,
            timeout=10,
            message="JavaScript body text callback",
        )
        text = str(result["value"] or "")
        self.assertIn(expected_contains, text)
        return text

    def _click_element(self, dialog, element_id: str) -> None:
        node_literal = json.dumps(element_id)
        result: dict[str, object] = {"value": None}

        def _callback(value: object) -> None:
            result["value"] = value

        # Check existence first with a callback that does not navigate.
        dialog.view.page().runJavaScript(
            f"Boolean(document.getElementById({node_literal}))", _callback
        )
        self._wait_until(
            lambda: result["value"] is not None,
            timeout=10,
            message=f"JavaScript element lookup for {element_id}",
        )
        self.assertTrue(result["value"], f"could not click #{element_id}")
        # Triggering a target=_blank link navigates/tears down the current JS
        # context before Qt invokes a runJavaScript callback, so fire the click
        # without waiting for a callback; _wait_page verifies the effect.
        dialog.view.page().runJavaScript(
            f"document.getElementById({node_literal}).click()"
        )
        self._pump(0.05)

    def _wait_page(self, dialog, url: str) -> None:
        self._wait_until(
            lambda: dialog.current_url == url
            and dialog.status_text == self.ui.STATUS_READY,
            timeout=25,
            message=f"page {url} (current={dialog.current_url!r}, status={dialog.status_text!r})",
        )

    # -- tests ---------------------------------------------------------------

    def test_missing_webengine_shows_friendly_warning_without_error_state(self) -> None:
        window, manager = self._make_host()
        plugin = self._enable_reader(manager)
        self.assertEqual(manager.get_record(PLUGIN_ID).status, STATUS_ENABLED)
        action = self._reader_entry_action(window)

        scenarios = [
            ("loader returns None triple", mock.patch.object(
                self.host_qt, "load_qtwebengine", return_value=(None, None, None)
            )),
            ("loader raises ImportError", mock.patch.object(
                self.host_qt, "load_qtwebengine", side_effect=ImportError("QtWebEngine is absent")
            )),
        ]
        for label, patcher in scenarios:
            with self.subTest(label=label):
                window._last_plugin_message = ""
                with patcher:
                    action.trigger()
                    self._pump(0.05)
                self.assertIsNone(plugin._dialog)
                self.assertEqual(
                    window._last_plugin_message,
                    f"摸鱼网页小窗：{self.engine_unavailable_message}",
                )
                record = manager.get_record(PLUGIN_ID)
                self.assertEqual(record.status, STATUS_ENABLED)
                self.assertEqual(record.error, "")
                self.assertIn("QtWebEngine", web_reader_plugin.ENGINE_UNAVAILABLE_MESSAGE)
        self.assertEqual(manager.disable_plugin(PLUGIN_ID).status, STATUS_DISABLED)

    def test_embedded_browser_flow_theme_bookmarks_controls_and_cleanup(self) -> None:
        window, manager = self._make_host()
        plugin = self._enable_reader(manager)
        window._last_plugin_message = ""
        action = self._reader_entry_action(window)
        self.assertEqual(action.toolTip(), web_reader_plugin.ENTRY_TOOLTIP)
        action.trigger()
        self._pump(0.1)
        dialog = plugin._dialog
        self.assertIsNotNone(dialog)
        self.assertIsInstance(dialog, self.ui.WebReaderDialog)
        self.dialogs.append(dialog)
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.isModal())
        self.assertEqual(
            window._last_plugin_message, f"摸鱼网页小窗：{self.ready_message}"
        )
        # The narrow host status bar may elide the visible text, while the
        # full message remains available on the window for assistive/diagnostic
        # use; the status bar must nevertheless show something.
        self.assertTrue(window.status_label.text())
        self.assertIn("不抓取", dialog.hint_label.text())
        self.assertIn("不绕过", dialog.hint_label.text())
        self.assertIn("清除登录缓存", dialog.clear_data_button.text())

        # A private persistent profile rooted in this plugin's data directory.
        expected_profile_dir = (Path(plugin.data_dir) / "web_profile").resolve()
        self.assertEqual(plugin.data_dir, user_data_dir() / "plugin_data" / PLUGIN_ID)
        self.assertEqual(dialog.profile.storageName(), "minireader_web_reader")
        self.assertEqual(Path(dialog.profile.persistentStoragePath()).resolve(), expected_profile_dir)
        self.assertEqual(Path(dialog.profile.cachePath()).resolve(), expected_profile_dir)
        self.assertFalse(dialog.profile.isOffTheRecord())
        self.assertTrue(expected_profile_dir.is_dir())

        # The start page is an internal about:blank render, not a network fetch.
        self.assertEqual(dialog.current_url, "")
        self.assertIn("https://", dialog.address_edit.placeholderText())
        self.assertIn("官方", dialog.address_edit.placeholderText())

        # Open a local page through the address bar controls.
        book_url = self.base_url + "/book"
        dialog.address_edit.setText(book_url)
        dialog.go_button.click()
        self._wait_page(dialog, book_url)
        self.assertEqual(dialog.address_edit.text(), book_url)
        self._read_body_text(dialog, "BOOK_HOME_MARKER")
        self._wait_until(
            lambda: dialog.windowTitle() == "摸鱼网页小窗 · WebReader 测试书页",
            timeout=10,
            message="window title update",
        )
        self.assertEqual(plugin.last_url, book_url)

        # target=_blank must stay inside the same single dialog (no popups).
        dialog.view.page().runJavaScript("document.cookie = 'webreader_cookie=keep';")
        self._pump(0.1)
        blank_url = self.base_url + "/chapter/3"
        self._click_element(dialog, "new-tab-link")
        self._wait_page(dialog, blank_url)
        self.assertEqual(plugin._dialog, dialog)
        self._read_body_text(dialog, "BLANK_TARGET_MARKER")
        self.assertEqual(plugin.last_url, blank_url)

        # Back / forward / reload buttons drive the embedded page history.
        chapter_two_url = self.base_url + "/chapter/2"
        dialog.back_button.click()
        self._wait_page(dialog, book_url)
        self._read_body_text(dialog, "BOOK_HOME_MARKER")
        dialog.forward_button.click()
        self._wait_page(dialog, blank_url)
        self._read_body_text(dialog, "BLANK_TARGET_MARKER")
        dialog.refresh_button.click()
        self._wait_page(dialog, blank_url)
        self.assertEqual(dialog.current_url, blank_url)

        # Normal in-page navigation also stays in the same dialog.
        dialog.navigate(chapter_two_url)
        self._wait_page(dialog, chapter_two_url)
        self._read_body_text(dialog, "CHAPTER_TWO_MARKER")
        self.assertEqual(plugin.last_url, chapter_two_url)

        # Invalid / non-web schemes are rejected before reaching WebEngine.
        before_invalid = dialog.current_url
        dialog.address_edit.setText("javascript:alert(1)")
        dialog.go_button.click()
        self._pump(0.05)
        self.assertEqual(dialog.current_url, before_invalid)
        self.assertTrue(dialog.status_text.startswith("地址无效"))
        self.assertFalse(dialog.navigate("file:///C:/Windows/win.ini"))
        self.assertEqual(dialog.current_url, before_invalid)

        # Back to the target=_blank chapter for bookmark checks.
        dialog.navigate(blank_url)
        self._wait_page(dialog, blank_url)

        # A preset bookmark in the menu opens the corresponding page.
        dialog._rebuild_bookmark_menu()
        menu_actions = dialog.bookmark_menu.actions()
        preset_actions = [a for a in menu_actions if a.text() == "起点中文网 · https://www.qidian.com"]
        self.assertEqual(len(preset_actions), 1)
        self.assertEqual(preset_actions[0].data(), "https://www.qidian.com")

        # Bookmark the current page: plugin config, config.json and menu agree.
        before_count = len(plugin.bookmarks)
        dialog.add_current_bookmark()
        self.assertTrue(plugin.is_bookmarked(blank_url))
        self.assertEqual(len(plugin.bookmarks), before_count + 1)
        self.assertIn(
            {"title": "WebReader 新窗口章节", "url": blank_url}, plugin.bookmarks
        )
        dialog._rebuild_bookmark_menu()
        bookmark_labels = [a.text() for a in dialog.bookmark_menu.actions()]
        self.assertTrue(any(blank_url in label for label in bookmark_labels), bookmark_labels)
        add_actions = [a for a in dialog.bookmark_menu.actions() if a.text() == "添加当前页为书签"]
        remove_actions = [a for a in dialog.bookmark_menu.actions() if a.text() == "移除当前页书签"]
        self.assertFalse(add_actions[0].isEnabled())
        self.assertTrue(remove_actions[0].isEnabled())
        config_path = Path(plugin.data_dir) / "config.json"
        persisted = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertIn({"title": "WebReader 新窗口章节", "url": blank_url}, persisted["bookmarks"])

        # Live theme switching restyles the open dialog without reloading or
        # touching its navigation state; no hard-coded colours are involved.
        dark_css = dialog.styleSheet()
        self.assertIn(self.theme.PALETTE["panel"], dark_css)
        window.apply_theme("light", persist=False)
        self._pump(0.05)
        light_css = dialog.styleSheet()
        self.assertNotEqual(light_css, dark_css)
        self.assertIn(self.theme.PALETTE["panel"], light_css)
        self.assertEqual(dialog.current_url, blank_url)
        self.assertTrue(dialog.isVisible())
        window.apply_theme("dark", persist=False)
        self._pump(0.05)
        self.assertEqual(dialog.styleSheet(), dark_css)

        # Opacity: slider -> dialog -> plugin config -> config.json.
        dialog.opacity_slider.setValue(60)
        self._pump(0.05)
        self.assertAlmostEqual(dialog.opacity, 0.60)
        self.assertAlmostEqual(plugin.opacity, 0.60)
        self.assertAlmostEqual(dialog.windowOpacity(), 0.60, places=2)
        self.assertAlmostEqual(
            json.loads(config_path.read_text(encoding="utf-8"))["opacity"], 0.60
        )

        # Always-on-top toggle: flags follow and value is persisted.
        self.assertTrue(dialog.top_button.isChecked())
        self.assertTrue(dialog.always_on_top)
        dialog.top_button.click()
        self._pump(0.05)
        self.assertFalse(dialog.always_on_top)
        self.assertFalse(plugin.always_on_top)
        from minireader.qt import Qt

        self.assertFalse(bool(dialog.windowFlags() & Qt.WindowStaysOnTopHint))
        dialog.top_button.click()
        self._pump(0.05)
        self.assertTrue(dialog.always_on_top)
        self.assertTrue(plugin.always_on_top)
        self.assertTrue(bool(dialog.windowFlags() & Qt.WindowStaysOnTopHint))
        dialog.top_button.click()
        self._pump(0.05)
        self.assertFalse(dialog.always_on_top)
        self.assertFalse(plugin.always_on_top)

        # Compact / fish mode: panel swaps and size round-trips on restore.
        self.assertFalse(dialog.compact_mode)
        dialog.compact_button.click()
        self._pump(0.05)
        self.assertTrue(dialog.compact_mode)
        self.assertTrue(plugin.compact_mode)
        self.assertTrue(dialog.compact_panel.isVisible())
        self.assertFalse(dialog.main_panel.isVisible())
        self.assertLess(dialog.width(), 400)
        dialog.compact_restore_button.click()
        self._pump(0.05)
        self.assertFalse(dialog.compact_mode)
        self.assertFalse(plugin.compact_mode)
        self.assertTrue(dialog.main_panel.isVisible())
        self.assertFalse(dialog.compact_panel.isVisible())
        self.assertGreaterEqual(dialog.width(), self.ui.MIN_WIDTH)

        # Clearing browser data needs an explicit second confirmation and
        # never deletes bookmarks or host data.
        self.assertFalse(dialog.clear_browsing_data(confirm=True))
        self.assertEqual(dialog.clear_data_button.text(), "再次点击确认清除")
        self.assertTrue(dialog.clear_browsing_data(confirm=True))
        self.assertEqual(dialog.clear_data_button.text(), "清除登录缓存")
        self.assertIn("已清除", dialog.status_text)
        self.assertTrue(plugin.is_bookmarked(blank_url))
        self.assertEqual(len(plugin.bookmarks), before_count + 1)
        self.assertEqual(dialog.current_url, blank_url)

        # Disabling the plugin while the dialog is open closes and tears it
        # down, removes its host menu entry and also removes its theme hook.
        window._last_plugin_message = ""
        disabled = manager.disable_plugin(PLUGIN_ID)
        self.assertEqual(disabled.status, STATUS_DISABLED, disabled.error)
        self.assertTrue(dialog.is_closed)
        self.assertIsNone(plugin._dialog)
        self.assertNotIn((PLUGIN_ID, ENTRY_ID), window._plugin_entries)
        self.assertEqual(manager.get_entries(), [])
        window.apply_theme("light", persist=False)
        self._pump(0.05)
        window.apply_theme("dark", persist=False)

        # Unload + reload from disk restores the user's per-plugin settings.
        self.assertEqual(manager.unload_plugin(PLUGIN_ID).status, STATUS_DISCOVERED)
        plugin2 = self._enable_reader(manager)
        self.assertIsNot(plugin2, plugin)
        self.assertEqual(plugin2.last_url, blank_url)
        self.assertAlmostEqual(plugin2.opacity, 0.60)
        self.assertIs(plugin2.always_on_top, False)
        self.assertIs(plugin2.compact_mode, False)
        self.assertTrue(plugin2.is_bookmarked(blank_url))
        self.assertEqual(len(plugin2.bookmarks), before_count + 1)
        window._last_plugin_message = ""
        action2 = self._reader_entry_action(window)
        action2.trigger()
        self._pump(0.1)
        dialog2 = plugin2._dialog
        self.assertIsNotNone(dialog2)
        self.assertIsInstance(dialog2, self.ui.WebReaderDialog)
        self.dialogs.append(dialog2)
        self.assertIsNot(dialog2, dialog)
        self.assertTrue(dialog2.isVisible())
        self._wait_page(dialog2, blank_url)
        self.assertEqual(dialog2.address_edit.text(), blank_url)
        self.assertAlmostEqual(dialog2.opacity, 0.60)
        self.assertFalse(dialog2.always_on_top)
        self.assertEqual(
            Path(dialog2.profile.persistentStoragePath()).resolve(), expected_profile_dir
        )
        self._read_body_text(dialog2, "BLANK_TARGET_MARKER")

        # Normal close also tears down and clears the plugin's dialog handle.
        dialog2.close()
        self.assertTrue(dialog2.is_closed)
        self.assertTrue(dialog2.isHidden())
        self.assertIsNone(plugin2._dialog)
        self._pump(0.1)
        # The dialog schedules deferred deletion once WebEngine is released.
        self.assertIsNone(plugin2._dialog)

        # Host settings and the plugin state file stay separate.
        settings_path = user_data_dir() / "settings.json"
        if settings_path.exists():
            self.assertNotIn(blank_url, settings_path.read_text(encoding="utf-8"))
        self.assertIn("plugins", self.state_path.read_text(encoding="utf-8"))
        self.assertIn(PLUGIN_ID, self.state_path.read_text(encoding="utf-8"))
        self.assertTrue(config_path.is_file())
        self.assertEqual(manager.unload_plugin(PLUGIN_ID).status, STATUS_DISCOVERED)


if __name__ == "__main__":
    unittest.main()
