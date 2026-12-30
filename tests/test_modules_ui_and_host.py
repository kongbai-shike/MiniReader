"""Integration tests: module-center UI wired to the real installer and sidecar host.

The other module tests use fakes to stay fast and deterministic.  These tests
exercise the seams those fakes replace: the real module subprocess, Qt-queued
callbacks from its reader threads, HTTP index/ZIP installation, persisted module
files, and panel/dialog teardown.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from minireader import __version__  # noqa: E402
from minireader.app_paths import user_data_dir  # noqa: E402
from minireader.modules.installer import ModuleInstaller  # noqa: E402
from minireader.modules.sidecar import SidecarHost  # noqa: E402
from minireader.plugins.manager import PluginManager  # noqa: E402
from minireader.qt import QApplication, QEvent, QLabel  # noqa: E402
from minireader.storage import Library, ProgressStore, Settings  # noqa: E402
from minireader.ui import theme  # noqa: E402
from minireader.ui.modules_panel import ModulesPanelWidget  # noqa: E402
from minireader.ui.plugin_manager_dialog import PluginManagerDialog  # noqa: E402
from minireader.ui.window import MiniWindow  # noqa: E402

_APP = QApplication.instance() or QApplication([])

_MODULE_ID = "ui-host-demo"

# A deliberately tiny protocol peer: it registers a host-menu entry, emits one
# user-visible message, tracks the broadcasts it receives and serves a couple of
# module.* requests. Everything else exits on module.shutdown.
_FAKE_SIDECAR = """\
import json
import sys


def send(payload):
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\\n")
    sys.stdout.flush()


state = {"theme": None, "stealth": None, "opens": 0}

for raw in sys.stdin:
    try:
        message = json.loads(raw)
    except ValueError:
        continue
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}
    if method == "module.hello":
        send({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"protocol_version": 1, "id": "ui-host-demo", "name": "UI 测试模块"},
        })
        send({
            "jsonrpc": "2.0",
            "method": "host.register_entry",
            "params": {"entry_id": "demo-entry", "label": "演示入口", "tooltip": "模块菜单入口"},
        })
        send({
            "jsonrpc": "2.0",
            "id": 9001,
            "method": "host.show_message",
            "params": {"title": "模块", "message": "已就绪", "level": "info"},
        })
        send({"jsonrpc": "2.0", "method": "host.ready", "params": {}})
    elif method == "host.theme_changed":
        state["theme"] = params.get("theme")
    elif method == "host.set_stealth":
        state["stealth"] = bool(params.get("hidden"))
    elif method == "module.open_ui":
        state["opens"] += 1
        send({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "ok": True,
                "opens": state["opens"],
                "theme": state["theme"],
                "stealth": state["stealth"],
            },
        })
    elif method == "module.get_state":
        send({"jsonrpc": "2.0", "id": request_id, "result": dict(state)})
    elif method == "module.shutdown":
        send({"jsonrpc": "2.0", "id": request_id, "result": {"ok": True}})
        break
    elif method is not None and isinstance(request_id, int):
        send({
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": "unsupported"},
        })
"""


def _manifest(module_id: str = _MODULE_ID) -> dict:
    return {
        "schema_version": 1,
        "id": module_id,
        "name": "UI 测试模块",
        "version": "1.2.3",
        "min_app_version": "1.0.0",
        "protocol_version": 1,
        "kind": "sidecar",
        "entry": "sidecar.py",
        "standalone_args": ["--standalone"],
        "host_args": ["--host-ipc", "stdio"],
        "capabilities": ["ui"],
        "description": "用于宿主界面集成测试",
        "author": "tests",
    }


def _module_zip(root: Path, module_id: str = _MODULE_ID) -> tuple[Path, bytes, str]:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("module.json", json.dumps(_manifest(module_id), ensure_ascii=False))
        archive.writestr("sidecar.py", _FAKE_SIDECAR)
    data = buffer.getvalue()
    path = root / f"{module_id}.zip"
    path.write_bytes(data)
    return path, data, hashlib.sha256(data).hexdigest()


class _LoopbackServer:
    """Small HTTP fixture for the real installer; serves only the supplied map."""

    def __init__(self, routes: dict[str, bytes]) -> None:
        self.routes = dict(routes)
        self.requests: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.requests.append(self.path)
                payload = outer.routes.get(self.path)
                if payload is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="test-modules-ui-http",
            daemon=True,
        )

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)


class _ModulesUiIntegrationCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mr-modules-ui-host-"))
        self._old_appdata = os.environ.get("APPDATA")
        self._old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["APPDATA"] = str(self.tmp)
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp)
        self._old_theme = theme.CURRENT
        self._windows: list[MiniWindow] = []
        self._panels: list[ModulesPanelWidget] = []
        self._hosts: list[SidecarHost] = []

    def tearDown(self) -> None:
        for panel in self._panels:
            try:
                panel.shutdown_tasks()
                panel.close()
            except RuntimeError:
                pass
        for host in self._hosts:
            try:
                host.shutdown_all()
            except Exception:
                pass
        for window in self._windows:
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
            window._quit_on_close = False
            window._really_quit = True
            try:
                window.close()
            except RuntimeError:
                pass
        _APP.processEvents()
        _APP.sendPostedEvents(None, QEvent.DeferredDelete)
        _APP.processEvents()
        if theme.CURRENT != self._old_theme:
            theme.apply_theme(self._old_theme)
        if self._old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._old_appdata
        if self._old_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self._old_xdg
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _pump_until(self, predicate, timeout: float = 8.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _APP.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        _APP.processEvents()
        return bool(predicate())

    def _default_window(self) -> MiniWindow:
        manager = PluginManager(
            builtin_dir=self.tmp / "no-builtin-plugins",
            user_dir=self.tmp / "no-user-plugins",
        )
        window = MiniWindow(
            Settings(wheel_animation_ms=0),
            ProgressStore.load(),
            Library.load(),
            plugin_manager=manager,
        )
        window._quit_on_close = False
        self._windows.append(window)
        return window

    @staticmethod
    def _host_entries(host: SidecarHost) -> list[str]:
        with host._lock:
            return list(host.entries.get(_MODULE_ID, ()))


class DefaultWindowRealHostTests(_ModulesUiIntegrationCase):
    def test_default_window_real_sidecar_callbacks_menu_and_broadcasts(self) -> None:
        # Installing through the real installer into user_data_dir()/modules is
        # exactly the layout MiniWindow's default module wiring consumes.
        zip_path, _data, digest = _module_zip(self.tmp)
        default_installer = ModuleInstaller(
            user_data_dir() / "modules",
            app_version=__version__,
            data_root=user_data_dir() / "plugin_data",
        )
        default_installer.install_from_zip(zip_path, expected_sha256=digest)

        window = self._default_window()
        self.assertIsInstance(window.module_installer, ModuleInstaller)
        self.assertIsInstance(window.sidecar_host, SidecarHost)
        self.assertEqual(window.module_installer.modules_dir, user_data_dir() / "modules")
        self.assertEqual(window.module_installer.data_root, user_data_dir() / "plugin_data")
        host = window.sidecar_host
        self._hosts.append(host)

        window.show()
        process = host.start_module(_MODULE_ID, timeout=8)
        self.assertTrue(process.is_alive())

        # The sidecar emits a request and a notification from its reader thread.
        # Wait for the host's own state without pumping the Qt event loop: the
        # window's callback fields must still be untouched until events are read.
        def host_received_callbacks() -> bool:
            with host._lock:
                return bool(host.entries.get(_MODULE_ID)) and bool(host.messages)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not host_received_callbacks():
            time.sleep(0.01)
        self.assertTrue(host_received_callbacks(), "module worker callbacks did not arrive")
        self.assertEqual(window._module_entries, {})
        self.assertEqual(window._last_module_message, "")

        self.assertTrue(
            self._pump_until(
                lambda: (_MODULE_ID, "demo-entry") in window._module_entries
                and window._last_module_message == "模块：已就绪"
            )
        )
        self.assertEqual(window._module_entries[(_MODULE_ID, "demo-entry")]["label"], "演示入口")

        # The module entry is in the existing 🧩 menu and activation goes through
        # the real host request (the fake sidecar counts module.open_ui calls).
        menu = window._build_plugins_menu()
        entry_actions = [action for action in menu.actions() if action.text() == "演示入口"]
        self.assertEqual(len(entry_actions), 1)
        entry_actions[0].trigger()
        state = host.call(_MODULE_ID, "module.get_state", timeout=5)
        self.assertEqual(state["opens"], 1)

        # Theme and boss-key stealth are broadcast to the live child process.
        resolved = window.apply_theme("dark", persist=False)
        self.assertEqual(resolved, "dark")
        state = host.call(_MODULE_ID, "module.get_state", timeout=5)
        self.assertEqual(state["theme"], "dark")
        window.hide_to_boss()
        self.assertTrue(window.boss_hidden)
        self.assertTrue(host.call(_MODULE_ID, "module.get_state", timeout=5)["stealth"])
        window.show_from_boss()
        self.assertFalse(window.boss_hidden)
        self.assertFalse(host.call(_MODULE_ID, "module.get_state", timeout=5)["stealth"])

        # The manager dialog still exposes the legacy plugin tab plus the module
        # center, and wiring the panel did not replace the shared host/installer.
        dialog = window.open_plugin_manager()
        self.assertEqual(dialog.tabs.count(), 2)
        self.assertEqual(dialog.tabs.tabText(dialog.modules_tab_index), "独立模块")
        self.assertIs(dialog.module_installer, window.module_installer)
        self.assertIs(dialog.sidecar_host, host)
        dialog.close()
        self.assertTrue(self._pump_until(lambda: window._plugin_dialog is None))

        # Real close (not hide/tray) shuts down the spawned module process.
        window._really_quit = True
        window.close()
        self.assertTrue(self._pump_until(lambda: not process.is_alive(), timeout=6))
        self.assertNotIn(_MODULE_ID, host.active_modules())
        self._windows.remove(window)


class ModuleCenterRealFlowTests(_ModulesUiIntegrationCase):
    def test_online_install_progress_start_open_stop_uninstall_and_data_policy(self) -> None:
        package_dir = self.tmp / "packages"
        package_dir.mkdir()
        zip_path, package_bytes, digest = _module_zip(package_dir)
        server = _LoopbackServer({})
        with server:
            index = {
                "schema_version": 1,
                "updated_at": "2026-12-25T00:00:00Z",
                "modules": [
                    {
                        "id": _MODULE_ID,
                        "name": "UI 测试模块",
                        "version": "1.2.3",
                        "description": "用于宿主界面集成测试",
                        "min_app_version": "1.0.0",
                        "protocol_version": 1,
                        "download_url": f"{server.base_url}/{_MODULE_ID}.zip",
                        "sha256": digest,
                        "size_bytes": len(package_bytes),
                        "capabilities": ["ui"],
                    }
                ],
            }
            server.routes["/modules-index.json"] = json.dumps(index).encode("utf-8")
            server.routes[f"/{_MODULE_ID}.zip"] = package_bytes
            installer = ModuleInstaller(
                self.tmp / "modules",
                app_version=__version__,
                data_root=self.tmp / "plugin_data",
            )
            host = SidecarHost(self.tmp / "modules", app_version=__version__)
            self._hosts.append(host)
            panel = ModulesPanelWidget(
                installer,
                host,
                index_url=f"{server.base_url}/modules-index.json",
                allow_insecure_loopback=True,
            )
            self._panels.append(panel)
            panel.resize(620, 560)
            panel.show()

            titles = [label.text() for label in panel.findChildren(QLabel)]
            self.assertIn("独立模块", titles)
            self.assertNotIn("扩展模块", titles)

            panel.refresh_online_index()
            self.assertTrue(
                self._pump_until(lambda: not panel.is_busy and panel.online_list.count() == 1)
            )
            self.assertEqual(server.requests.count("/modules-index.json"), 1)
            self.assertEqual(panel.error_label.text(), "")
            self.assertTrue(panel.install_online_button.isEnabled())

            panel.install_online_button.click()
            self.assertTrue(
                self._pump_until(
                    lambda: not panel.is_busy and panel.installed_list.count() == 1
                )
            )
            self.assertEqual(server.requests.count(f"/{_MODULE_ID}.zip"), 1)
            self.assertEqual(panel.error_label.text(), "")
            self.assertIn("已安装或更新", panel.status_label.text())
            self.assertEqual(panel.progress_bar.value(), 100)
            installed = installer.list_installed()
            self.assertEqual(len(installed), 1)
            self.assertEqual(installed[0]["id"], _MODULE_ID)
            self.assertEqual(installed[0]["manifest"].version, "1.2.3")
            self.assertTrue(installed[0]["path"].endswith(_MODULE_ID))

            panel.start_button.click()
            self.assertTrue(
                self._pump_until(
                    lambda: not panel.is_busy
                    and host.get_status(_MODULE_ID)["ready"]
                    and _MODULE_ID in host.active_modules()
                )
            )
            self.assertEqual(panel.error_label.text(), "")
            self.assertTrue(panel.open_ui_button.isEnabled())
            self.assertTrue(panel.stop_button.isEnabled())
            self.assertTrue(
                self._pump_until(lambda: bool(self._host_entries(host)))
            )

            panel.open_ui_button.click()
            self.assertTrue(
                self._pump_until(lambda: not panel.is_busy)
            )
            self.assertEqual(
                host.call(_MODULE_ID, "module.get_state", timeout=3).get("opens"), 1
            )
            self.assertIn("已请求模块", panel.status_label.text())
            self.assertEqual(panel.error_label.text(), "")

            panel.stop_button.click()
            self.assertTrue(
                self._pump_until(
                    lambda: not panel.is_busy and _MODULE_ID not in host.active_modules()
                )
            )
            self.assertNotIn(_MODULE_ID, host.active_modules())
            self.assertEqual(self._host_entries(host), [])
            self.assertEqual(panel.error_label.text(), "")

            data_file = self.tmp / "plugin_data" / _MODULE_ID / "reading-state.json"
            data_file.parent.mkdir(parents=True)
            data_file.write_text('{"keep": true}', encoding="utf-8")
            self.assertFalse(panel.delete_data_checkbox.isChecked())
            panel.uninstall_selected_module(confirm=False)
            self.assertTrue(
                self._pump_until(
                    lambda: not panel.is_busy and panel.installed_list.count() == 0
                )
            )
            self.assertEqual(panel.error_label.text(), "")
            self.assertFalse((self.tmp / "modules" / _MODULE_ID).exists())
            self.assertTrue(data_file.is_file(), "default uninstall must preserve module data")
            self.assertIn("模块数据已保留", panel.status_label.text())

            # Reinstall directly, then exercise the explicit destructive data option.
            installer.install_from_zip(zip_path, expected_sha256=digest)
            panel.refresh_installed(select_id=_MODULE_ID)
            self.assertEqual(panel.installed_list.count(), 1)
            self.assertTrue(panel.delete_data_checkbox.isEnabled())
            panel.delete_data_checkbox.setChecked(True)
            panel.uninstall_selected_module(confirm=False)
            self.assertTrue(
                self._pump_until(
                    lambda: not panel.is_busy and panel.installed_list.count() == 0
                )
            )
            self.assertEqual(panel.error_label.text(), "")
            self.assertFalse(data_file.parent.exists())
            self.assertIn("并已删除模块数据", panel.status_label.text())
            # The index still lists the module, so the online install action is
            # available again for a fresh installation.
            self.assertTrue(panel.install_online_button.isEnabled())


class ModuleCenterDialogTests(_ModulesUiIntegrationCase):
    def test_dialog_title_and_finished_signal_shuts_down_real_panel(self) -> None:
        installer = ModuleInstaller(
            self.tmp / "modules",
            app_version=__version__,
            data_root=self.tmp / "plugin_data",
        )
        host = SidecarHost(self.tmp / "modules", app_version=__version__)
        self._hosts.append(host)
        manager = PluginManager(
            builtin_dir=self.tmp / "no-builtin-plugins",
            user_dir=self.tmp / "no-user-plugins",
        )
        dialog = PluginManagerDialog(manager, module_installer=installer, sidecar_host=host)
        self.assertEqual(dialog.tabs.count(), 2)
        self.assertEqual(dialog.tabs.tabText(0), "插件")
        self.assertEqual(dialog.tabs.tabText(dialog.modules_tab_index), "独立模块")
        self.assertIs(dialog.tabs.widget(dialog.modules_tab_index), dialog.modules_panel)
        panel = dialog.modules_panel
        self._panels.append(panel)

        shutdown_calls: list[bool] = []
        original = panel.shutdown_tasks

        def tracked_shutdown() -> None:
            shutdown_calls.append(True)
            original()

        panel.shutdown_tasks = tracked_shutdown
        dialog.show()
        _APP.processEvents()
        self.assertFalse(panel._closed)
        # QDialog.reject() (Esc/cancel) emits finished just like accept/close.
        dialog.reject()
        _APP.processEvents()
        self.assertEqual(len(shutdown_calls), 1)
        self.assertTrue(panel._closed)
        # Idempotent if the host also calls it during window teardown.
        dialog.shutdown_tasks()
        self.assertEqual(len(shutdown_calls), 2)
        self.assertTrue(panel._closed)


if __name__ == "__main__":
    unittest.main()
