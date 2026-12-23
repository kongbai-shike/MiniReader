"""宿主集成测试：窗口 + 插件管理器 + 插件管理对话框。

覆盖：
* 启动时按 ``plugins_state.json`` 自动恢复启用，并注册动态入口到顶栏「🧩」菜单；
* 插件通过 ``PluginContext`` 打开 ``BookBase`` 子类（非本地书），不污染
  ``settings.json`` / ``library.json`` / ``progress.json``；
* 主题切换通知到已启用插件，并重新挂载已打开的插件管理对话框样式；
* 非模态插件管理对话框的列表、启用/禁用/卸载、错误详情与重试、重新扫描。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from minireader.plugins import (  # noqa: E402
    STATUS_DISCOVERED,
    STATUS_DISABLED,
    STATUS_ENABLED,
    STATUS_ERROR,
    PluginManager,
    PluginStateStore,
)
from minireader.qt import QApplication  # noqa: E402
from minireader.storage import (  # noqa: E402
    Library,
    ProgressStore,
    Settings,
    data_dir,
)
from minireader.ui import theme  # noqa: E402
from minireader.ui.plugin_manager_dialog import PluginManagerDialog  # noqa: E402
from minireader.ui.window import MiniWindow  # noqa: E402


_DEMO_SOURCE = textwrap.dedent(
    """
    from minireader.plugins.base import PluginBase


    class DemoPlugin(PluginBase):
        def on_load(self, ctx):
            self.ctx = ctx
            self.events = []
            self.events.append("load")

        def on_enable(self):
            self.events.append("enable")
            self.ctx.register_entry("demo_open", "演示入口", "来自测试插件", self._clicked)

        def _clicked(self):
            self.ctx.show_message("演示", "插件入口点击成功")

        def on_disable(self):
            self.events.append("disable")

        def on_unload(self):
            self.events.append("unload")


    def create_plugin():
        return DemoPlugin()
    """
).strip() + "\n"


_PLUGIN_BOOK_SOURCE = textwrap.dedent(
    """
    from minireader.core.book_base import BookBase
    from minireader.plugins.base import PluginBase


    class PluginChapter:
        def __init__(self, title):
            self.title = title


    class PluginBook(BookBase):
        def __init__(self):
            self.title = "插件书：星图"
            self.path = "plugin://reader/star-map"
            self.id = "plugin://reader/star-map"
            self.kind = "text"
            self.is_local = False
            self.encoding_label = "utf-8"
            self.size = 2048
            self.chapters = [PluginChapter("第一章 启程"), PluginChapter("第二章 远航")]
            self.saved_positions = []

        def chapter_body(self, index):
            return "插件正文：第 %d 章。" % (index + 1) + "星光落在海面上。" * 120

        def save_progress(self, position):
            self.saved_positions.append(position)


    class ReaderPlugin(PluginBase):
        def on_load(self, ctx):
            self.ctx = ctx
            self.book = None

        def on_enable(self):
            self.ctx.register_entry("open_plugin_book", "打开插件书", "通过 ctx.open_book 打开", self._open)

        def _open(self):
            self.book = PluginBook()
            self.ctx.open_book(self.book)


    def create_plugin():
        return ReaderPlugin()
    """
).strip() + "\n"


_FIXED_SOURCE = textwrap.dedent(
    """
    from minireader.plugins.base import PluginBase


    class FixedPlugin(PluginBase):
        def on_load(self, ctx):
            self.ctx = ctx

        def on_enable(self):
            self.ctx.register_entry("fixed", "修复后的入口", "重试启用后可用", lambda: None)


    def create_plugin():
        return FixedPlugin()
    """
).strip() + "\n"


_THEME_SOURCE = textwrap.dedent(
    """
    from minireader.plugins.base import PluginBase


    class ThemeWatcher(PluginBase):
        def on_load(self, ctx):
            self.ctx = ctx
            self.seen = []
            ctx.on_theme_changed(self._on_theme)

        def _on_theme(self, name):
            self.seen.append(name)

        def on_disable(self):
            self.seen.append("disabled")


    def create_plugin():
        return ThemeWatcher()
    """
).strip() + "\n"


class PluginHostTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self._old_appdata = os.environ.get("APPDATA")
        self._old_home = os.environ.get("HOME")
        self._old_theme = theme.CURRENT
        self.tmp = Path(tempfile.mkdtemp(prefix="mr-plugins-host-"))
        os.environ["APPDATA"] = str(self.tmp)
        self.builtin = self.tmp / "builtin_plugins"
        self.user = self.tmp / "user_plugins"
        self.builtin.mkdir(parents=True)
        self.user.mkdir(parents=True)
        self.windows: list[MiniWindow] = []
        self.managers: list[PluginManager] = []
        self.dialogs: list[PluginManagerDialog] = []

    def tearDown(self) -> None:
        for dialog in self.dialogs:
            try:
                self._close_dialog(dialog)
            except RuntimeError:
                pass
        for window in self.windows:
            try:
                self._dispose_window(window)
            except RuntimeError:
                pass
        self._app.processEvents()
        for manager in self.managers:
            try:
                manager.unload_all()
            except Exception:
                pass
        for name in [n for n in sys.modules if n.startswith("_minireader_plugin_")]:
            sys.modules.pop(name, None)
        theme.apply_theme(self._old_theme)
        if self._old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._old_appdata
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- fixtures ----------------------------------------------------------
    def _write_plugin(
        self,
        root: Path,
        plugin_id: str,
        code: str,
        *,
        name: str | None = None,
        version: str = "1.0.0",
        folder: str | None = None,
        **manifest_extra,
    ) -> Path:
        directory = root / (folder or plugin_id)
        directory.mkdir(parents=True, exist_ok=True)
        manifest = {
            "id": plugin_id,
            "name": name or f"插件 {plugin_id}",
            "version": version,
            "author": "测试作者",
            "description": "测试插件描述",
            "min_app_version": "1.0.0",
            "entry": "plugin:create_plugin",
            "capabilities": ["reader"],
        }
        manifest.update(manifest_extra)
        import json

        (directory / "plugin.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
        (directory / "plugin.py").write_text(code, encoding="utf-8")
        return directory

    def _make_manager(self, state_path: Path | None = None) -> PluginManager:
        store = PluginStateStore(state_path) if state_path is not None else None
        manager = PluginManager(
            builtin_dir=self.builtin,
            user_dir=self.user,
            app_version="1.0.1",
            state_store=store,
        )
        self.managers.append(manager)
        return manager

    def _make_window(self, manager: PluginManager) -> MiniWindow:
        settings = Settings(wheel_animation_ms=0)
        progress = ProgressStore.load()
        library = Library.load()
        window = MiniWindow(settings, progress, library, plugin_manager=manager)
        window._quit_on_close = False
        window.resize(480, 360)
        window.show()
        self._app.processEvents()
        self.windows.append(window)
        return window

    def _close_dialog(self, dialog) -> None:
        dialog.close()
        self._app.processEvents()
        self._drop_dialog(dialog)

    def _drop_dialog(self, dialog) -> None:
        self.dialogs = [d for d in self.dialogs if d is not dialog]

    def _dispose_window(self, window: MiniWindow) -> None:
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
        for anim_name in ("_opacity_anim",):
            anim = getattr(window, anim_name, None)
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
        dialog = getattr(window, "_plugin_dialog", None)
        if dialog is not None:
            try:
                self._close_dialog(dialog)
            except RuntimeError:
                window._plugin_dialog = None
        window.close()
        window.deleteLater()
        self._app.processEvents()
        if window in self.windows:
            self.windows.remove(window)

    def _open_manager_dialog(self, window: MiniWindow) -> PluginManagerDialog:
        dialog = window.open_plugin_manager()
        self._app.processEvents()
        if dialog not in self.dialogs:
            self.dialogs.append(dialog)
        return dialog

    @staticmethod
    def _list_row(dialog: PluginManagerDialog, needle: str) -> int:
        for row in range(dialog.list.count()):
            if needle in dialog.list.item(row).text():
                return row
        raise AssertionError(f"row containing {needle!r} not found")

    # -- tests -------------------------------------------------------------
    def test_startup_restores_enabled_plugin_and_menu_entry_works(self) -> None:
        self._write_plugin(self.user, "demo", _DEMO_SOURCE, name="演示插件")
        store = PluginStateStore(data_dir() / "plugins_state.json")
        ok, message = store.set_enabled("demo", True)
        self.assertTrue(ok, message)
        manager = self._make_manager(data_dir() / "plugins_state.json")
        window = self._make_window(manager)

        record = manager.records["demo"]
        self.assertEqual(record.status, STATUS_ENABLED)
        self.assertEqual(record.source, "user")
        self.assertEqual(record.instance.events, ["load", "enable"])
        self.assertIn(("demo", "demo_open"), window._plugin_entries)
        self.assertIs(window.plugins_button.parent(), window.title_bar)
        self.assertEqual(window.plugins_button.text(), "🧩")

        menu = window._build_plugins_menu()
        texts = [a.text() for a in menu.actions() if not a.isSeparator()]
        self.assertEqual(texts, ["演示入口", "插件管理…"])
        entry_action = menu.actions()[0]
        self.assertTrue(entry_action.isEnabled())
        self.assertEqual(entry_action.toolTip(), "来自测试插件")
        entry_action.trigger()
        self._app.processEvents()
        self.assertEqual(window._last_plugin_message, "演示：插件入口点击成功")
        self.assertEqual(window.status_label._full_text, "演示：插件入口点击成功")
        self.assertEqual(window.status_label.toolTip(), "演示：插件入口点击成功")

        # 弹出菜单本身（非阻塞 popup，不进入嵌套事件循环）。
        window._show_plugins_menu()
        self._app.processEvents()
        popup = window._plugins_menu
        self.assertIsNotNone(popup)
        self.assertTrue(popup.isVisible())
        popup.close()

        # 菜单里的「插件管理…」打开非模态对话框，且不影响主窗口的阅读状态。
        manage = [a for a in menu.actions() if a.text() == "插件管理…"][0]
        manage.trigger()
        self._app.processEvents()
        dialog = window._plugin_dialog
        self.assertIsInstance(dialog, PluginManagerDialog)
        self.dialogs.append(dialog)
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.isModal())
        self.assertTrue(window._dialog_open)
        self.assertEqual(dialog.list.count(), 1)
        self.assertIn("演示插件", dialog.list.item(0).text())
        self.assertIn("用户", dialog.list.item(0).text())
        self.assertIn("已启用", dialog.list.item(0).text())
        self.assertEqual(dialog.toggle_button.text(), "禁用")
        self.assertEqual(dialog.error_view.text(), "")

        # 禁用：清理入口与回调，但对话框保持打开。
        dialog.toggle_button.click()
        self._app.processEvents()
        self.assertEqual(record.status, STATUS_DISABLED)
        self.assertEqual(record.instance.events[-1], "disable")
        self.assertEqual(window._plugin_entries, {})
        self.assertEqual(manager.get_entries(), [])
        self.assertFalse(store.is_enabled("demo"))
        self.assertEqual(dialog.toggle_button.text(), "启用")
        self.assertIn("已禁用", dialog.list.item(0).text())
        self.assertTrue(dialog.isVisible())
        self.assertIs(window._plugin_dialog, dialog)

        # 再启用：入口回来，on_enable 再次调用。
        dialog.toggle_button.click()
        self._app.processEvents()
        self.assertEqual(record.status, STATUS_ENABLED)
        self.assertEqual(record.instance.events[-1], "enable")
        self.assertIn(("demo", "demo_open"), window._plugin_entries)
        self.assertTrue(store.is_enabled("demo"))
        self.assertEqual(dialog.toggle_button.text(), "禁用")

        # 卸载：调用 on_unload，丢弃实例；状态回到 discovered 且保持未启用。
        instance = record.instance
        dialog.unload_button.click()
        self._app.processEvents()
        self.assertEqual(record.status, STATUS_DISCOVERED)
        self.assertIsNone(record.instance)
        self.assertEqual(instance.events[-1], "unload")
        self.assertEqual(window._plugin_entries, {})
        self.assertEqual(manager.get_entries(), [])
        self.assertFalse(store.is_enabled("demo"))
        self.assertFalse(dialog.unload_button.isEnabled())
        self.assertEqual(dialog.toggle_button.text(), "启用")
        self.assertIn("已卸载", dialog.hint_label.text())

        # 关闭对话框：finished → 主窗复位 _dialog_open。
        dialog.close()
        self._app.processEvents()
        self.assertIsNone(window._plugin_dialog)
        self.assertFalse(window._dialog_open)
        self._drop_dialog(dialog)

    def test_plugin_bookbase_opens_without_touching_host_data(self) -> None:
        self._write_plugin(self.user, "reader", _PLUGIN_BOOK_SOURCE, name="插件阅读器")
        manager = self._make_manager()
        window = self._make_window(manager)

        settings_file = data_dir() / "settings.json"
        library_file = data_dir() / "library.json"
        progress_file = data_dir() / "progress.json"
        window.settings.last_book = str(self.tmp / "local-sentinel.txt")
        self.assertTrue(window.settings.save()[0])
        window.library.record(
            {
                "id": str(self.tmp / "local-sentinel.txt"),
                "path": str(self.tmp / "local-sentinel.txt"),
                "title": "本地哨兵",
                "kind": "text",
            }
        )
        self.assertTrue(window.library.save()[0])
        before = {
            "settings": settings_file.read_bytes(),
            "library": library_file.read_bytes(),
            "progress": progress_file.read_bytes() if progress_file.exists() else None,
        }

        record = manager.enable_plugin("reader")
        self.assertEqual(record.status, STATUS_ENABLED, record.error)
        specs = manager.get_entries()
        self.assertEqual([s.entry_id for s in specs], ["open_plugin_book"])
        self.assertIn(("reader", "open_plugin_book"), window._plugin_entries)

        menu = window._build_plugins_menu()
        labels = [a.text() for a in menu.actions() if not a.isSeparator()]
        self.assertEqual(labels, ["打开插件书", "插件管理…"])
        menu.actions()[0].trigger()
        self._app.processEvents()

        plugin = record.instance
        book = plugin.book
        self.assertIsNotNone(book)
        self.assertFalse(book.is_local)
        self.assertIs(window.book, book)
        self.assertIs(window.reader._book, book)
        self.assertIn("插件正文：第 1 章。", window.reader.toPlainText())
        self.assertEqual(window.chapter_index, 0)
        # 状态栏/进度文案走 BookBase 的通用接口，不要求插件具备宿主专属字段。
        self.assertEqual(window.status_label._full_text, "第一章 启程 · utf-8 · 2 KB")
        self.assertEqual(window.chapter_label.text(), "第 1/2 章")
        self.assertEqual(window.progress_label.text(), "50.00%")
        self.assertTrue(window.next_button.isEnabled())
        self.assertFalse(window.prev_button.isEnabled())
        self.assertEqual(window.status_label.toolTip(), window._status_tip(window.book))

        # 翻到下一章：ReaderView 继续渲染插件书的正文，位置标签与按钮跟着更新。
        window.next_button.click()
        self._app.processEvents()
        self.assertEqual(window.chapter_index, 1)
        self.assertIn("插件正文：第 2 章。", window.reader.toPlainText())
        self.assertEqual(window.chapter_label.text(), "第 2/2 章")
        self.assertEqual(window.progress_label.text(), "100.00%")
        self.assertEqual(window.status_label._full_text, "第二章 远航 · utf-8 · 2 KB")
        self.assertFalse(window.next_button.isEnabled())
        self.assertTrue(window.prev_button.isEnabled())

        # 进度保存委托给 BookBase.save_progress，不写宿主 progress.json。
        window.persist_progress()
        self._app.processEvents()
        # 打开章节时宿主也会记一次初始进度，因此只要求确实委托过且位置正确。
        self.assertGreaterEqual(len(book.saved_positions), 1)
        self.assertTrue(all(pos.chapter in (0, 1) for pos in book.saved_positions))
        self.assertEqual(book.saved_positions[-1].chapter, 1)

        # 宿主设置/书库/进度文件与打开前逐字节一致；书库没有混入插件书。
        self.assertEqual(settings_file.read_bytes(), before["settings"])
        self.assertEqual(library_file.read_bytes(), before["library"])
        if before["progress"] is None:
            self.assertFalse(progress_file.exists())
        else:
            self.assertEqual(progress_file.read_bytes(), before["progress"])
        self.assertNotIn("plugin://reader/star-map", library_file.read_text(encoding="utf-8"))
        self.assertNotIn("plugin://reader/star-map", settings_file.read_text(encoding="utf-8"))
        self.assertEqual(window.settings.last_book, str(self.tmp / "local-sentinel.txt"))

        # 卸载插件后，宿主仍停留在已打开的书上；后续由宿主自己的书接管。
        manager.unload_plugin("reader")
        self.assertIs(window.book, book)
        self.assertEqual(record.status, STATUS_DISCOVERED)

    def test_theme_change_notifies_enabled_plugin_and_restyles_open_dialog(self) -> None:
        self._write_plugin(self.user, "watcher", _THEME_SOURCE, name="主题观察者")
        manager = self._make_manager()
        window = self._make_window(manager)
        record = manager.enable_plugin("watcher")
        self.assertEqual(record.status, STATUS_ENABLED, record.error)
        watcher = record.instance
        self.assertEqual(watcher.seen, [])

        window.apply_theme("light", persist=False)
        self.assertEqual(watcher.seen, ["light"])
        window.apply_theme("dark", persist=False)
        self.assertEqual(watcher.seen, ["light", "dark"])

        dialog = self._open_manager_dialog(window)
        before_css = dialog.styleSheet()
        self.assertIn(theme.PALETTE["panel"], before_css)
        window.apply_theme("light", persist=False)
        self.assertEqual(watcher.seen, ["light", "dark", "light"])
        after_css = dialog.styleSheet()
        self.assertNotEqual(before_css, after_css)
        self.assertIn(theme.PALETTE["panel"], after_css)
        self.assertTrue(dialog.isVisible())

        # 禁用后主题回调被清理：后续切换不再通知该插件实例。
        manager.disable_plugin("watcher")
        self.assertIn("disabled", watcher.seen)
        seen_after_disable = list(watcher.seen)
        window.apply_theme("dark", persist=False)
        self.assertEqual(watcher.seen, seen_after_disable)

    def test_dialog_shows_builtin_and_user_sources_and_isolates_errors(self) -> None:
        self._write_plugin(self.builtin, "good", _DEMO_SOURCE, name="内置演示", folder="good")
        self._write_plugin(
            self.user,
            "broken",
            "raise RuntimeError('boom import')\n",
            name="坏插件",
            folder="broken",
        )
        manager = self._make_manager()
        window = self._make_window(manager)
        dialog = self._open_manager_dialog(window)
        self.assertEqual(dialog.list.count(), 2)
        rows = {dialog.list.item(i).text() for i in range(2)}
        self.assertTrue(any("内置演示" in t and "内置" in t and "未启用" in t for t in rows), rows)
        self.assertTrue(any("坏插件" in t and "用户" in t and "未启用" in t for t in rows), rows)

        # 启用正常插件：状态与入口同步更新。
        good_row = self._list_row(dialog, "内置演示")
        dialog.list.setCurrentRow(good_row)
        self._app.processEvents()
        dialog.toggle_button.click()
        self._app.processEvents()
        self.assertEqual(manager.records["good"].status, STATUS_ENABLED)
        self.assertIn(("good", "demo_open"), window._plugin_entries)
        self.assertIn("已启用", dialog.list.item(good_row).text())

        # 启用坏插件：状态变 error，右栏可读错误，正常插件不受影响、对话框不崩溃。
        bad_row = self._list_row(dialog, "坏插件")
        dialog.list.setCurrentRow(bad_row)
        self._app.processEvents()
        dialog.toggle_button.click()
        self._app.processEvents()
        broken = manager.records["broken"]
        self.assertEqual(broken.status, STATUS_ERROR)
        self.assertIn("boom import", broken.error)
        self.assertIn("RuntimeError", broken.error)
        self.assertIn("错误", dialog.list.item(bad_row).text())
        self.assertEqual(dialog.toggle_button.text(), "重试启用")
        self.assertTrue(dialog.error_view.isVisible())
        self.assertIn("boom import", dialog.error_view.text())
        self.assertTrue(dialog.isVisible())
        self.assertEqual(manager.records["good"].status, STATUS_ENABLED)
        self.assertIn(("good", "demo_open"), window._plugin_entries)
        # 坏插件的 on_enable 根本没跑到，也没有污染入口。
        self.assertNotIn(("broken", "x"), window._plugin_entries)
        self.assertEqual(len(manager.get_entries()), 1)
        self.assertEqual(window.plugin_manager.records["broken"].status, STATUS_ERROR)

        # 修复磁盘上的坏插件，点「重试启用」：从 ERROR 重新加载成功。
        (self.user / "broken" / "plugin.py").write_text(_FIXED_SOURCE, encoding="utf-8")
        dialog.toggle_button.click()
        self._app.processEvents()
        self.assertEqual(broken.status, STATUS_ENABLED, broken.error)
        self.assertEqual(broken.error, "")
        self.assertFalse(dialog.error_view.isVisible())
        self.assertEqual(dialog.toggle_button.text(), "禁用")
        self.assertIn("已启用", dialog.list.item(bad_row).text())
        self.assertEqual(
            [s.label for s in manager.get_entries()], ["演示入口", "修复后的入口"]
        )
        self.assertIn(("broken", "fixed"), window._plugin_entries)

        # 重新扫描：新建插件目录后点按钮，列表增项且提示数量。
        self._write_plugin(self.user, "late", _DEMO_SOURCE, name="后加插件", folder="late")
        dialog.rescan_button.click()
        self._app.processEvents()
        self.assertEqual(dialog.list.count(), 3)
        self.assertIn("共发现 3 个插件", dialog.hint_label.text())
        self.assertIn("未启用", dialog.list.item(self._list_row(dialog, "后加插件")).text())
        # 重扫后已启用插件的运行状态保持。
        self.assertEqual(manager.records["good"].status, STATUS_ENABLED)
        self.assertEqual(broken.status, STATUS_ENABLED)

        # 关闭 = 非模态对话框关闭，主窗状态复位。
        dialog.close()
        self._app.processEvents()
        self.assertIsNone(window._plugin_dialog)
        self.assertFalse(window._dialog_open)
        self._drop_dialog(dialog)

    def test_dialog_reuses_single_instance_and_exposes_host_helpers(self) -> None:
        manager = self._make_manager()
        window = self._make_window(manager)
        dialog = self._open_manager_dialog(window)
        again = window.open_plugin_manager()
        self.assertIs(again, dialog)
        self.assertEqual(len([d for d in self.dialogs if d is dialog]), 1)
        self.assertEqual(dialog.list.count(), 0)
        self.assertFalse(dialog.toggle_button.isEnabled())
        self.assertFalse(dialog.unload_button.isEnabled())
        self.assertFalse(dialog.error_view.isVisible())

        # 打开目录走 QDesktopServices.openUrl，测试中 patch 掉，避免真开文件管理器。
        from minireader.ui import plugin_manager_dialog as dialog_module

        opened: list[str] = []
        original = dialog_module.QDesktopServices.openUrl
        dialog_module.QDesktopServices.openUrl = staticmethod(
            lambda url: opened.append(url.toLocalFile()) or True
        )
        try:
            dialog.open_dir_button.click()
            self._app.processEvents()
        finally:
            dialog_module.QDesktopServices.openUrl = original
        self.assertEqual(len(opened), 1)
        self.assertEqual(Path(opened[0]), manager.user_dir)
        self.assertIn("打开", dialog.hint_label.text())

        # 通过关闭按钮（accept）关闭也会复位状态并可再次打开。
        dialog.close_button.click()
        self._app.processEvents()
        self.assertIsNone(window._plugin_dialog)
        self.assertFalse(window._dialog_open)
        self._drop_dialog(dialog)
        reopened = self._open_manager_dialog(window)
        self.assertIsNot(reopened, dialog)
        self.assertTrue(reopened.isVisible())

    def test_status_bar_messages_from_plugins_are_plain_and_safe(self) -> None:
        self._write_plugin(self.user, "demo", _DEMO_SOURCE, name="演示插件")
        manager = self._make_manager()
        window = self._make_window(manager)

        # 直接通过宿主绑定的回调投递消息：不弹模态框，状态栏摘要 + 完整 tooltip。
        window._plugin_show_message("", "第一行\n第二行", "warning")
        self.assertEqual(window._last_plugin_message, "第一行\n第二行")
        self.assertEqual(window.status_label._full_text, "第一行 第二行")
        self.assertEqual(window.status_label.toolTip(), "第一行\n第二行")
        # 普通阅读状态更新会恢复常规摘要与提示。
        window._show_placeholder()
        self.assertEqual(window.status_label._full_text, "还没有打开文件")
        self.assertEqual(window.status_label.toolTip(), "")

        # 管理入口按钮点击也能弹出菜单（真实鼠标响应路径）。
        window.plugins_button.click()
        self._app.processEvents()
        self.assertIsNotNone(window._plugins_menu)
        self.assertTrue(window._plugins_menu.isVisible())
        window._plugins_menu.close()
        self._app.processEvents()

        # 管理器自身的异常被隔离：坏插件失败不影响后续正常插件启动。
        self._write_plugin(self.user, "bad", "def broken(:\n", name="语法错误")
        self._write_plugin(self.user, "bad2", _DEMO_SOURCE, name="运行错误")
        self._write_plugin(self.builtin, "good2", _DEMO_SOURCE, name="好的插件")
        store = manager.state_store
        for pid in ("demo", "bad", "bad2", "good2"):
            ok, msg = store.set_enabled(pid, True)
            self.assertTrue(ok, msg)
        fresh = self._make_manager(data_dir() / "plugins_state.json")
        window2 = self._make_window(fresh)
        self.assertEqual(fresh.records["demo"].status, STATUS_ENABLED)
        self.assertEqual(fresh.records["good2"].status, STATUS_ENABLED)
        self.assertEqual(fresh.records["bad"].status, STATUS_ERROR)
        self.assertEqual(fresh.records["bad2"].status, STATUS_ENABLED)
        self.assertIn("SyntaxError", fresh.records["bad"].error)
        self.assertIn(("good2", "demo_open"), window2._plugin_entries)
        self.assertIn(("demo", "demo_open"), window2._plugin_entries)


if __name__ == "__main__":
    unittest.main()
