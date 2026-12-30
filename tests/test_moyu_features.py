"""上班摸鱼安全三件套测试：防截图/投屏、鼠标穿透、工作伪装视图。

所有 Win32 原生调用在单元层用假 user32 / mock 驱动；窗口层在 offscreen 下用
WindowTestCase 的 APPDATA 沙箱运行，绝不触碰真实 %APPDATA% 配置。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from minireader import win32  # noqa: E402
from minireader.core.book_base import KIND_COMIC  # noqa: E402
from minireader.disguise import (  # noqa: E402
    DISGUISE_CODE,
    DISGUISE_LOG,
    DISGUISE_OFF,
    DISGUISE_WINDOW_TITLES,
)
from minireader.qt import QApplication  # noqa: E402
from minireader.storage import DEFAULT_SETTINGS, Library, ProgressStore, Settings  # noqa: E402
from minireader.ui.settings_dialog import SettingsDialog  # noqa: E402
from minireader.ui.tray import TrayIcon  # noqa: E402
from minireader.ui.window import MiniWindow  # noqa: E402
from tests.test_ui_offscreen import WindowTestCase, make_book  # noqa: E402

_app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------------------
# win32 层（纯 mock，绝不触碰真实窗口句柄）
# ---------------------------------------------------------------------------

class TestCaptureProtectionWin32(unittest.TestCase):
    def _patch_layer(self, fake_fn):
        return mock.patch.multiple(
            win32,
            IS_WINDOWS=True,
            _user32=object(),
            _set_display_affinity=fake_fn,
        )

    def test_constants_match_windows_sdk(self) -> None:
        self.assertEqual(win32.WDA_NONE, 0)
        self.assertEqual(win32.WDA_MONITOR, 0x1)
        self.assertEqual(win32.WDA_EXCLUDEFROMCAPTURE, 0x11)
        self.assertEqual(win32.WS_EX_TRANSPARENT, 0x00000020)

    def test_excluded_mode_preferred_over_black_box(self) -> None:
        calls = []

        def fake(hwnd, flag):
            calls.append((hwnd, flag))
            return True

        with self._patch_layer(fake):
            self.assertEqual(win32.set_capture_protection(1234, True), "excluded")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0].value, 1234)
        self.assertEqual(calls[0][1], win32.WDA_EXCLUDEFROMCAPTURE)

    def test_falls_back_to_black_box_on_older_windows(self) -> None:
        def fake(hwnd, flag):
            return flag == win32.WDA_MONITOR

        with self._patch_layer(fake):
            self.assertEqual(win32.set_capture_protection(1234, True), "black")

    def test_disable_and_failure_paths_return_documented_strings(self) -> None:
        with self._patch_layer(lambda h, f: True):
            self.assertEqual(win32.set_capture_protection(1234, False), "off")
        with self._patch_layer(lambda h, f: False):
            self.assertEqual(win32.set_capture_protection(1234, True), "unsupported")
            self.assertEqual(win32.set_capture_protection(1234, False), "unsupported")
        with self._patch_layer(None):
            self.assertEqual(win32.set_capture_protection(1234, True), "unsupported")
        with self._patch_layer(lambda h, f: (_ for _ in ()).throw(RuntimeError("boom"))):
            self.assertEqual(win32.set_capture_protection(1234, True), "unsupported")
        for bad in (None, 0, -1):
            self.assertEqual(win32.set_capture_protection(bad, True), "unsupported")


class TestMousePassthroughWin32(unittest.TestCase):
    def _run_with_style(self, initial: int, enabled: bool):
        state = {"ex": initial}
        pos_calls = []

        def get_long(hwnd, index):
            return state["ex"]

        def set_long(hwnd, index, value):
            state["ex"] = value
            return initial

        class _User32:
            @staticmethod
            def SetWindowPos(hwnd, after, x, y, w, h, flags):
                pos_calls.append(flags)
                return True

        with mock.patch.multiple(
            win32,
            IS_WINDOWS=True,
            _user32=_User32(),
            _get_long=get_long,
            _set_long=set_long,
        ):
            ok = win32.set_mouse_passthrough(4321, enabled)
        return ok, state["ex"], pos_calls

    def test_enable_sets_transparent_and_layered_and_frames_changed(self) -> None:
        ok, ex, pos = self._run_with_style(win32.WS_EX_TOOLWINDOW, True)
        self.assertTrue(ok)
        self.assertTrue(ex & win32.WS_EX_TRANSPARENT)
        self.assertTrue(ex & win32.WS_EX_LAYERED)
        self.assertTrue(ex & win32.WS_EX_TOOLWINDOW, "原有工具窗口样式不能被清掉")
        self.assertTrue(pos and (pos[0] & win32.SWP_FRAMECHANGED))

    def test_disable_clears_transparent_but_preserves_layered_for_opacity(self) -> None:
        initial = win32.WS_EX_LAYERED | win32.WS_EX_TRANSPARENT
        ok, ex, _ = self._run_with_style(initial, False)
        self.assertTrue(ok)
        self.assertFalse(ex & win32.WS_EX_TRANSPARENT)
        self.assertTrue(ex & win32.WS_EX_LAYERED)

    def test_off_windows_or_exception_returns_false(self) -> None:
        with mock.patch.object(win32, "IS_WINDOWS", False):
            self.assertFalse(win32.set_mouse_passthrough(123, True))

        def boom(*_a):
            raise RuntimeError("win32 failure")

        with mock.patch.multiple(
            win32, IS_WINDOWS=True, _user32=object(), _get_long=boom, _set_long=boom
        ):
            self.assertFalse(win32.set_mouse_passthrough(123, True))


# ---------------------------------------------------------------------------
# Settings 持久化与设置对话框
# ---------------------------------------------------------------------------

class TestCaptureSettingsPersistence(unittest.TestCase):
    def test_default_and_bool_clamp(self) -> None:
        self.assertFalse(Settings().capture_protection)
        for raw, expected in (("false", False), ("0", False), ("true", True), (1, True), (0, False)):
            s = Settings(capture_protection=raw)
            s.clamp()
            self.assertEqual(s.capture_protection, expected)

    def test_new_hotkey_fields_default_unbound(self) -> None:
        self.assertEqual(Settings().hotkey_passthrough, "")
        self.assertEqual(Settings().hotkey_work_disguise, "")
        # 会话开关本身绝不作为 Settings 字段落盘。
        for forbidden in ("mouse_passthrough", "work_disguise_mode", "passthrough_on"):
            self.assertNotIn(forbidden, DEFAULT_SETTINGS)

    def test_settings_dialog_round_trip(self) -> None:
        _ = _app
        s = Settings(capture_protection=True)
        dlg = SettingsDialog(s)
        try:
            self.assertTrue(dlg.capture_check.isChecked())
            dlg.capture_check.setChecked(False)
            out = dlg.apply_to(Settings())
            self.assertFalse(out.capture_protection)
            dlg.capture_check.setChecked(True)
            out = dlg.apply_to(out)
            self.assertTrue(out.capture_protection)
            dlg.capture_check.setChecked(True)
            dlg._restore_defaults()
            self.assertFalse(dlg.capture_check.isChecked())
        finally:
            dlg.close()
            dlg.deleteLater()
        _app.processEvents()


# ---------------------------------------------------------------------------
# MiniWindow 集成测试（继承 WindowTestCase 的 APPDATA 沙箱）
# ---------------------------------------------------------------------------

class TestMoyuWindowFeatures(WindowTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.chapters_path = self.tmp / "work_novel.txt"
        parts = []
        for i in range(5):
            # 正文标记不能写成“第X章…”开头：分章正则会把那一行当新标题（实测踩过）。
            parts.append(
                f"第{i}章 职场测试标题{i}\n\n"
                f"【正文标记{i}】张三推开窗户，同事正在讨论项目排期，他把笔记本屏幕转了一个角度。\n\n"
                + "窗外的梧桐树影落在键盘上，风一吹就晃个不停，像一串跳动的字符。" * 80
                + "\n"
            )
        self.chapters_path.write_text("\n".join(parts), encoding="utf-8")

    # -- 防截图 / 防投屏 ----------------------------------------------------

    def test_apply_capture_protection_calls_win32_and_records_status(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window.settings.capture_protection = True
        with mock.patch.object(win32, "set_capture_protection", return_value="excluded") as m:
            result = window.apply_capture_protection()
        self.assertEqual(result, "excluded")
        m.assert_called_with(win32.hwnd_of(window), True)
        self.assertEqual(window._capture_protection_state, "excluded")

    def test_toggle_capture_protection_persists_and_tray_stays_in_sync(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        tray = TrayIcon(title="测试托盘")
        self.addCleanup(tray.shutdown)
        window.attach_tray(tray)
        with mock.patch.object(win32, "set_capture_protection", return_value="excluded"):
            self.assertFalse(window.settings.capture_protection)
            window.toggle_capture_protection()
            self.assertTrue(window.settings.capture_protection)
            self.assertTrue(Settings.load(window._settings_path).capture_protection)
            self.assertTrue(tray._capture_protection_action.isChecked())
            window.toggle_capture_protection()
            self.assertFalse(window.settings.capture_protection)
            self.assertFalse(tray._capture_protection_action.isChecked())

    def test_win_id_change_reapplies_capture_and_passthrough_even_without_hotkeys(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        self.assertIsNone(window.hotkeys)
        window.settings.capture_protection = True
        window._boss_available = True  # 提供穿透开启所需的恢复路径
        with mock.patch.object(win32, "set_capture_protection", return_value="excluded") as m_cap, \
             mock.patch.object(win32, "set_mouse_passthrough", return_value=True) as m_pt:
            self.assertTrue(window._set_mouse_passthrough(True, announce=False))
            m_cap.reset_mock()
            window._win_id_rebind_pending = True
            window._handle_win_id_change()
            self.assertTrue(m_cap.called)
            # 穿透开启期间（窗口每次样式重断言都传 True）句柄重建后也补了 True。
            self.assertTrue(any(c.args[1] is True for c in m_pt.call_args_list))

    # -- 鼠标穿透 ------------------------------------------------------------

    def test_passthrough_refused_without_any_recovery_path(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window.tray = None
        window._boss_available = False
        window._passthrough_hotkey_available = False
        with mock.patch.object(win32, "set_mouse_passthrough", return_value=True) as m:
            self.assertFalse(window.set_mouse_passthrough(True))
            m.assert_not_called()
        self.assertFalse(window.is_mouse_passthrough())
        self.assertTrue(window.warn_label.text(), "拒绝开启时要说清楚原因")

    def test_passthrough_with_tray_and_tray_present_restores_mouse(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        tray = TrayIcon(title="穿透测试托盘")
        self.addCleanup(tray.shutdown)
        window.attach_tray(tray)
        with mock.patch.object(win32, "set_mouse_passthrough", return_value=True):
            self.assertTrue(window.set_mouse_passthrough(True))
            self.assertTrue(window.is_mouse_passthrough())
            self.assertIn("点此恢复", tray._passthrough_action.text())
            # 点托盘图标（present_window）是恢复路径之一：必须顺带关掉穿透。
            window.present_window()
            self.assertFalse(window.is_mouse_passthrough())
            self.assertNotIn("点此恢复", tray._passthrough_action.text())

    def test_passthrough_exits_on_boss_hide_and_stealth_mode(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window._boss_available = True
        with mock.patch.object(win32, "set_mouse_passthrough", return_value=True):
            self.assertTrue(window.set_mouse_passthrough(True))
            window.hide_to_boss()
            self.assertFalse(window.is_mouse_passthrough())
            self.assertTrue(window.boss_hidden)
            window.show_from_boss()
            self.assertFalse(window.is_mouse_passthrough())

            self.assertTrue(window.set_mouse_passthrough(True))
            window.toggle_stealth_mode()  # _boss_available=True，允许进入隐私模式
            self.assertFalse(window.is_mouse_passthrough())
            self.assertTrue(window._stealth_mode)
            window._leave_stealth_mode()
            self.assertFalse(window.is_mouse_passthrough())

    def test_passthrough_hotkey_tracks_registration_and_auto_releases_when_lost(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window.tray = None
        window._boss_available = False
        window.update_boss_capability({"hotkey_passthrough": (True, "ok")})
        self.assertTrue(window.can_passthrough())
        with mock.patch.object(win32, "set_mouse_passthrough", return_value=True):
            self.assertTrue(window.set_mouse_passthrough(True))
            # 热键后来失效（例如被别的软件抢占后重注册失败），穿透必须自动解除。
            window.update_boss_capability({"hotkey_passthrough": (False, "被占用")})
            self.assertFalse(window.is_mouse_passthrough())

    def test_win32_failure_leaves_passthrough_off(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window._boss_available = True
        with mock.patch.object(win32, "set_mouse_passthrough", return_value=False):
            self.assertFalse(window.set_mouse_passthrough(True))
        self.assertFalse(window.is_mouse_passthrough())

    def test_mouse_leave_hide_is_suppressed_during_passthrough(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window._boss_available = True
        window.settings.mouse_leave_hide = True
        with mock.patch.object(win32, "set_mouse_passthrough", return_value=True):
            self.assertTrue(window.set_mouse_passthrough(True))
            window._schedule_leave_hide()
            self.assertFalse(window._leave_hide_timer.isActive())
            opacity_before = window.windowOpacity()
            window._apply_leave_hide()
            self.assertEqual(window.windowOpacity(), opacity_before)

    def test_real_tray_menu_toggles_passthrough_and_disguise(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        tray = TrayIcon(title="菜单联动托盘")
        self.addCleanup(tray.shutdown)
        window.attach_tray(tray)
        with mock.patch.object(win32, "set_mouse_passthrough", return_value=True):
            tray._passthrough_action.trigger()
            self.assertTrue(window.is_mouse_passthrough())
            tray._passthrough_action.trigger()
            self.assertFalse(window.is_mouse_passthrough())
        disguise_items = tray._disguise_actions
        disguise_items["log"].trigger()
        self.assertEqual(window.work_disguise_mode(), DISGUISE_LOG)
        disguise_items["off"].trigger()
        self.assertEqual(window.work_disguise_mode(), DISGUISE_OFF)

    # -- 工作伪装视图 --------------------------------------------------------

    def test_log_disguise_masks_three_titles_and_keeps_real_reader_untouched(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window.show()
        _app.processEvents()
        reader_before = window.reader
        plain_before = window._text_reader.toPlainText()
        stack_index = window._reader_stack.currentIndex()

        self.assertTrue(window.set_work_disguise(DISGUISE_LOG))
        self.assertEqual(window.work_disguise_mode(), DISGUISE_LOG)
        self.assertFalse(window._disguise_view.isHidden())
        self.assertIn("【正文标记0】", window._disguise_view.toPlainText())

        # 三层标题全部脱敏：OS 标题、窗口方法 window_title()、顶栏 label、底栏摘要。
        self.assertEqual(window.windowTitle(), DISGUISE_WINDOW_TITLES[DISGUISE_LOG])
        self.assertEqual(window.window_title(), DISGUISE_WINDOW_TITLES[DISGUISE_LOG])
        self.assertEqual(window.title_label.text(), "server.log")
        self.assertNotIn("职场测试标题", window.status_label.text())

        # 底层阅读器与栈索引一个字没动。
        self.assertIs(window.reader, reader_before)
        self.assertEqual(window._text_reader.toPlainText(), plain_before)
        self.assertEqual(window._reader_stack.currentIndex(), stack_index)

    def test_cycle_and_exit_restores_original_titles_and_content(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window.show()
        original_title = window.window_title()
        original_label = window.title_label.text()

        window.toggle_work_disguise()  # -> log
        self.assertEqual(window.work_disguise_mode(), DISGUISE_LOG)
        window.toggle_work_disguise()  # -> code
        self.assertEqual(window.work_disguise_mode(), DISGUISE_CODE)
        self.assertIn("def run_pipeline(", window._disguise_view.toPlainText())
        self.assertIn("【正文标记0】", window._disguise_view.toPlainText())
        self.assertEqual(window.windowTitle(), DISGUISE_WINDOW_TITLES[DISGUISE_CODE])
        self.assertEqual(window.title_label.text(), "pipeline.py")

        window.toggle_work_disguise()  # -> off
        self.assertEqual(window.work_disguise_mode(), DISGUISE_OFF)
        self.assertTrue(window._disguise_view.isHidden())
        self.assertEqual(window.windowTitle(), original_title)
        self.assertEqual(window.window_title(), original_title)
        self.assertEqual(window.title_label.text(), original_label)
        self.assertIn("第0章", window.status_label.text())

    def test_stepping_chapter_updates_disguise_text(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window.set_work_disguise(DISGUISE_LOG)
        self.assertIn("【正文标记0】", window._disguise_view.toPlainText())
        window.step_chapter(1)
        self.assertIn("【正文标记1】", window._disguise_view.toPlainText())
        self.assertNotIn("【正文标记0】", window._disguise_view.toPlainText())

    def test_user_custom_disguise_title_wins_over_mode_title(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window.settings.disguise_title = "季度财报汇总.xlsx"
        window.set_work_disguise(DISGUISE_CODE)
        self.assertEqual(window.windowTitle(), "季度财报汇总.xlsx")
        self.assertEqual(window.title_label.text(), "pipeline.py")
        window.set_work_disguise(DISGUISE_OFF)
        self.assertEqual(window.windowTitle(), "季度财报汇总.xlsx")

    def test_exit_disguise_carries_relative_position_back_to_reader(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window.resize(480, 380)
        _app.processEvents()
        window.set_work_disguise(DISGUISE_LOG)
        _app.processEvents()
        bar = window._disguise_view.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        bar.setValue(int(bar.maximum() * 0.6))
        ratio = bar.value() / bar.maximum()
        window.set_work_disguise(DISGUISE_OFF)
        reader_bar = window.reader.scrollbar()
        self.assertIsNotNone(reader_bar)
        self.assertAlmostEqual(reader_bar.value() / max(1, reader_bar.maximum()), ratio, delta=0.05)

    def test_comic_book_refuses_work_disguise(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        original_book = window.book
        window.book = SimpleNamespace(kind=KIND_COMIC)
        try:
            self.assertFalse(window.set_work_disguise(DISGUISE_LOG))
            self.assertEqual(window.work_disguise_mode(), DISGUISE_OFF)
        finally:
            window.book = original_book

    def test_reload_and_load_path_do_not_leak_book_title_while_disguised(self) -> None:
        window = self.make_window(path=str(self.chapters_path))
        window.set_work_disguise(DISGUISE_LOG)
        self.assertTrue(window.load_path(str(self.chapters_path), chapter=2))
        self.assertEqual(window.title_label.text(), "server.log")
        self.assertIn("【正文标记2】", window._disguise_view.toPlainText())
        window.reload_current_chapter()
        self.assertEqual(window.title_label.text(), "server.log")

    def test_hotkey_actions_dispatch_to_real_window_methods(self) -> None:
        from minireader.__main__ import hotkey_actions

        window = self.make_window(path=str(self.chapters_path))
        window._boss_available = True
        actions = hotkey_actions(window, window.settings)
        self.assertIn("hotkey_passthrough", actions)
        self.assertIn("hotkey_work_disguise", actions)
        actions["hotkey_work_disguise"]()
        self.assertEqual(window.work_disguise_mode(), DISGUISE_LOG)
        actions["hotkey_work_disguise"]()
        self.assertEqual(window.work_disguise_mode(), DISGUISE_CODE)
        with mock.patch.object(win32, "set_mouse_passthrough", return_value=True):
            actions["hotkey_passthrough"]()
            self.assertTrue(window.is_mouse_passthrough())
            actions["hotkey_passthrough"]()
            self.assertFalse(window.is_mouse_passthrough())


if __name__ == "__main__":
    unittest.main()
