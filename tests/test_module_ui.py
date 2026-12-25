"""Headless integration tests for the desktop module-management UI."""
from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from minireader import __version__  # noqa: E402
from minireader.modules.installer import ModuleInstaller  # noqa: E402
from minireader.modules.sidecar import SidecarHost  # noqa: E402
from minireader.plugins.manager import PluginManager  # noqa: E402
from minireader.qt import QApplication, QEvent, QTabWidget  # noqa: E402
from minireader.storage import Library, ProgressStore, Settings  # noqa: E402
from minireader.ui import window as window_module  # noqa: E402
from minireader.ui import theme  # noqa: E402
from minireader.ui.modules_panel import ModulesPanelWidget  # noqa: E402
from minireader.ui.plugin_manager_dialog import PluginManagerDialog  # noqa: E402
from minireader.ui.window import MiniWindow  # noqa: E402

_APP = QApplication.instance() or QApplication([])


class _FakeSidecarHost(SidecarHost):
    def __init__(self, root: Path) -> None:
        super().__init__(root, app_version=__version__)
        self.opened_ui: list[str] = []
        self.themes: list[str] = []
        self.stealth: list[bool] = []
        self.starts: list[tuple[str, float]] = []
        self.stops: list[tuple[str, float]] = []
        self.shutdowns = 0
        self.fail_open = False

    def open_ui(self, module_id: str, timeout: float = 15.0):
        self.opened_ui.append(module_id)
        if self.fail_open:
            raise RuntimeError("模块 UI 不可用")
        return {"ok": True}

    def broadcast_theme(self, name: str) -> None:
        self.themes.append(str(name))

    def broadcast_stealth(self, hidden: bool) -> None:
        self.stealth.append(bool(hidden))

    def shutdown_all(self, timeout: float = 5.0) -> None:
        self.shutdowns += 1

    def start_module(self, module_id: str, timeout: float = 15.0):
        self.starts.append((module_id, float(timeout)))
        return {"ok": True}

    def stop_module(self, module_id: str, timeout: float = 5.0):
        self.stops.append((module_id, float(timeout)))
        return {"ok": True, "was_running": False}


class _FakeInstaller:
    def __init__(self, root: Path, records: list[dict] | None = None) -> None:
        self.modules_dir = root / "modules"
        self.modules_dir.mkdir(parents=True, exist_ok=True)
        self.app_version = __version__
        self.open_timeout = 2.0
        self.records = records or []
        self.removed: list[tuple[str, bool]] = []

    def list_installed(self):
        return [dict(record) for record in self.records]

    def uninstall(self, module_id: str, remove_data: bool = False) -> bool:
        self.removed.append((module_id, bool(remove_data)))
        return True


class ModuleUiTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._old_appdata = os.environ.get("APPDATA")
        self.tmp = Path(tempfile.mkdtemp(prefix="mr-module-ui-"))
        os.environ["APPDATA"] = str(self.tmp)
        self.host = _FakeSidecarHost(self.tmp / "sidecar")
        self.installer = _FakeInstaller(self.tmp)
        self.windows: list[MiniWindow] = []
        self.dialogs: list[PluginManagerDialog] = []
        self.panels: list[ModulesPanelWidget] = []
        self._old_theme = theme.CURRENT

    def tearDown(self) -> None:
        for panel in self.panels:
            panel.shutdown_tasks()
        for dialog in self.dialogs:
            try:
                dialog.close()
            except RuntimeError:
                pass
        for window in self.windows:
            self._dispose_window(window)
        _APP.processEvents()
        _APP.sendPostedEvents(None, QEvent.DeferredDelete)
        _APP.processEvents()
        if theme.CURRENT != self._old_theme:
            theme.apply_theme(self._old_theme)
        if self._old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._old_appdata
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_window(self) -> MiniWindow:
        window = MiniWindow(
            Settings(wheel_animation_ms=0),
            ProgressStore.load(),
            Library.load(),
            module_installer=self.installer,
            sidecar_host=self.host,
        )
        window._quit_on_close = False
        window.resize(480, 360)
        window.show()
        _APP.processEvents()
        self.windows.append(window)
        return window

    def _dispose_window(self, window: MiniWindow) -> None:
        if window in self.windows:
            self.windows.remove(window)
        window._quit_on_close = False
        for name in ("_geom_timer", "_progress_timer", "_snap_timer", "_leave_hide_timer", "_stealth_timer"):
            timer = getattr(window, name, None)
            if timer is not None:
                timer.stop()
        dialog = getattr(window, "_plugin_dialog", None)
        if dialog is not None:
            try:
                dialog.close()
            except RuntimeError:
                pass
        window.close()
        _APP.processEvents()

    def _wait_until(self, predicate, timeout: float = 4.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _APP.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        _APP.processEvents()
        return bool(predicate())

    def test_manager_dialog_has_legacy_tab_and_shared_modules_tab(self) -> None:
        dialog = PluginManagerDialog(
            PluginManager(
                builtin_dir=self.tmp / "no-builtin",
                user_dir=self.tmp / "no-user",
            ),
            module_installer=self.installer,
            sidecar_host=self.host,
        )
        self.dialogs.append(dialog)
        tabs = dialog.findChild(QTabWidget)
        self.assertIsNotNone(tabs)
        self.assertIs(dialog.tabs, tabs)
        self.assertEqual([tabs.tabText(i) for i in range(tabs.count())], ["插件", "独立模块"])
        self.assertIs(tabs.widget(0), dialog.legacy_page)
        self.assertIs(tabs.widget(1), dialog.modules_page)
        self.assertIsInstance(dialog.modules_panel, ModulesPanelWidget)
        self.assertIs(dialog.modules_panel.installer, self.installer)
        self.assertIs(dialog.modules_panel.sidecar_host, self.host)
        # Legacy widgets and bulk-test controls survive the rewrite.
        for name in (
            "list", "detail_title", "detail_meta", "detail_desc",
            "warnings_label", "error_view", "hint_label", "toggle_button",
            "unload_button", "rescan_button", "open_dir_button", "close_button",
        ):
            self.assertTrue(hasattr(dialog, name), name)
        self.assertEqual(dialog.windowTitle(), "MiniReader 插件管理")
        dialog.refresh()
        self.assertEqual(dialog.modules_panel.installed_list.count(), 0)

    def test_window_wires_callbacks_menu_theme_and_stealth(self) -> None:
        window = self._make_window()
        host = self.host
        self.assertEqual(host.register_entry_cb.__self__, window)
        self.assertEqual(host.open_book_cb.__self__, window)
        self.assertEqual(host.refresh_book_cb.__self__, window)
        self.assertEqual(host.show_message_cb.__self__, window)
        self.assertEqual(host._theme_provider(), theme.CURRENT)

        host.entries["demo"] = [{"entry_id": "open", "label": "模块入口", "tooltip": "来自模块"}]
        menu = window._build_plugins_menu()
        actions = [action for action in menu.actions() if not action.isSeparator()]
        self.assertEqual([action.text() for action in actions], ["模块入口", "插件管理…"])
        self.assertEqual(actions[0].toolTip(), "来自模块")
        actions[0].trigger()
        _APP.processEvents()
        self.assertEqual(host.opened_ui, ["demo"])
        menu.close()

        # Runtime registration from a worker is marshalled to the GUI thread.
        worker = threading.Thread(
            target=host.register_entry_cb,
            args=("demo", {"entry_id": "second", "label": "后台入口", "tooltip": "安全跨线程"}),
        )
        worker.start()
        worker.join(2)
        self.assertTrue(self._wait_until(lambda: ("demo", "second") in window._module_entries))
        worker_message = threading.Thread(
            target=host.show_message_cb,
            args=("demo", "模块", "后台消息", "info"),
        )
        worker_message.start()
        worker_message.join(2)
        self.assertTrue(self._wait_until(lambda: window._last_module_message == "模块：后台消息"))

        window.apply_theme("dark", persist=False)
        self.assertEqual(host.themes[-1], theme.CURRENT)
        # Exercise the helper directly, independent of tray availability.
        window._notify_modules_stealth(True)
        window._notify_modules_stealth(False)
        self.assertEqual(host.stealth[-2:], [True, False])

        opening_dialog = window.open_plugin_manager()
        _APP.processEvents()
        self.dialogs.append(opening_dialog)
        self.assertIs(opening_dialog.module_installer, self.installer)
        self.assertIs(opening_dialog.sidecar_host, self.host)
        opening_dialog.close()
        _APP.processEvents()
        window._plugin_dialog = None

    def test_open_book_and_failure_message_are_isolated(self) -> None:
        window = self._make_window()
        book_path = self.tmp / "demo.txt"
        book_path.write_text("第一章\n模块打开的正文。", encoding="utf-8")
        accepted = self.host.open_book_cb("demo", {"path": str(book_path)})
        _APP.processEvents()
        self.assertTrue(accepted)
        self.assertIsNotNone(window.book)
        self.assertTrue(self._wait_until(lambda: window.book is not None))

        self.host.fail_open = True
        self.host.entries["broken"] = [{"entry_id": "x", "label": "坏入口", "tooltip": ""}]
        menu = window._build_plugins_menu()
        action = next(a for a in menu.actions() if a.text() == "坏入口")
        action.trigger()
        _APP.processEvents()
        self.assertIn("打开「坏入口」失败", window._last_plugin_message)
        self.assertIn("模块 UI 不可用", window._last_plugin_message)
        menu.close()

        # Closing the host window shuts down registered module processes.
        before = self.host.shutdowns
        window.close()
        _APP.processEvents()
        self.assertEqual(self.host.shutdowns, before + 1)

    def test_modules_panel_lists_starts_and_uninstalls_without_blocking(self) -> None:
        manifest = SimpleNamespace(
            id="demo_mod", name="演示模块", version="1.2.3",
            description="测试模块", standalone_args=[],
        )
        self.installer.records = [{"id": "demo_mod", "manifest": manifest, "error": ""}]
        panel = ModulesPanelWidget(self.installer, self.host)
        self.panels.append(panel)
        panel.resize(760, 620)
        panel.show()
        _APP.processEvents()
        self.assertEqual(panel.installed_list.count(), 1)
        self.assertIn("演示模块", panel.installed_list.item(0).text())
        self.assertIn("1.2.3", panel.installed_list.item(0).text())
        panel.installed_list.setCurrentRow(0)
        _APP.processEvents()
        self.assertTrue(panel.start_button.isEnabled())
        panel.start_button.click()
        self.assertTrue(self._wait_until(lambda: bool(self.host.starts)))
        self.assertEqual(self.host.starts[0][0], "demo_mod")
        self.assertTrue(self._wait_until(lambda: not panel.is_busy))

        self.host.entries["demo_mod"] = [{"entry_id": "open", "label": "入口"}]
        panel.uninstall_selected_module(remove_data=False, confirm=False)
        self.assertTrue(self._wait_until(
            lambda: self.installer.removed == [("demo_mod", False)]
            and not panel.is_busy
            and "demo_mod" not in self.host.entries
        ))
        self.assertNotIn("demo_mod", self.host.entries)
        panel.shutdown_tasks()
        panel.close()

    def test_online_install_button_requires_compatible_selection(self) -> None:
        panel = ModulesPanelWidget(self.installer, self.host)
        self.panels.append(panel)
        self.assertFalse(panel.install_online_button.isEnabled())
        panel.shutdown_tasks()

    def test_boss_key_and_stealth_transitions_broadcast_correct_hidden_state(self) -> None:
        window = self._make_window()
        self.host.stealth.clear()

        window.hide_to_boss()
        self.assertEqual(self.host.stealth, [True])

        window.show_from_boss()
        self.assertEqual(self.host.stealth, [True, False])

        # Transitioning directly from stealth mode into boss-hide must keep
        # sidecar modules hidden instead of briefly flashing stealth=False.
        window._stealth_mode = True
        self.host.stealth.clear()
        window.hide_to_boss()
        self.assertEqual(self.host.stealth, [True])

        window.present_window()
        self.assertEqual(self.host.stealth, [True, False])


if __name__ == "__main__":
    unittest.main()

