"""非模态的「插件管理」对话框。

只通过 ``..qt`` 兼容层使用 Qt，业务状态全部来自 :class:`PluginManager` 的
``records``（与纯 Python 核心层的 ``plugin.json`` / 存储完全一致），界面层不
自己维护任何插件状态。

设计要点：

* **非模态、不冻结主窗口**：主窗用 ``show()`` 打开它；打开期间主窗照常可以
  继续阅读。操作失败只刷新右栏错误详情，不弹模态消息框。
* **跟随主题**：样式表只读 ``ui.theme.PALETTE`` / ``ACTIVE_EXTRAS``，切换主题时
  主窗会调用 :meth:`PluginManagerDialog.apply_theme` 重挂样式。
* **错误隔离**：按钮回调里的 manager 调用都再包一层 try/except——管理器本身
  已保证不抛，界面层再兜底一次，避免槽函数异常打断 Qt 事件循环。
"""

from __future__ import annotations

from ..plugins import (
    STATUS_DISABLED,
    STATUS_DISCOVERED,
    STATUS_ENABLED,
    STATUS_ERROR,
    STATUS_LOADED,
)
from ..modules.installer import ModuleInstaller
from ..modules.sidecar import SidecarHost
from ..qt import (
    QDesktopServices,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QTabWidget,
    Qt,
    QUrl,
    QVBoxLayout,
    QWidget,
)
from . import theme
from .modules_panel import ModulesPanelWidget

#: 状态名到界面中文标签。核心层常量是稳定契约，这里只负责显示。
_STATUS_LABELS = {
    STATUS_DISCOVERED: "未启用",
    STATUS_LOADED: "已加载",
    STATUS_ENABLED: "已启用",
    STATUS_DISABLED: "已禁用",
    STATUS_ERROR: "错误",
}

_SOURCE_LABELS = {"builtin": "内置", "user": "用户"}


def _stylesheet() -> str:
    """对话框样式。

    颜色全部来自当前主题的 ``PALETTE`` / ``ACTIVE_EXTRAS``——不写死任何色值，
    这样白昼与暗色主题下都保持与设置页一致的三层表面（panel / card / field）
    和可读的对比度。
    """
    p = theme.PALETTE
    x = theme.ACTIVE_EXTRAS
    return f"""
    QDialog {{
        background: {p['panel']};
    }}
    QLabel {{
        color: {p['fg']};
        font-size: 13px;
    }}
    QLabel#PageTitle {{
        color: {p['fg']};
        font-size: 15px;
        font-weight: bold;
    }}
    QLabel#Muted {{
        color: {p['muted']};
        font-size: 12px;
    }}
    QLabel#PluginDetailTitle {{
        color: {p['fg']};
        font-size: 15px;
        font-weight: bold;
    }}
    QLabel#PluginSection {{
        color: {p['fg']};
        font-size: 12px;
        font-weight: bold;
    }}
    QLabel#PluginError {{
        color: {p['warn']};
        font-size: 12px;
    }}
    QListWidget#PluginList {{
        background: {p['card']};
        color: {p['fg']};
        border: 1px solid {p['border']};
        border-radius: 6px;
        font-size: 13px;
        outline: none;
        padding: 4px;
    }}
    QListWidget#PluginList::item {{
        color: {p['fg']};
        background: transparent;
        border: none;
        border-left: 3px solid transparent;
        border-radius: 4px;
        margin: 2px 4px;
        padding: 8px 8px 8px 9px;
    }}
    QListWidget#PluginList::item:hover {{
        background: {p['hover']};
    }}
    QListWidget#PluginList::item:selected {{
        background: {p['field']};
        border-left: 3px solid {p['accent']};
    }}
    QScrollArea#PluginDetailScroll {{
        background: transparent;
        border: none;
    }}
    QScrollArea#PluginDetailScroll > QWidget > QWidget {{
        background: transparent;
    }}
    QWidget#PluginDetailBody {{
        background: transparent;
    }}
    QPushButton {{
        background: {p['field']};
        color: {p['fg']};
        border: 1px solid {p['border']};
        border-radius: 4px;
        padding: 6px 16px;
        font-size: 13px;
        min-width: 80px;
        min-height: 32px;
    }}
    QPushButton:hover {{
        background: {p['hover']};
    }}
    QPushButton:pressed {{
        background: {x['pressed_bg']};
    }}
    QPushButton:focus {{
        border: 1px solid {x['focus_border']};
    }}
    QPushButton:disabled {{
        background: {x['disabled_bg']};
        color: {x['disabled_fg']};
        border: 1px solid {x['disabled_border']};
    }}
    QPushButton#PrimaryButton {{
        background: {p['accent']};
        color: {p['bg']};
        border: 1px solid {p['accent']};
        font-weight: bold;
    }}
    QPushButton#PrimaryButton:hover {{
        border: 1px solid {p['fg']};
    }}
    QPushButton#PrimaryButton:disabled {{
        background: {x['primary_disabled_bg']};
        color: {x['primary_disabled_fg']};
        border: 1px solid {x['primary_disabled_bg']};
    }}
    """


class PluginManagerDialog(QDialog):
    """列出已发现插件并执行启用 / 禁用 / 卸载 / 重新扫描。"""

    def __init__(
        self,
        manager,
        parent=None,
        *,
        module_installer: ModuleInstaller | None = None,
        sidecar_host: SidecarHost | None = None,
    ) -> None:
        super().__init__(parent)
        self.manager = manager
        self._selected_id: str | None = None
        self.setWindowTitle("MiniReader 插件管理")
        self.setModal(False)
        self.setMinimumSize(640, 400)
        self.resize(800, 620)
        self.setStyleSheet(_stylesheet())

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("ManagerTabs")
        outer.addWidget(self.tabs)
        self.legacy_page = QWidget(self.tabs)
        self.legacy_page.setObjectName("PluginManagerLegacyPage")
        self.tabs.addTab(self.legacy_page, "插件")
        root = QVBoxLayout(self.legacy_page)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(8)

        title = QLabel("插件管理")
        title.setObjectName("PageTitle")
        root.addWidget(title)
        intro = QLabel(
            "启用或禁用插件不会改动阅读进度和现有设置。插件出错时只影响它自己，"
            "右栏会给出错误详情。"
        )
        intro.setObjectName("Muted")
        intro.setWordWrap(True)
        root.addWidget(intro)

        body = QHBoxLayout()
        body.setSpacing(12)
        root.addLayout(body, 1)

        left = QVBoxLayout()
        left.setSpacing(6)
        self.list = QListWidget()
        self.list.setObjectName("PluginList")
        self.list.setSelectionMode(QListWidget.SingleSelection)
        self.list.currentItemChanged.connect(self._on_selection_changed)
        left.addWidget(self.list, 1)
        self.warnings_label = QLabel("")
        self.warnings_label.setObjectName("Muted")
        self.warnings_label.setWordWrap(True)
        self.warnings_label.setVisible(False)
        left.addWidget(self.warnings_label)
        body.addLayout(left, 4)

        self.scroll = QScrollArea()
        self.scroll.setObjectName("PluginDetailScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        body.addWidget(self.scroll, 5)
        detail_body = QWidget()
        detail_body.setObjectName("PluginDetailBody")
        details = QVBoxLayout(detail_body)
        details.setContentsMargins(4, 2, 8, 2)
        details.setSpacing(6)
        self.scroll.setWidget(detail_body)

        self.detail_title = QLabel("")
        self.detail_title.setObjectName("PluginDetailTitle")
        self.detail_title.setWordWrap(True)
        self.detail_title.setTextFormat(Qt.PlainText)
        details.addWidget(self.detail_title)

        self.detail_meta = QLabel("")
        self.detail_meta.setObjectName("Muted")
        self.detail_meta.setWordWrap(True)
        self.detail_meta.setTextFormat(Qt.PlainText)
        self.detail_meta.setTextInteractionFlags(Qt.TextSelectableByMouse)
        details.addWidget(self.detail_meta)

        self.detail_desc = QLabel("")
        self.detail_desc.setWordWrap(True)
        self.detail_desc.setTextFormat(Qt.PlainText)
        self.detail_desc.setTextInteractionFlags(Qt.TextSelectableByMouse)
        details.addWidget(self.detail_desc)

        self.detail_caps_title = QLabel("能力清单")
        self.detail_caps_title.setObjectName("PluginSection")
        details.addWidget(self.detail_caps_title)
        self.detail_caps = QLabel("")
        self.detail_caps.setObjectName("Muted")
        self.detail_caps.setWordWrap(True)
        self.detail_caps.setTextFormat(Qt.PlainText)
        self.detail_caps.setTextInteractionFlags(Qt.TextSelectableByMouse)
        details.addWidget(self.detail_caps)

        self.error_title = QLabel("错误详情")
        self.error_title.setObjectName("PluginSection")
        details.addWidget(self.error_title)
        self.error_view = QLabel("")
        self.error_view.setObjectName("PluginError")
        self.error_view.setWordWrap(True)
        self.error_view.setTextFormat(Qt.PlainText)
        self.error_view.setTextInteractionFlags(Qt.TextSelectableByMouse)
        details.addWidget(self.error_view)
        details.addStretch(1)

        self.hint_label = QLabel("")
        self.hint_label.setObjectName("Muted")
        self.hint_label.setWordWrap(True)
        self.hint_label.setTextFormat(Qt.PlainText)
        self.hint_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        root.addWidget(self.hint_label)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        root.addLayout(buttons)
        self.open_dir_button = QPushButton("打开插件目录")
        self.open_dir_button.clicked.connect(self._on_open_dir)
        buttons.addWidget(self.open_dir_button)

        self.rescan_button = QPushButton("重新扫描")
        self.rescan_button.clicked.connect(self._on_rescan)
        buttons.addWidget(self.rescan_button)

        buttons.addStretch(1)
        self.unload_button = QPushButton("卸载")
        self.unload_button.setToolTip("卸载已加载的插件（不删除插件文件，仍保留在列表中）")
        self.unload_button.clicked.connect(self._on_unload)
        buttons.addWidget(self.unload_button)

        self.toggle_button = QPushButton("启用")
        self.toggle_button.setObjectName("PrimaryButton")
        self.toggle_button.clicked.connect(self._on_toggle)
        buttons.addWidget(self.toggle_button)

        self.close_button = QPushButton("关闭")
        self.close_button.clicked.connect(self.accept)
        buttons.addWidget(self.close_button)

        self.module_installer = (
            module_installer if module_installer is not None else ModuleInstaller()
        )
        self.sidecar_host = sidecar_host if sidecar_host is not None else SidecarHost()
        self.modules_panel = ModulesPanelWidget(
            self.module_installer,
            self.sidecar_host,
            parent=self.tabs,
        )
        self.modules_page = self.modules_panel
        self.tabs.addTab(self.modules_panel, "独立模块")
        self.modules_tab_index = self.tabs.indexOf(self.modules_panel)
        # Closing the dialog must not leave a download/install worker updating a
        # hidden (or about-to-be-destroyed) panel.  The signal also fires for
        # Esc, the title-bar close button and programmatic accept()/reject().
        self.finished.connect(self._on_finished)

        self._status_message = ""
        self.refresh()

    # ------------------------------------------------------------------
    # public API used by the host window
    # ------------------------------------------------------------------
    def apply_theme(self) -> None:
        """Re-apply the stylesheet for the current theme palette."""
        self.setStyleSheet(_stylesheet())
        panel = getattr(self, "modules_panel", None)
        if panel is not None:
            try:
                panel.apply_theme()
            except RuntimeError:
                pass

    def shutdown_tasks(self) -> None:
        """Detach background module workers before the dialog is discarded."""
        panel = getattr(self, "modules_panel", None)
        if panel is not None:
            panel.shutdown_tasks()

    def _on_finished(self, *_args) -> None:
        self.shutdown_tasks()

    def refresh(self, select_id: str | None = None) -> None:
        """Rebuild the plugin list from ``manager.records`` after any operation."""
        panel = getattr(self, "modules_panel", None)
        if panel is not None:
            try:
                panel.refresh_installed()
            except RuntimeError:
                pass
        wanted = select_id if select_id is not None else self._selected_id
        records = list(self.manager.records.values())
        self.list.blockSignals(True)
        try:
            self.list.clear()
            target_item = None
            for record in records:
                manifest = record.manifest
                status = _STATUS_LABELS.get(record.status, record.status)
                source = _SOURCE_LABELS.get(record.source, record.source)
                item = QListWidgetItem(
                    f"{manifest.name}  v{manifest.version}  ·  {source}  ·  {status}"
                )
                item.setData(Qt.UserRole, manifest.id)
                item.setToolTip(
                    f"{manifest.name} v{manifest.version}（{source}，{status}）"
                )
                self.list.addItem(item)
                if manifest.id == wanted:
                    target_item = item
            if target_item is not None:
                self.list.setCurrentItem(target_item)
            elif self.list.count():
                self.list.setCurrentRow(0)
        finally:
            self.list.blockSignals(False)

        current = self.list.currentItem()
        self._selected_id = current.data(Qt.UserRole) if current is not None else None
        self._refresh_warnings()
        self._refresh_details()
        self._refresh_buttons()

    # ------------------------------------------------------------------
    # internal refresh helpers
    # ------------------------------------------------------------------
    def _record(self):
        if self._selected_id is None:
            return None
        return self.manager.records.get(self._selected_id)

    def _refresh_warnings(self) -> None:
        warnings = list(getattr(self.manager, "warnings", []) or [])
        if warnings:
            shown = "\n".join(f"• {text}" for text in warnings[:4])
            more = f"\n…另有 {len(warnings) - 4} 条提示" if len(warnings) > 4 else ""
            self.warnings_label.setText("扫描提示：\n" + shown + more)
            self.warnings_label.setVisible(True)
        else:
            self.warnings_label.setText("")
            self.warnings_label.setVisible(False)

    def _refresh_details(self) -> None:
        record = self._record()
        if record is None:
            self.detail_title.setText("未发现插件")
            self.detail_meta.setText("")
            self.detail_desc.setText("")
            self.detail_caps.setText("无")
            self.error_title.setVisible(False)
            self.error_view.setVisible(False)
            self.error_view.setText("")
            self.hint_label.setText(
                "还没有安装插件。把带有 plugin.json 的插件文件夹放进下面的目录，"
                f"然后点「重新扫描」：\n{self.manager.user_dir}"
            )
            return

        manifest = record.manifest
        status = _STATUS_LABELS.get(record.status, record.status)
        source = _SOURCE_LABELS.get(record.source, record.source)
        self.detail_title.setText(f"{manifest.name}  v{manifest.version}")
        meta_lines = [
            f"标识：{manifest.id}",
            f"作者：{manifest.author or '未注明'}",
            f"状态：{status}（来源：{source}）",
            f"最低宿主版本：{manifest.min_app_version}",
            f"目录：{record.path}",
        ]
        self.detail_meta.setText("\n".join(meta_lines))
        self.detail_desc.setText(manifest.description or "（插件没有填写描述）")
        caps = list(manifest.capabilities)
        self.detail_caps.setText("、".join(caps) if caps else "未声明额外能力")
        error_text = (record.error or "").strip()
        if error_text:
            self.error_title.setVisible(True)
            self.error_view.setVisible(True)
            self.error_view.setText(error_text)
        else:
            self.error_title.setVisible(False)
            self.error_view.setVisible(False)
            self.error_view.setText("")
        self.hint_label.setText(self._status_message)

    def _refresh_buttons(self) -> None:
        record = self._record()
        self.toggle_button.setEnabled(record is not None)
        if record is None:
            self.toggle_button.setText("启用")
            self.unload_button.setEnabled(False)
            return
        if record.status == STATUS_ENABLED:
            self.toggle_button.setText("禁用")
            self.toggle_button.setToolTip("停用该插件，收起它注册的入口")
        elif record.status == STATUS_ERROR:
            self.toggle_button.setText("重试启用")
            self.toggle_button.setToolTip("修正问题后重新加载并启用该插件")
        else:
            self.toggle_button.setText("启用")
            self.toggle_button.setToolTip("加载并启用该插件")
        self.unload_button.setEnabled(record.instance is not None)

    def _set_status(self, message: str) -> None:
        self._status_message = message
        self.hint_label.setText(message)

    # ------------------------------------------------------------------
    # slots
    # ------------------------------------------------------------------
    def _on_selection_changed(self, current, _previous=None) -> None:
        self._selected_id = current.data(Qt.UserRole) if current is not None else None
        self._refresh_details()
        self._refresh_buttons()

    def _on_toggle(self) -> None:
        record = self._record()
        if record is None:
            return
        pid = record.manifest.id
        name = record.manifest.name
        try:
            if record.status == STATUS_ENABLED:
                result = self.manager.disable_plugin(pid)
                if result.status == STATUS_ERROR:
                    self._set_status(f"「{name}」禁用时出错，已隔离；详见右栏错误详情。")
                else:
                    self._set_status(f"已禁用「{name}」。")
            else:
                result = self.manager.enable_plugin(pid)
                if result.status == STATUS_ERROR:
                    self._set_status(f"「{name}」启用失败；已隔离并保持其他插件可用。详见右栏错误详情。")
                else:
                    self._set_status(f"已启用「{name}」。")
        except Exception as exc:  # noqa: BLE001 - UI slot must never crash the host
            self._set_status(f"操作失败：{type(exc).__name__}: {exc}")
        finally:
            self.refresh(select_id=pid)

    def _on_unload(self) -> None:
        record = self._record()
        if record is None:
            return
        pid = record.manifest.id
        name = record.manifest.name
        try:
            result = self.manager.unload_plugin(pid)
            if result.status == STATUS_ERROR:
                self._set_status(f"「{name}」卸载时出错，已隔离；详见右栏错误详情。")
            else:
                self._set_status(f"已卸载「{name}」（仍保留在列表中，可再次启用）。")
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"卸载失败：{type(exc).__name__}: {exc}")
        finally:
            self.refresh(select_id=pid)

    def _on_rescan(self) -> None:
        previous = self._selected_id
        try:
            records = self.manager.discover()
            self._set_status(f"扫描完成，共发现 {len(records)} 个插件。")
        except Exception as exc:  # noqa: BLE001 - discover is guarded, belt and braces
            self._set_status(f"扫描失败：{type(exc).__name__}: {exc}")
        finally:
            self.refresh(select_id=previous)

    def _on_open_dir(self) -> None:
        try:
            user_dir = self.manager.user_dir
            user_dir.mkdir(parents=True, exist_ok=True)
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(user_dir)))
            if opened:
                self._set_status(f"已在文件管理器中打开：{user_dir}")
            else:
                self._set_status(f"无法自动打开文件管理器，请手动访问：{user_dir}")
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"打开目录失败：{type(exc).__name__}: {exc}")
