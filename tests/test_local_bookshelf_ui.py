"""Offscreen UI tests for MiniReader's base local bookshelf."""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from minireader.qt import Qt  # noqa: E402
from minireader.ui.local_bookshelf_dialog import LocalBookshelfDialog  # noqa: E402
from minireader.ui.tray import TrayIcon  # noqa: E402
from minireader.storage import Library  # noqa: E402

from .test_ui_offscreen import WindowTestCase, _app, make_book  # noqa: E402


class TestLocalBookshelfUi(WindowTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._dialogs: list[LocalBookshelfDialog] = []

    def tearDown(self) -> None:
        for dialog in self._dialogs:
            try:
                dialog.close()
                dialog.deleteLater()
            except RuntimeError:
                pass
        self._dialogs.clear()
        _app.processEvents()
        super().tearDown()

    def _open(self, window):
        dialog = window.open_local_bookshelf()
        if not any(item is dialog for item in self._dialogs):
            self._dialogs.append(dialog)
        return dialog

    def test_open_reuse_modal_and_soft_close(self) -> None:
        window = self.make_window()
        self.assertTrue(window.load_path(self.book_path))
        dialog = self._open(window)
        self.assertIsInstance(dialog, LocalBookshelfDialog)
        self.assertIs(dialog.parent(), window)
        self.assertFalse(dialog.isModal())
        self.assertTrue(dialog.testAttribute(Qt.WA_DeleteOnClose))
        self.assertEqual(dialog.list_widget.count(), 1)
        self.assertIn("book", dialog.list_widget.item(0).text())
        self.assertIn("TXT", dialog.list_widget.item(0).text())
        self.assertEqual(dialog.count_label.text(), "共 1 本")
        self.assertTrue(self._open(window) is dialog, "重复打开必须前置已有窗口而不是新建")

        dialog.close()
        _app.processEvents()
        fresh = self._open(window)
        self.assertIsNot(fresh, dialog)
        self.assertIs(window._local_bookshelf_dialog, fresh)

    def test_search_filter_and_empty_state(self) -> None:
        window = self.make_window()
        window.load_path(self.book_path)
        dialog = self._open(window)
        dialog.search_edit.setText("不可能匹配的关键词-xyz")
        _app.processEvents()
        self.assertEqual(dialog.list_widget.count(), 0)
        self.assertEqual(dialog.count_label.text(), "显示 0 / 1 本")
        self.assertFalse(dialog.continue_button.isEnabled())
        self.assertFalse(dialog.remove_button.isEnabled())
        self.assertFalse(dialog.list_widget.isVisible())
        self.assertTrue(dialog.empty_label.isVisible())
        dialog.search_edit.clear()
        _app.processEvents()
        self.assertEqual(dialog.list_widget.count(), 1)
        dialog.search_edit.setText("book.TXT")
        _app.processEvents()
        self.assertEqual(dialog.list_widget.count(), 1, "筛选应忽略大小写并匹配路径/格式")

    def test_continue_selected_delegates_to_window_and_accepts(self) -> None:
        window = self.make_window()
        window.load_path(self.book_path)
        dialog = self._open(window)
        self.assertTrue(dialog.select_book(window.book.id))
        self.assertTrue(dialog.continue_button.isEnabled())
        with mock.patch.object(window, "load_path", wraps=window.load_path) as load:
            dialog.continue_button.click()
            self.assertEqual(load.call_count, 1)
            called_path = load.call_args.args[0]
            self.assertEqual(Path(called_path), self.book_path)
        self.assertEqual(int(dialog.result()), 1)  # QDialog.Accepted

    def test_remove_only_changes_library_record_keeps_file(self) -> None:
        window = self.make_window()
        window.load_path(self.book_path)
        extra = make_book(self.tmp, "extra-local.txt", chapters=2)
        self.assertTrue(window.load_path(extra))
        self.assertEqual(len(self.library.books), 2)
        extra_record = next(record for record in self.library.books if Path(record["path"]) == extra)
        dialog = self._open(window)
        self.assertEqual(dialog.list_widget.count(), 2)
        self.assertTrue(dialog.select_book(extra_record["id"]))
        dialog.remove_button.click()
        self.assertTrue(extra.is_file(), "移除索引行绝不能删除磁盘上的原文件")
        self.assertEqual(len(self.library.books), 1)
        reloaded = Library.load()
        self.assertEqual([record["id"] for record in reloaded.books], [self.library.books[0]["id"]])
        self.assertEqual(dialog.list_widget.count(), 1)
        self.assertIn("原文件仍保留", dialog.status_label.text())

    def test_import_delegates_refreshes_and_reports_errors(self) -> None:
        window = self.make_window()
        window.load_path(self.book_path)
        extra = make_book(self.tmp, "imported-local.txt", chapters=1)

        def fake_open():
            window.load_path(extra)
            return extra

        dialog = self._open(window)
        dialog.close()
        with mock.patch.object(window, "open_dialog", side_effect=fake_open) as opener:
            fresh = self._open(window)
            fresh.import_button.click()
            self.assertEqual(opener.call_count, 1)
        self.assertEqual(fresh.list_widget.count(), 2)
        self.assertIn("已刷新", fresh.status_label.text())

        fresh.close()
        with mock.patch.object(window, "open_dialog", side_effect=RuntimeError("导入器坏了")):
            error_dialog = self._open(window)
            error_dialog.import_button.click()
            self.assertIn("导入失败", error_dialog.status_label.text())
            self.assertEqual(error_dialog.list_widget.count(), 2)

    def test_refresh_and_broken_record_do_not_crash(self) -> None:
        window = self.make_window()
        window.load_path(self.book_path)
        dialog = self._open(window)
        dialog.search_edit.setText("book")
        dialog.select_book(window.book.id)
        dialog.search_edit.setText("book")  # 选中保持
        # 破坏一条索引（路径不存在）后继续阅读委托应失败但不抛异常。
        missing = self.tmp / "deleted-after-index.txt"
        missing.write_text("暂在", encoding="utf-8")
        window.load_path(missing)
        missing.unlink()
        dialog.refresh()
        dialog.search_edit.clear()
        missing_record = next(record for record in self.library.books if Path(record["path"]) == missing)
        self.assertTrue(dialog.select_book(missing_record["id"]))
        with mock.patch.object(window, "load_path", return_value=False):
            self.assertFalse(dialog.continue_selected())
        self.assertIn("无法打开", dialog.status_label.text())

    def test_theme_change_restyles_nonmodal_dialog(self) -> None:
        window = self.make_window()
        window.load_path(self.book_path)
        dialog = self._open(window)
        window.apply_theme("light", persist=False)
        light_qss = dialog.styleSheet()
        window.apply_theme("dark", persist=False)
        dark_qss = dialog.styleSheet()
        self.assertNotEqual(light_qss, dark_qss)
        self.assertFalse(dialog.isModal())
        self.assertRegex(dark_qss, r"#|rgb")

    def test_tray_menu_action_opens_dialog_and_uses_same_host_entry(self) -> None:
        window = self.make_window()
        window.load_path(self.book_path)
        tray = TrayIcon(title="本地书架测试")
        self.addCleanup(tray.shutdown)
        window.attach_tray(tray)
        actions = [action for action in tray._menu.actions() if action.text() == "本地书架…"]
        self.assertEqual(len(actions), 1)
        actions[0].trigger()
        dialog = window._local_bookshelf_dialog
        self._dialogs.append(dialog)
        self.assertIsInstance(dialog, LocalBookshelfDialog)
        self.assertFalse(dialog.isModal())
        self.assertEqual(dialog.list_widget.count(), 1)
        dialog.search_edit.setText("book")
        actions[0].trigger()
        self.assertIs(window._local_bookshelf_dialog, dialog)
        self.assertEqual(dialog.search_edit.text(), "book")

    def test_dialog_source_has_no_hardcoded_hex_colours(self) -> None:
        source = Path(__file__).resolve().parents[1] / "minireader" / "ui" / "local_bookshelf_dialog.py"
        found = re.findall(r"(?<![0-9A-Fa-f])#[0-9A-Fa-f]{6}(?![0-9A-Fa-f])", source.read_text(encoding="utf-8"))
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
