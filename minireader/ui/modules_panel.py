"""「独立模块」面板：安装、更新与启停 ``minireader.modules`` sidecar。

界面只做编排：文件校验、下载、安装与进程协议全部由纯 Python 的
``ModuleInstaller`` / ``SidecarHost`` 完成。列表操作交给守护工作线程，结果
经 Qt 信号回到 GUI 线程；安装入口、按钮状态和错误提示都留在主线程更新。
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading

from ..modules.installer import ModuleInstaller
from ..modules.manifest import DEFAULT_MODULES_INDEX_URL, ModuleIndexEntry, is_compatible
from ..modules.sidecar import SidecarHost
from ..qt import (
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    Qt,
    QVBoxLayout,
    QWidget,
)
from . import theme

logger = logging.getLogger(__name__)


def _stylesheet() -> str:
    p = theme.PALETTE
    x = theme.ACTIVE_EXTRAS
    return f"""
    QWidget#ModulesPanel {{
        background: {p['panel']};
    }}
    QLabel#ModulesTitle {{
        color: {p['fg']};
        font-size: 15px;
        font-weight: bold;
    }}
    QLabel#ModulesSection {{
        color: {p['fg']};
        font-size: 12px;
        font-weight: bold;
    }}
    QLabel#ModulesMuted {{
        color: {p['muted']};
        font-size: 12px;
    }}
    QLabel#ModulesError {{
        color: {p['warn']};
        font-size: 12px;
    }}
    QLabel#ModulesStatus {{
        color: {p['fg']};
        font-size: 12px;
    }}
    QListWidget#ModulesList, QListWidget#ModulesInstalledList,
    QListWidget#ModulesOnlineList {{
        background: {p['card']};
        color: {p['fg']};
        border: 1px solid {p['border']};
        border-radius: 6px;
        padding: 4px;
        outline: none;
    }}
    QListWidget#ModulesInstalledList::item, QListWidget#ModulesOnlineList::item {{
        padding: 5px 6px;
    }}
    QListWidget#ModulesInstalledList::item:selected, QListWidget#ModulesOnlineList::item:selected {{
        background: {x['selection_bg']};
        color: {p['fg']};
    }}
    QLineEdit {{
        background: {p['field']};
        color: {p['fg']};
        border: 1px solid {p['border']};
        border-radius: 5px;
        padding: 4px 6px;
        selection-background-color: {x['selection_bg']};
    }}
    QPushButton {{
        background: {p['field']};
        color: {p['fg']};
        border: 1px solid {p['border']};
        border-radius: 5px;
        padding: 5px 10px;
    }}
    QPushButton:hover {{
        background: {p['hover']};
        border-color: {p['accent']};
    }}
    QPushButton:disabled {{
        color: {x['disabled_fg']};
        background: {x['disabled_bg']};
        border-color: {x['disabled_border']};
    }}
    QCheckBox {{
        color: {p['fg']};
        font-size: 12px;
    }}
    QProgressBar {{
        background: {p['field']};
        color: {p['fg']};
        border: 1px solid {p['border']};
        border-radius: 4px;
        text-align: center;
        min-height: 16px;
    }}
    QProgressBar::chunk {{
        background: {p['accent']};
        border-radius: 3px;
    }}
    """


class ModulesPanelWidget(QWidget):
    """独立模块管理页，可独立实例化，也可嵌入 :class:`PluginManagerDialog`。"""

    from ..qt import Signal as _Signal

    _task_progress = _Signal(int, int, int)
    _task_finished = _Signal(int, str, object)

    def __init__(
        self,
        installer: ModuleInstaller | None = None,
        sidecar_host: SidecarHost | None = None,
        *,
        index_url: str | None = None,
        allow_insecure_loopback: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ModulesPanel")
        self.installer = installer if installer is not None else ModuleInstaller()
        self.sidecar_host = sidecar_host if sidecar_host is not None else SidecarHost()
        self.index_url = str(index_url or DEFAULT_MODULES_INDEX_URL)
        self.allow_insecure_loopback = bool(allow_insecure_loopback)
        self._online_index = None
        self._tasks: dict[int, tuple[str, object]] = {}
        self._next_task_id = 0
        self._closed = False
        self._last_progress = (0, 0)
        self._build_ui()
        self.apply_theme()
        self._task_progress.connect(self._on_task_progress)
        self._task_finished.connect(self._on_task_finished)
        self.refresh_installed()

    # -- construction -----------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(7)

        title = QLabel("独立模块", self)
        title.setObjectName("ModulesTitle")
        hint = QLabel(
            "模块是独立进程；安装或移除模块不会改动阅读器本体。请只安装可信来源的模块。",
            self,
        )
        hint.setObjectName("ModulesMuted")
        hint.setWordWrap(True)
        root.addWidget(title)
        root.addWidget(hint)

        installed_title = QLabel("已安装模块", self)
        installed_title.setObjectName("ModulesSection")
        root.addWidget(installed_title)
        self.installed_list = QListWidget(self)
        self.installed_list.setObjectName("ModulesInstalledList")
        self.installed_list.setMinimumHeight(74)
        self.installed_list.setMaximumHeight(112)
        self.installed_list.currentItemChanged.connect(self._on_installed_selection)
        root.addWidget(self.installed_list)

        self.installed_detail_label = QLabel("尚未安装模块。", self)
        self.installed_detail_label.setObjectName("ModulesMuted")
        self.installed_detail_label.setWordWrap(True)
        root.addWidget(self.installed_detail_label)

        installed_actions = QHBoxLayout()
        installed_actions.setSpacing(6)
        self.start_button = QPushButton("启动", self)
        self.start_button.setObjectName("ModulesStartButton")
        self.stop_button = QPushButton("停止", self)
        self.stop_button.setObjectName("ModulesStopButton")
        self.open_ui_button = QPushButton("打开界面", self)
        self.open_ui_button.setObjectName("ModulesOpenUiButton")
        self.standalone_button = QPushButton("独立启动", self)
        self.standalone_button.setObjectName("ModulesRunStandaloneButton")
        for button in (
            self.start_button,
            self.stop_button,
            self.open_ui_button,
            self.standalone_button,
        ):
            button.setEnabled(False)
            installed_actions.addWidget(button)
        installed_actions.addStretch(1)
        root.addLayout(installed_actions)
        self.start_button.clicked.connect(self.start_selected_module)
        self.stop_button.clicked.connect(self.stop_selected_module)
        self.open_ui_button.clicked.connect(self.open_selected_ui)
        self.standalone_button.clicked.connect(self.run_selected_standalone)

        self.delete_data_checkbox = QCheckBox(
            "卸载时同时删除用户数据 plugin_data/<模块 ID>/（默认保留；勾选后不可恢复）", self
        )
        self.delete_data_checkbox.setObjectName("ModulesDeleteDataCheckBox")
        self.delete_data_checkbox.setChecked(False)
        root.addWidget(self.delete_data_checkbox)
        self.uninstall_button = QPushButton("卸载所选模块", self)
        self.uninstall_button.setObjectName("ModulesUninstallButton")
        self.uninstall_button.setEnabled(False)
        self.uninstall_button.clicked.connect(self.uninstall_selected_module)
        root.addWidget(self.uninstall_button, 0, Qt.AlignLeft)

        line = QFrame(self)
        line.setFrameShape(QFrame.HLine)
        line.setFrameShadow(QFrame.Sunken)
        root.addWidget(line)

        local_title = QLabel("从本地 ZIP 安装或更新", self)
        local_title.setObjectName("ModulesSection")
        root.addWidget(local_title)
        zip_row = QHBoxLayout()
        zip_row.setSpacing(6)
        self.zip_path_edit = QLineEdit(self)
        self.zip_path_edit.setObjectName("ModulesZipPath")
        self.zip_path_edit.setPlaceholderText("选择或输入模块 .zip 文件路径")
        zip_row.addWidget(self.zip_path_edit, 1)
        self.browse_zip_button = QPushButton("浏览…", self)
        self.browse_zip_button.setObjectName("ModulesBrowseZipButton")
        zip_row.addWidget(self.browse_zip_button)
        root.addLayout(zip_row)
        hash_row = QHBoxLayout()
        hash_row.setSpacing(6)
        hash_label = QLabel("SHA-256（可选）", self)
        hash_label.setObjectName("ModulesMuted")
        hash_row.addWidget(hash_label)
        self.sha256_edit = QLineEdit(self)
        self.sha256_edit.setObjectName("ModulesZipSha256")
        self.sha256_edit.setPlaceholderText("留空则按所选本地文件现算校验值；请只安装可信文件")
        hash_row.addWidget(self.sha256_edit, 1)
        self.install_local_button = QPushButton("安装本地模块", self)
        self.install_local_button.setObjectName("ModulesInstallLocalButton")
        hash_row.addWidget(self.install_local_button)
        root.addLayout(hash_row)
        self.browse_zip_button.clicked.connect(self.browse_zip)
        self.install_local_button.clicked.connect(self.install_local_zip)

        online_title = QLabel("在线模块", self)
        online_title.setObjectName("ModulesSection")
        root.addWidget(online_title)
        index_row = QHBoxLayout()
        index_row.setSpacing(6)
        index_label = QLabel("索引地址", self)
        index_label.setObjectName("ModulesMuted")
        index_row.addWidget(index_label)
        self.online_index_edit = QLineEdit(self.index_url, self)
        self.online_index_edit.setObjectName("ModulesIndexUrl")
        self.online_index_edit.textChanged.connect(self._on_index_url_changed)
        index_row.addWidget(self.online_index_edit, 1)
        self.refresh_online_button = QPushButton("刷新列表", self)
        self.refresh_online_button.setObjectName("ModulesRefreshIndexButton")
        self.refresh_online_button.clicked.connect(self.refresh_online_index)
        index_row.addWidget(self.refresh_online_button)
        root.addLayout(index_row)
        self.online_list = QListWidget(self)
        self.online_list.setObjectName("ModulesOnlineList")
        self.online_list.setMinimumHeight(76)
        self.online_list.setMaximumHeight(122)
        self.online_list.currentItemChanged.connect(self._on_online_selection)
        self.online_list.itemDoubleClicked.connect(lambda _item: self.install_online_selected())
        root.addWidget(self.online_list)
        online_actions = QHBoxLayout()
        self.online_status_label = QLabel("点击「刷新列表」获取可安装或可更新的模块。", self)
        self.online_status_label.setObjectName("ModulesMuted")
        self.online_status_label.setWordWrap(True)
        online_actions.addWidget(self.online_status_label, 1)
        self.install_online_button = QPushButton("安装所选模块", self)
        self.install_online_button.setObjectName("ModulesInstallOnlineButton")
        self.install_online_button.setEnabled(False)
        self.install_online_button.clicked.connect(self.install_online_selected)
        online_actions.addWidget(self.install_online_button)
        root.addLayout(online_actions)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setObjectName("ModulesProgressBar")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        root.addWidget(self.progress_bar)
        self.status_label = QLabel("就绪。", self)
        self.status_label.setObjectName("ModulesStatus")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)
        self.error_label = QLabel("", self)
        self.error_label.setObjectName("ModulesError")
        self.error_label.setWordWrap(True)
        root.addWidget(self.error_label)

        # 稳定别名：外部界面/测试用这些名称读取或注入。
        self.module_status_label = self.status_label
        self.module_error_label = self.error_label
        self.installed_modules_list = self.installed_list
        self.online_modules_list = self.online_list
        self.online_index_url_edit = self.online_index_edit
        self.install_online_button.setText("安装所选模块")

    # -- theme ------------------------------------------------------------
    def apply_theme(self) -> None:
        self.setStyleSheet(_stylesheet())
        if hasattr(self, "progress_bar"):
            self.progress_bar.setStyleSheet("")

    # -- state helpers ----------------------------------------------------
    @property
    def is_busy(self) -> bool:
        return bool(self._tasks)

    @property
    def last_progress(self) -> tuple[int, int]:
        return self._last_progress

    def _set_status(self, text: str) -> None:
        self.status_label.setText(str(text))

    def _set_error(self, text: str = "") -> None:
        self.error_label.setText(str(text))

    def _clear_error(self) -> None:
        self.error_label.setText("")

    def _online_selection(self) -> ModuleIndexEntry | None:
        item = self.online_list.currentItem()
        if item is None:
            return None
        value = item.data(Qt.UserRole)
        return value if isinstance(value, ModuleIndexEntry) else None

    def _installed_record(self) -> dict | None:
        item = self.installed_list.currentItem()
        if item is None:
            return None
        value = item.data(Qt.UserRole)
        return value if isinstance(value, dict) else None

    def _selected_module_id(self) -> str:
        record = self._installed_record()
        return str(record.get("id") or "") if record is not None else ""

    def _installed_map(self) -> dict[str, dict]:
        result: dict[str, dict] = {}
        try:
            records = self.installer.list_installed()
        except Exception as exc:  # noqa: BLE001 - status collection must not crash the page
            logger.exception("listing installed modules failed")
            self._set_error(f"读取已安装模块失败：{type(exc).__name__}: {exc}")
            return {}
        for rec in records:
            if isinstance(rec, dict) and rec.get("id"):
                result[str(rec["id"])] = rec
        return result

    def _installed_status_text(self, rec: dict) -> str:
        """Return one of the three user-facing runtime states."""
        if rec.get("error"):
            return "错误"
        mid = str(rec.get("id") or "")
        try:
            status = self.sidecar_host.get_status(mid)
        except Exception:  # noqa: BLE001 - status must never take down the page
            logger.exception("reading module status failed for %s", mid)
            return "错误"
        if isinstance(status, dict):
            if status.get("error"):
                return "错误"
            if status.get("running"):
                return "运行中"
        return "未启动"

    # -- installed list ---------------------------------------------------
    def refresh_installed(self, *, select_id: str | None = None) -> None:
        if select_id is None:
            select_id = self._selected_module_id()
        try:
            records = self.installer.list_installed()
        except Exception as exc:  # noqa: BLE001
            records = []
            self._set_error(f"读取已安装模块失败：{type(exc).__name__}: {exc}")
        self.installed_list.blockSignals(True)
        self.installed_list.clear()
        for rec in records:
            if not isinstance(rec, dict):
                continue
            manifest = rec.get("manifest")
            mid = str(rec.get("id") or "")
            name = str(getattr(manifest, "name", "") or mid or "未知模块")
            version = str(getattr(manifest, "version", "") or "")
            error = str(rec.get("error") or "")
            state = self._installed_status_text(rec)
            label = "  ·  ".join(
                part
                for part in (
                    name,
                    f"ID: {mid}" if mid else "",
                    f"v{version}" if version else "",
                    state,
                )
                if part
            )
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, rec)
            if error:
                item.setToolTip(f"{state}：{error}")
            self.installed_list.addItem(item)
            if mid == select_id:
                self.installed_list.setCurrentItem(item)
        if self.installed_list.currentItem() is None and self.installed_list.count():
            self.installed_list.setCurrentRow(0)
        self.installed_list.blockSignals(False)
        self._refresh_installed_details()
        self._refresh_online_actions()

    # 兼容更直白的调用名。
    refresh_installed_modules = refresh_installed
    _refresh_installed = refresh_installed

    def _refresh_installed_details(self) -> None:
        rec = self._installed_record()
        if rec is None:
            self.installed_detail_label.setText("尚未安装模块。")
        else:
            manifest = rec.get("manifest")
            error = str(rec.get("error") or "")
            mid = str(rec.get("id") or "")
            if error:
                self.installed_detail_label.setText(
                    f"ID：{mid}  ·  状态：错误  —  {error}" if mid else f"状态：错误  —  {error}"
                )
            else:
                name = str(getattr(manifest, "name", "") or mid)
                version = str(getattr(manifest, "version", "") or "")
                description = str(getattr(manifest, "description", "") or "")
                state = self._installed_status_text(rec)
                detail = f"{name}  v{version}  ·  ID：{mid}  ·  状态：{state}".strip()
                if description:
                    detail += f" — {description}"
                self.installed_detail_label.setText(detail)
        self._refresh_installed_actions()

    def _refresh_installed_actions(self) -> None:
        rec = self._installed_record()
        manifest = rec.get("manifest") if rec is not None else None
        usable = rec is not None and bool(rec.get("id")) and not bool(rec.get("error")) and manifest is not None
        self.start_button.setEnabled(bool(usable and not self.is_busy))
        self.stop_button.setEnabled(bool(rec is not None and rec.get("id") and not self.is_busy))
        self.open_ui_button.setEnabled(bool(usable and not self.is_busy))
        can_standalone = bool(
            usable
            and tuple(getattr(manifest, "standalone_args", ()) or ())
            and "--host-ipc" not in tuple(getattr(manifest, "standalone_args", ()) or ())
        )
        self.standalone_button.setEnabled(bool(can_standalone and not self.is_busy))
        self.uninstall_button.setEnabled(bool(rec is not None and rec.get("id") and not self.is_busy))

    def _on_installed_selection(self, *_args) -> None:
        self._refresh_installed_details()

    # -- online list ------------------------------------------------------
    def _on_index_url_changed(self, text: str) -> None:
        value = str(text).strip()
        if value:
            self.index_url = value

    def refresh_online_index(self) -> None:
        if self._closed or self.is_busy:
            return
        url = self.index_url
        loopback = self.allow_insecure_loopback

        def work(_progress) -> object:
            return self.installer.fetch_index(
                index_url=url,
                timeout=15,
                allow_insecure_loopback=loopback,
            )

        self._begin_task(
            "index",
            work,
            self._online_index_loaded,
            status="正在读取在线模块索引…",
            show_progress=False,
        )

    refresh_online = refresh_online_index
    _refresh_online = refresh_online_index
    _refresh_online_index = refresh_online_index

    def _online_index_loaded(self, ok: bool, value) -> None:
        if not ok:
            self._online_index = None
            self.online_list.clear()
            self.online_status_label.setText("索引读取失败；已安装模块仍可使用。")
            self._set_error(f"读取模块索引失败：{value}")
            self._set_status("在线模块列表未更新。")
            self._refresh_online_actions()
            return
        self._online_index = value
        self._populate_online_list()
        modules = tuple(getattr(value, "modules", ()) or ())
        self.online_status_label.setText(
            f"索引中有 {len(modules)} 个模块；选择一项后安装或更新。"
        )
        self._set_status("在线模块列表已更新。")

    def _populate_online_list(self) -> None:
        selected = self._online_selection()
        selected_id = selected.id if selected is not None else ""
        installed = self._installed_map()
        self.online_list.blockSignals(True)
        self.online_list.clear()
        index = self._online_index
        entries = tuple(getattr(index, "modules", ()) or ()) if index is not None else ()
        for entry in entries:
            if not isinstance(entry, ModuleIndexEntry):
                continue
            rec = installed.get(entry.id)
            manifest = rec.get("manifest") if rec else None
            if rec is None:
                suffix = "未安装"
            elif manifest is not None:
                old_version = str(getattr(manifest, "version", "") or "")
                if old_version == entry.version:
                    suffix = "已安装 · 已是最新"
                else:
                    suffix = f"已安装 {old_version} · 可更新"
            else:
                suffix = "已安装 · 清单错误"
            try:
                compatible = is_compatible(
                    entry.min_app_version, str(getattr(self.installer, "app_version", "") or "")
                )
            except Exception:
                compatible = False
            if not compatible:
                suffix += f" · 需要 MiniReader ≥ {entry.min_app_version}"
            size_text = self._format_size(int(entry.size_bytes or 0))
            description = str(entry.description or "").strip() or "（暂无简介）"
            label = (
                f"{entry.name}  v{entry.version}  ·  {suffix}  ·  {size_text}\n"
                f"{description}"
            )
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, entry)
            tip_lines = [str(entry.description or ""), f"模块 ID：{entry.id}"]
            if entry.capabilities:
                tip_lines.append("能力：" + "、".join(entry.capabilities))
            item.setToolTip("\n".join(line for line in tip_lines if line))
            if not compatible:
                item.setForeground(Qt.gray)
            self.online_list.addItem(item)
            if entry.id == selected_id:
                self.online_list.setCurrentItem(item)
        self.online_list.blockSignals(False)
        if self.online_list.currentItem() is None and self.online_list.count():
            self.online_list.blockSignals(True)
            self.online_list.setCurrentRow(0)
            self.online_list.blockSignals(False)
        self._refresh_online_actions()

    @staticmethod
    def _format_size(size: int) -> str:
        size = max(0, int(size))
        if size < 1024:
            return f"{size} 字节"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} KB（{size} 字节）"
        return f"{size / (1024 * 1024):.1f} MB（{size} 字节）"

    def _on_online_selection(self, *_args) -> None:
        self._refresh_online_actions()

    def _refresh_online_actions(self) -> None:
        entry = self._online_selection()
        enabled = bool(entry is not None and not self.is_busy)
        text = "安装所选模块"
        if entry is not None:
            try:
                installed = self._installed_map().get(entry.id)
            except Exception:
                installed = None
            manifest = installed.get("manifest") if installed else None
            if manifest is not None:
                version = str(getattr(manifest, "version", "") or "")
                text = "重新安装所选模块" if version == entry.version else "更新/覆盖安装所选模块"
            if not self._entry_compatible(entry):
                enabled = False
                text = "当前版本不兼容"
        self.install_online_button.setText(text)
        self.install_online_button.setEnabled(enabled)

    def _entry_compatible(self, entry: ModuleIndexEntry) -> bool:
        try:
            app_version = str(getattr(self.installer, "app_version", "") or "")
            if not app_version:
                from minireader import __version__

                app_version = __version__
            return bool(is_compatible(entry.min_app_version, app_version))
        except Exception:
            return False

    # -- worker task plumbing --------------------------------------------
    def _begin_task(
        self,
        kind: str,
        work,
        on_done,
        *,
        progress: bool = False,
        status: str = "正在处理…",
        show_progress: bool = True,
    ) -> None:
        if self._closed:
            return
        self._next_task_id += 1
        task_id = self._next_task_id
        self._tasks[task_id] = (kind, on_done)
        self._clear_error()
        self._set_status(status)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(bool(show_progress))
        self._refresh_buttons_for_busy()

        def progress_cb(done: int, total: int) -> None:
            try:
                self._task_progress.emit(task_id, int(done), int(total))
            except RuntimeError:
                pass

        def runner() -> None:
            try:
                result = work(progress_cb if progress else None)
            except BaseException as exc:  # noqa: BLE001 - one bad module must stay here
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    payload = (False, f"{type(exc).__name__}: {exc}")
                else:
                    payload = (False, f"{type(exc).__name__}: {exc}")
            else:
                payload = (True, result)
            try:
                self._task_finished.emit(task_id, kind, payload)
            except RuntimeError:
                pass

        threading.Thread(
            target=runner,
            name=f"minireader-modules-{kind}-{task_id}",
            daemon=True,
        ).start()

    def _refresh_buttons_for_busy(self) -> None:
        busy = self.is_busy
        self.refresh_online_button.setEnabled(not busy)
        self.install_local_button.setEnabled(not busy)
        self.browse_zip_button.setEnabled(not busy)
        if hasattr(self, "install_online_button"):
            if busy:
                self.install_online_button.setEnabled(False)
            else:
                self._refresh_online_actions()
        if hasattr(self, "start_button"):
            self._refresh_installed_actions()

    def _on_task_progress(self, task_id: int, done: int, total: int) -> None:
        if task_id not in self._tasks:
            return
        self._last_progress = (done, total)
        if total > 0:
            self.progress_bar.setRange(0, max(1, min(total, 2_147_483_647)))
            self.progress_bar.setValue(max(0, min(done, total)))
            self.progress_bar.setFormat("%p%（%v / %m 字节）")
        else:
            self.progress_bar.setRange(0, 0)
            self.progress_bar.setFormat(f"已下载 {done} 字节")

    def _on_task_finished(self, task_id: int, kind: str, payload) -> None:
        entry = self._tasks.pop(task_id, None)
        if entry is None:
            return
        _task_kind, on_done = entry
        if isinstance(payload, tuple) and len(payload) == 2:
            ok, value = bool(payload[0]), payload[1]
        else:
            ok, value = False, "任务返回了无法识别的结果"
        try:
            if callable(on_done):
                on_done(ok, value)
        except Exception as exc:  # noqa: BLE001 - UI callback must not crash Qt loop
            logger.exception("module panel completion callback failed")
            self._set_error(f"界面更新失败：{type(exc).__name__}: {exc}")
        if ok:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)
        self._refresh_buttons_for_busy()

    # -- local install ----------------------------------------------------
    def browse_zip(self) -> None:
        path, _selected = QFileDialog.getOpenFileName(
            self,
            "选择模块压缩包",
            "",
            "模块压缩包 (*.zip);;所有文件 (*)",
        )
        if path:
            self.zip_path_edit.setText(str(path))

    _browse_zip = browse_zip

    def install_local_zip(self) -> None:
        if self._closed or self.is_busy:
            return
        zip_path = self.zip_path_edit.text().strip()
        expected = self.sha256_edit.text().strip().lower()
        if not zip_path:
            self._set_error("请先选择或输入本地模块 ZIP 路径。")
            self._set_status("未开始安装。")
            return
        if expected and (
            len(expected) != 64
            or any(ch not in "0123456789abcdef" for ch in expected)
        ):
            self._set_error("SHA-256 必须是 64 位十六进制字符串，或留空。")
            self._set_status("未开始安装。")
            return
        trusted_local = not expected
        if trusted_local:
            self._set_status(
                "未提供独立 SHA-256：此方式仅用于本地可信包，只校验文件自身摘要；正在安装…"
            )

        def work(_progress):
            actual = expected
            if not actual:
                digest = hashlib.sha256()
                with open(zip_path, "rb") as stream:
                    while True:
                        block = stream.read(1024 * 1024)
                        if not block:
                            break
                        digest.update(block)
                actual = digest.hexdigest()
            return self.installer.install_from_zip(zip_path, expected_sha256=actual)

        def done(ok: bool, value) -> None:
            if not ok:
                self._set_error(f"本地模块安装失败：{value}")
                self._set_status("安装失败，未替换已有模块。")
                return
            name = str(getattr(value, "name", "") or getattr(value, "id", "") or "模块")
            version = str(getattr(value, "version", "") or "")
            warning = (
                "注意：未提供独立 SHA-256，此方式仅用于本地可信包，"
                "只校验了本地文件自身的摘要；请确保文件来自可信来源。"
                if trusted_local
                else "文件已通过提供的 SHA-256 校验。"
            )
            self._set_status(f"已安装「{name}」{(' v' + version) if version else ''}。{warning}")
            self.refresh_installed()
            self._populate_online_list()

        self._begin_task("install_local", work, done, status="正在校验并安装本地模块…")

    install_local = install_local_zip
    _install_local = install_local_zip
    _install_local_zip = install_local_zip

    # -- online install ---------------------------------------------------
    def install_online_selected(self) -> None:
        if self._closed or self.is_busy:
            return
        entry = self._online_selection()
        if entry is None:
            self._set_error("请先刷新在线列表并选择一个模块。")
            return
        if not self._entry_compatible(entry):
            self._set_error(
                f"模块「{entry.name}」需要 MiniReader ≥ {entry.min_app_version}，当前版本不兼容。"
            )
            return
        timeout = 60
        loopback = self.allow_insecure_loopback

        def work(progress_cb):
            return self.installer.download_and_install(
                entry,
                progress_cb=progress_cb,
                timeout=timeout,
                allow_insecure_loopback=loopback,
            )

        def done(ok: bool, value) -> None:
            if not ok:
                self._set_error(f"在线安装「{entry.name}」失败：{value}")
                self._set_status("在线安装失败；已安装模块和其他功能不受影响。")
                return
            name = str(getattr(value, "name", "") or entry.name)
            version = str(getattr(value, "version", "") or entry.version)
            self._set_status(f"已安装或更新「{name}」 v{version}。")
            self.refresh_installed(select_id=entry.id)
            self._populate_online_list()

        self._begin_task(
            "install_online",
            work,
            done,
            progress=True,
            status=f"正在下载并安装「{entry.name}」…",
        )

    install_online = install_online_selected
    install_selected_online = install_online_selected
    _install_online = install_online_selected

    # -- installed module actions ----------------------------------------
    def _module_timeout(self) -> float:
        try:
            return float(getattr(self.installer, "open_timeout", 15.0))
        except Exception:
            return 15.0

    def _forget_module_entries(self, module_id: str) -> None:
        try:
            entries = getattr(self.sidecar_host, "entries", None)
            if isinstance(entries, dict):
                entries.pop(module_id, None)
        except Exception:
            logger.exception("clearing module UI entries failed")

    def start_selected_module(self) -> None:
        if self._closed or self.is_busy:
            return
        mid = self._selected_module_id()
        if not mid:
            self._set_error("请先选择一个已安装模块。")
            return
        timeout = self._module_timeout()

        def work(_progress):
            return self.sidecar_host.start_module(mid, timeout=timeout)

        def done(ok: bool, value) -> None:
            if not ok:
                self._set_error(f"启动模块失败：{value}")
                self._set_status(f"模块 {mid} 未能启动；其他功能继续可用。")
            else:
                self._set_status(f"模块 {mid} 已启动。")
            self.refresh_installed(select_id=mid)
            self._populate_online_list()

        self._begin_task("start", work, done, status=f"正在启动模块 {mid}…", show_progress=False)

    start_module = start_selected_module

    def stop_selected_module(self) -> None:
        if self._closed or self.is_busy:
            return
        mid = self._selected_module_id()
        if not mid:
            self._set_error("请先选择一个已安装模块。")
            return

        def work(_progress):
            return self.sidecar_host.stop_module(mid, timeout=5.0)

        def done(ok: bool, value) -> None:
            if not ok:
                self._set_error(f"停止模块失败：{value}")
                self._set_status(f"停止模块 {mid} 失败；可稍后重试。")
            else:
                self._forget_module_entries(mid)
                self._set_status(f"模块 {mid} 已停止。" if value else f"模块 {mid} 当前未在运行。")
            self.refresh_installed(select_id=mid)
            self._populate_online_list()

        self._begin_task("stop", work, done, status=f"正在停止模块 {mid}…", show_progress=False)

    stop_module = stop_selected_module

    def open_selected_ui(self) -> None:
        if self._closed or self.is_busy:
            return
        mid = self._selected_module_id()
        if not mid:
            self._set_error("请先选择一个已安装模块。")
            return
        timeout = self._module_timeout()

        def work(_progress):
            return self.sidecar_host.open_ui(mid, timeout=timeout)

        def done(ok: bool, value) -> None:
            if not ok:
                self._set_error(f"打开模块界面失败：{value}")
                self._set_status(f"模块 {mid} 未能打开界面。")
            else:
                self._set_status(f"已请求模块 {mid} 打开界面。")
            self.refresh_installed(select_id=mid)
            self._populate_online_list()

        self._begin_task("open_ui", work, done, status=f"正在打开模块 {mid} 的界面…", show_progress=False)

    open_ui = open_selected_ui

    def run_selected_standalone(self) -> None:
        if self._closed or self.is_busy:
            return
        rec = self._installed_record()
        if rec is None:
            self._set_error("请先选择一个已安装模块。")
            return
        mid = str(rec.get("id") or "")
        manifest = rec.get("manifest")
        args = tuple(getattr(manifest, "standalone_args", ()) or ())
        if manifest is None or rec.get("error") or not args or "--host-ipc" in args:
            self._set_error("该模块没有可用的独立启动配置。")
            return
        root = Path(str(rec.get("path") or ""))
        entry = str(getattr(manifest, "entry", "") or "")
        if not mid or not root.is_dir() or not entry:
            self._set_error("模块目录或入口信息不完整，无法独立启动。")
            return
        timeout = self._module_timeout()

        def work(_progress):
            target = (root / entry).resolve()
            try:
                target.relative_to(root.resolve())
            except ValueError as exc:
                raise ValueError("模块入口越出模块目录") from exc
            if not target.is_file():
                raise FileNotFoundError(f"模块入口不存在：{target}")
            command = ([sys.executable, str(target)] if target.suffix.lower() == ".py" else [str(target)])
            command.extend(str(arg) for arg in args)
            kwargs = {
                "cwd": str(root),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                    subprocess, "CREATE_NEW_PROCESS_GROUP", 0
                )
            else:
                kwargs["start_new_session"] = True
            process = subprocess.Popen(command, **kwargs)
            return getattr(process, "pid", 0)

        def done(ok: bool, value) -> None:
            if not ok:
                self._set_error(f"独立启动模块失败：{value}")
                self._set_status(f"模块 {mid} 未能独立启动。")
            else:
                self._set_status(f"已独立启动模块 {mid}（PID {value}）。")

        self._begin_task(
            "standalone",
            work,
            done,
            status=f"正在独立启动模块 {mid}…",
            show_progress=False,
        )

    run_standalone = run_selected_standalone
    launch_standalone = run_selected_standalone

    def _confirm_uninstall(self, name: str, remove_data: bool, module_id: str = "") -> bool:
        data_hint = f"plugin_data/{module_id}/" if module_id else "plugin_data/<模块 ID>/"
        choice = (
            f"将同时删除用户数据 {data_hint}（不可恢复）。"
            if remove_data
            else f"将保留用户数据 {data_hint}（默认）。"
        )
        answer = QMessageBox.question(
            self,
            "卸载模块",
            "卸载会删除模块目录以释放磁盘空间。\n"
            f"是否同时删除用户数据？\n{choice}\n\n确定卸载「{name}」吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return answer == QMessageBox.Yes

    def uninstall_selected_module(self, *, remove_data: bool | None = None, confirm: bool = True) -> None:
        if self._closed or self.is_busy:
            return
        rec = self._installed_record()
        if rec is None:
            self._set_error("请先选择一个已安装模块。")
            return
        mid = str(rec.get("id") or "")
        if not mid:
            self._set_error("缺少模块 ID，无法卸载。")
            return
        if remove_data is None:
            remove_data = self.delete_data_checkbox.isChecked()
        remove_data = bool(remove_data)
        manifest = rec.get("manifest")
        name = str(getattr(manifest, "name", "") or mid)
        if confirm and not self._confirm_uninstall(name, remove_data, mid):
            self._set_status("已取消卸载。")
            return

        def work(_progress):
            # 先停掉宿主侧进程，避免 Windows 上目录仍被占用。
            try:
                self.sidecar_host.stop_module(mid, timeout=5.0)
            except Exception:
                logger.exception("stopping module before uninstall failed")
            return self.installer.uninstall(mid, remove_data=remove_data)

        def done(ok: bool, value) -> None:
            if not ok:
                self._set_error(f"卸载模块失败：{value}")
                self._set_status(f"模块 {name} 未卸载。")
            else:
                self._forget_module_entries(mid)
                detail = "并已删除模块数据" if remove_data else "，模块数据已保留"
                self._set_status(f"已卸载「{name}」{detail}。")
            self.refresh_installed(select_id=None if ok else mid)
            self._populate_online_list()

        self._begin_task("uninstall", work, done, status=f"正在卸载「{name}」…", show_progress=False)

    uninstall_module = uninstall_selected_module
    _uninstall = uninstall_selected_module

    # -- lifecycle --------------------------------------------------------
    def shutdown_tasks(self) -> None:
        """窗口销毁时断开视图更新；已启动的守护线程不能强杀，但结果会被丢弃。"""
        self._closed = True
        self._tasks.clear()


__all__ = ["ModulesPanelWidget"]
