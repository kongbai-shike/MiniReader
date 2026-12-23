"""Legado 书源导入与管理面板。

这个组件只负责界面与后台调度：书源的解析、持久化、筛选和网络请求都由纯
Python 的 ``online_books`` 插件完成。界面仅依赖 :mod:`minireader.qt` 导出，
颜色只来自 :mod:`minireader.ui.theme`，因此可以在离屏环境下完整测试。

列表按固定页大小展示，任何时刻 ``QListWidget`` 中只有当前页的条目；导入文件、
拉取订阅链接以及单源诊断都在后台线程执行，结果经队列信号回到界面线程。关闭时
会断开所有回调并保留运行中线程的引用，迟到的结果不会触碰已经关闭的界面。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping
from typing import Any

from minireader.qt import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QThread,
    QTimer,
    Qt,
    QVBoxLayout,
    QWidget,
    Signal,
)
from minireader.ui import theme

logger = logging.getLogger(__name__)

#: 每页最多创建的列表条目数。即使导入数千条书源，界面上的条目也不会超过这个数。
PAGE_SIZE = 100

#: 关闭面板后仍在收尾的后台线程；保留引用直到线程真正结束。
_LEGADO_ORPHAN_THREADS: set["_LegadoTask"] = set()


def _discard_orphan(thread: "_LegadoTask") -> None:
    _LEGADO_ORPHAN_THREADS.discard(thread)


def _rec_get(record: Any, key: str, default: Any = None) -> Any:
    if record is None:
        return default
    if isinstance(record, Mapping):
        value = record.get(key, default)
        return default if value is None else value
    value = getattr(record, key, default)
    return default if value is None else value


class _LegadoTask(QThread):
    """Run one plugin call away from the GUI thread and report by queued signals."""

    succeeded = Signal(str, object)
    failed = Signal(str, str)

    def __init__(self, token: str, fn: Callable[[], Any]) -> None:
        super().__init__()
        self._token = token
        self._fn = fn

    def run(self) -> None:  # noqa: D401 - Qt entry point
        try:
            result = self._fn()
        except Exception as exc:  # noqa: BLE001 - isolate plugin/network failures
            message = str(exc).strip() or exc.__class__.__name__
            logger.warning("legado background task %s failed: %s", self._token, exc)
            self.failed.emit(self._token, message)
        else:
            self.succeeded.emit(self._token, result)


class LegadoSourcesWidget(QWidget):
    """Legado 书源的导入、筛选、分页列表与诊断面板。"""

    sourcesChanged = Signal()

    def __init__(self, plugin: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.plugin = plugin
        self.setObjectName("LegadoSourcesWidget")

        self._closed = False
        self._task_seq = 0
        self._tasks: dict[str, tuple[str, Callable[[Any], None] | None, Callable[[str], None] | None, bool]] = {}
        self._latest: dict[str, str] = {}
        self._threads: dict[str, _LegadoTask] = {}

        self._filtered_records: list[Any] = []
        self._page = 0
        self._selected_source_id = ""
        self._test_results: dict[str, str] = {}
        self._clear_armed = False

        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(220)
        self._filter_timer.timeout.connect(self._on_filter_timer)

        self._build_ui()
        self.apply_theme()
        self.reload_sources()

    # ================================================================== UI
    @staticmethod
    def _button(text: str, *, primary: bool = False, name: str = "") -> QPushButton:
        button = QPushButton(text)
        if name:
            button.setObjectName(name)
        if primary:
            button.setProperty("primary", True)
        return button

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        # ---- import toolbar
        import_row = QHBoxLayout()
        import_row.setSpacing(8)
        self.import_file_btn = self._button(
            "导入本地文件…", name="LegadoImportFileButton", primary=True
        )
        self.import_file_btn.setToolTip("选择本地 Legado JSON 书源文件并导入。")
        self.import_file_btn.clicked.connect(self._on_import_file_clicked)
        import_row.addWidget(self.import_file_btn)

        self.url_input = QLineEdit()
        self.url_input.setObjectName("LegadoUrlInput")
        self.url_input.setPlaceholderText("输入书源 JSON 订阅链接（http/https）")
        self.url_input.setClearButtonEnabled(True)
        self.url_input.returnPressed.connect(self._on_import_url_clicked)
        import_row.addWidget(self.url_input, 1)

        self.import_url_btn = self._button("从链接导入", name="LegadoImportUrlButton")
        self.import_url_btn.setToolTip("在后台下载并导入远程 Legado JSON 书源。")
        self.import_url_btn.clicked.connect(self._on_import_url_clicked)
        import_row.addWidget(self.import_url_btn)
        root.addLayout(import_row)

        self.stats_label = QLabel("")
        self.stats_label.setObjectName("LegadoStatsLabel")
        self.stats_label.setWordWrap(True)
        root.addWidget(self.stats_label)

        # ---- filter bar
        filters = QHBoxLayout()
        filters.setSpacing(8)
        filters.addWidget(QLabel("关键词"))
        self.keyword_input = QLineEdit()
        self.keyword_input.setObjectName("LegadoFilterInput")
        self.keyword_input.setPlaceholderText("筛选书源名称、分组或地址（回车立即筛选）")
        self.keyword_input.setClearButtonEnabled(True)
        self.keyword_input.textChanged.connect(self._on_keyword_changed)
        self.keyword_input.returnPressed.connect(self._on_filter_immediate)
        filters.addWidget(self.keyword_input, 1)

        filters.addWidget(QLabel("分组"))
        self.group_combo = QComboBox()
        self.group_combo.setObjectName("LegadoGroupCombo")
        self.group_combo.setMinimumWidth(150)
        self.group_combo.addItem("全部分组", "")
        self.group_combo.currentIndexChanged.connect(self._on_filter_controls_changed)
        filters.addWidget(self.group_combo)

        self.runnable_only_checkbox = QCheckBox("仅看纯规则")
        self.runnable_only_checkbox.setObjectName("LegadoRunnableOnlyCheckBox")
        self.runnable_only_checkbox.toggled.connect(self._on_filter_controls_changed)
        filters.addWidget(self.runnable_only_checkbox)

        self.enabled_only_checkbox = QCheckBox("仅看已启用")
        self.enabled_only_checkbox.setObjectName("LegadoEnabledOnlyCheckBox")
        self.enabled_only_checkbox.toggled.connect(self._on_filter_controls_changed)
        filters.addWidget(self.enabled_only_checkbox)
        root.addLayout(filters)

        # ---- list + detail
        body = QHBoxLayout()
        body.setSpacing(12)

        left = QVBoxLayout()
        left.setSpacing(6)
        self.source_list = QListWidget()
        self.source_list.setObjectName("LegadoSourceList")
        self.source_list.setMinimumWidth(390)
        self.source_list.currentRowChanged.connect(self._on_row_changed)
        left.addWidget(self.source_list, 1)

        page_row = QHBoxLayout()
        page_row.setSpacing(8)
        self.prev_btn = self._button("上一页", name="LegadoPrevPageButton")
        self.next_btn = self._button("下一页", name="LegadoNextPageButton")
        self.prev_btn.clicked.connect(self._on_prev_page)
        self.next_btn.clicked.connect(self._on_next_page)
        self.page_label = QLabel("第 0 / 0 页")
        self.page_label.setObjectName("LegadoPageLabel")
        page_row.addWidget(self.prev_btn)
        page_row.addWidget(self.page_label)
        page_row.addWidget(self.next_btn)
        page_row.addStretch(1)
        left.addLayout(page_row)
        body.addLayout(left, 3)

        self.detail_panel = QWidget()
        self.detail_panel.setObjectName("LegadoDetailPanel")
        detail = QVBoxLayout(self.detail_panel)
        detail.setContentsMargins(14, 12, 14, 12)
        detail.setSpacing(6)

        detail_title = QLabel("书源详情")
        detail_title.setObjectName("LegadoSectionTitle")
        detail.addWidget(detail_title)

        self.detail_name_label = QLabel("请选择一个书源")
        self.detail_name_label.setObjectName("LegadoDetailName")
        self.detail_name_label.setWordWrap(True)
        detail.addWidget(self.detail_name_label)

        self.detail_group_label = QLabel("")
        self.detail_group_label.setObjectName("LegadoDetailGroup")
        self.detail_group_label.setWordWrap(True)
        detail.addWidget(self.detail_group_label)

        self.detail_url_label = QLabel("")
        self.detail_url_label.setObjectName("LegadoDetailUrl")
        self.detail_url_label.setWordWrap(True)
        self.detail_url_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        detail.addWidget(self.detail_url_label)

        self.detail_support_label = QLabel("")
        self.detail_support_label.setObjectName("LegadoDetailSupport")
        self.detail_support_label.setWordWrap(True)
        detail.addWidget(self.detail_support_label)

        self.detail_error_label = QLabel("")
        self.detail_error_label.setObjectName("LegadoDetailError")
        self.detail_error_label.setWordWrap(True)
        detail.addWidget(self.detail_error_label)

        self.detail_test_label = QLabel("单源测试：尚未测试")
        self.detail_test_label.setObjectName("LegadoDetailTestResult")
        self.detail_test_label.setWordWrap(True)
        detail.addWidget(self.detail_test_label)

        test_row = QHBoxLayout()
        test_row.setSpacing(8)
        test_row.addWidget(QLabel("测试关键词"))
        self.test_keyword_input = QLineEdit()
        self.test_keyword_input.setObjectName("LegadoTestKeywordInput")
        self.test_keyword_input.setPlaceholderText("留空使用书源自带 checkKeyWord 或“测试”")
        self.test_keyword_input.setClearButtonEnabled(True)
        test_row.addWidget(self.test_keyword_input, 1)
        self.test_btn = self._button("测试书源", name="LegadoTestButton")
        self.test_btn.clicked.connect(self._on_test_clicked)
        test_row.addWidget(self.test_btn)
        detail.addLayout(test_row)

        single_actions = QHBoxLayout()
        single_actions.setSpacing(8)
        self.toggle_btn = self._button("启用 / 禁用", name="LegadoToggleButton")
        self.toggle_btn.clicked.connect(self._on_toggle_selected)
        self.delete_btn = self._button("删除", name="LegadoDeleteButton")
        self.delete_btn.clicked.connect(self._on_delete_selected)
        single_actions.addWidget(self.toggle_btn)
        single_actions.addWidget(self.delete_btn)
        single_actions.addStretch(1)
        detail.addLayout(single_actions)
        detail.addStretch(1)
        body.addWidget(self.detail_panel, 2)
        root.addLayout(body, 1)

        # ---- batch actions
        batch = QHBoxLayout()
        batch.setSpacing(8)
        self.enable_page_runnable_btn = self._button(
            "启用本页纯规则源", name="LegadoEnablePageButton"
        )
        self.enable_page_runnable_btn.clicked.connect(self._on_enable_page_runnable)
        self.disable_all_btn = self._button("全部禁用", name="LegadoDisableAllButton")
        self.disable_all_btn.clicked.connect(self._on_disable_all)
        self.clear_all_btn = self._button("清空全部", name="LegadoClearAllButton")
        self.clear_all_btn.clicked.connect(self._on_clear_all)
        batch.addWidget(self.enable_page_runnable_btn)
        batch.addWidget(self.disable_all_btn)
        batch.addStretch(1)
        batch.addWidget(self.clear_all_btn)
        root.addLayout(batch)

        self.status_label = QLabel("")
        self.status_label.setObjectName("LegadoStatusLabel")
        self.status_label.setProperty("error", "false")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self._update_detail(None)

    # =============================================================== styling
    def apply_theme(self) -> None:
        """Re-apply colors from the host's active palette (works with dark/light)."""
        p = theme.PALETTE
        x = theme.ACTIVE_EXTRAS
        self.setStyleSheet(
            f"""
            QWidget#LegadoSourcesWidget {{
                background: transparent;
                color: {p['fg']};
            }}
            QWidget#LegadoSourcesWidget QLabel {{
                color: {p['fg']};
                background: transparent;
            }}
            QLabel#LegadoSectionTitle {{
                color: {p['fg']};
                font-size: 16px;
                font-weight: 600;
            }}
            QLabel#LegadoStatsLabel {{
                color: {p['accent']};
            }}
            QLabel#LegadoDetailGroup, QLabel#LegadoDetailUrl,
            QLabel#LegadoDetailError, QLabel#LegadoDetailTestResult,
            QLabel#LegadoPageLabel {{
                color: {p['muted']};
            }}
            QLabel#LegadoStatusLabel {{
                color: {p['muted']};
            }}
            QLabel#LegadoStatusLabel[error="true"] {{
                color: {p['warn']};
            }}
            QWidget#LegadoDetailPanel {{
                background: {p['card']};
                border: 1px solid {p['border']};
                border-radius: 8px;
            }}
            QLineEdit {{
                background: {p['field']};
                color: {p['fg']};
                border: 1px solid {p['border']};
                border-radius: 8px;
                padding: 6px 8px;
                selection-background-color: {p['accent']};
                selection-color: {p['bg']};
            }}
            QLineEdit:focus {{
                border: 1px solid {p['accent']};
            }}
            QComboBox {{
                background: {p['field']};
                color: {p['fg']};
                border: 1px solid {p['border']};
                border-radius: 8px;
                padding: 5px 8px;
            }}
            QComboBox:disabled {{
                background: {x['disabled_bg']};
                color: {x['disabled_fg']};
            }}
            QPushButton {{
                background: {p['card']};
                color: {p['fg']};
                border: 1px solid {p['border']};
                border-radius: 8px;
                padding: 6px 12px;
            }}
            QPushButton:hover {{
                background: {p['hover']};
            }}
            QPushButton:pressed {{
                background: {p['border']};
            }}
            QPushButton:disabled {{
                background: {x['disabled_bg']};
                color: {x['disabled_fg']};
                border-color: {x['disabled_border']};
            }}
            QPushButton[primary="true"] {{
                background: {p['accent']};
                color: {p['bg']};
                border: 1px solid {p['accent']};
                font-weight: 600;
            }}
            QPushButton[primary="true"]:hover {{
                background: {p['accent']};
            }}
            QPushButton[primary="true"]:disabled {{
                background: {x['primary_disabled_bg']};
                color: {x['primary_disabled_fg']};
                border-color: {x['disabled_border']};
            }}
            QListWidget {{
                background: {p['field']};
                color: {p['fg']};
                border: 1px solid {p['border']};
                border-radius: 8px;
                padding: 4px;
                outline: 0;
            }}
            QListWidget::item {{
                padding: 7px 8px;
                border-radius: 6px;
            }}
            QListWidget::item:selected {{
                background: {x['selection_bg']};
                color: {p['fg']};
            }}
            QListWidget::item:hover {{
                background: {p['hover']};
            }}
            QCheckBox {{
                color: {p['fg']};
                background: transparent;
                spacing: 6px;
            }}
            QToolTip {{
                background: {x['tooltip_bg']};
                color: {x['tooltip_fg']};
                border: 1px solid {x['tooltip_border']};
                padding: 4px 6px;
            }}
            """
        )
        self.update()

    # =============================================================== helpers
    def _set_status(self, text: str, *, error: bool = False) -> None:
        self.status_label.setText(text)
        self.status_label.setProperty("error", "true" if error else "false")
        style = self.status_label.style()
        if style is not None:
            style.unpolish(self.status_label)
            style.polish(self.status_label)

    def _filters(self) -> dict[str, Any]:
        data = self.group_combo.currentData()
        group = "" if data in (None, "") else str(data)
        return {
            "keyword": self.keyword_input.text().strip(),
            "group": group,
            "enabled_only": bool(self.enabled_only_checkbox.isChecked()),
            "runnable_only": bool(self.runnable_only_checkbox.isChecked()),
        }

    def _update_stats(self, stats: Any) -> None:
        data = stats if isinstance(stats, Mapping) else {}
        total = int(data.get("total", 0) or 0)
        runnable = int(data.get("runnable", 0) or 0)
        enabled = int(data.get("enabled", 0) or 0)
        js_count = int(data.get("js", data.get("unsupported", 0)) or 0)
        self.stats_label.setText(
            f"总书源：{total}　纯规则可用：{runnable}　已启用：{enabled}　"
            f"含 JS（暂不支持）：{js_count}"
        )

    def _sync_group_combo(self, groups: list[str], preferred: str) -> str:
        existing: list[str] = []
        for group in groups:
            text = str(group or "")
            if text and text not in existing:
                existing.append(text)
        effective = preferred if preferred in existing else ""
        self.group_combo.blockSignals(True)
        self.group_combo.clear()
        self.group_combo.addItem("全部分组", "")
        for group in existing:
            self.group_combo.addItem(group, group)
        index = self.group_combo.findData(effective)
        self.group_combo.setCurrentIndex(index if index >= 0 else 0)
        self.group_combo.blockSignals(False)
        return effective

    @staticmethod
    def _short_url(url: str, limit: int = 72) -> str:
        text = str(url or "")
        return text if len(text) <= limit else text[: limit - 1] + "…"

    def _list_text(self, record: Any) -> str:
        enabled = bool(_rec_get(record, "enabled", False))
        runnable = bool(_rec_get(record, "supports_js", True))
        if not runnable:
            marker = "JS不支持"
        elif enabled:
            marker = "✓"
        else:
            marker = "○"
        name = str(_rec_get(record, "name", "") or "未命名书源")
        group = str(_rec_get(record, "group", "") or "未分组")
        url = self._short_url(str(_rec_get(record, "url", "") or ""))
        return f"{marker} {name}　[{group}]\n{url}"

    def _record_by_id(self, source_id: str) -> Any:
        if not source_id:
            return None
        try:
            return self.plugin.get_legado_source(source_id)
        except Exception:  # noqa: BLE001 - a stale selection must not crash the UI
            logger.exception("cannot read legado source %s", source_id)
            return None

    def _update_detail(self, record: Any) -> None:
        if record is None:
            self.detail_name_label.setText("请选择一个书源")
            self.detail_group_label.setText("")
            self.detail_url_label.setText("")
            self.detail_support_label.setText("")
            self.detail_error_label.setText("")
            self.detail_test_label.setText("单源测试：尚未测试")
            self.toggle_btn.setText("启用 / 禁用")
            self.toggle_btn.setEnabled(False)
            self.test_btn.setEnabled(False)
            self.delete_btn.setEnabled(False)
            return

        name = str(_rec_get(record, "name", "") or "未命名书源")
        group = str(_rec_get(record, "group", "") or "") or "未分组"
        url = str(_rec_get(record, "url", "") or "")
        last_error = str(_rec_get(record, "last_error", "") or "").strip()
        runnable = bool(_rec_get(record, "supports_js", True))
        enabled = bool(_rec_get(record, "enabled", False))
        self.detail_name_label.setText(name)
        self.detail_group_label.setText(f"分组：{group}")
        self.detail_url_label.setText(f"网址：{url}")
        if runnable:
            self.detail_support_label.setText("规则支持状态：纯规则（可运行）")
        else:
            reason = str(_rec_get(record, "unsupported_reason", "") or "").strip()
            suffix = f"（{reason}）" if reason else ""
            self.detail_support_label.setText(f"规则支持状态：含 JS 脚本（暂不支持）{suffix}")
        self.detail_error_label.setText(
            f"最近错误：{last_error}" if last_error else "最近错误：无"
        )
        sid = str(_rec_get(record, "source_id", "") or "")
        self.detail_test_label.setText(
            self._test_results.get(sid, "单源测试：尚未测试")
        )
        self.toggle_btn.setText("禁用" if enabled else "启用")
        self.toggle_btn.setEnabled(not self._closed)
        self.test_btn.setEnabled(not self._closed)
        self.delete_btn.setEnabled(not self._closed)

    def _reset_clear_armed(self) -> None:
        self._clear_armed = False
        self.clear_all_btn.setText("清空全部")

    # ============================================================ data reload
    def refresh_sources(self) -> None:
        """Public alias used by the dialog when this tab is shown."""
        self.reload_sources()

    def reload_sources(self, *, keep_selection: bool = True) -> None:
        """Re-query plugin state and render only the current page."""
        if self._closed:
            return
        try:
            groups = list(self.plugin.legado_source_groups())
            stats = self.plugin.legado_stats()
            current = self._filters()
            preferred = str(current.get("group") or "")
            effective = self._sync_group_combo(groups, preferred)
            if effective != preferred:
                self._page = 0
                current["group"] = effective
            records = list(
                self.plugin.list_legado_sources(
                    keyword=current["keyword"],
                    group=current["group"],
                    enabled_only=bool(current["enabled_only"]),
                    runnable_only=bool(current["runnable_only"]),
                    offset=0,
                    limit=None,
                )
            )
        except Exception as exc:  # noqa: BLE001 - disabled plugin / broken store
            logger.exception("cannot list legado sources")
            self._set_status(f"读取 Legado 书源失败：{exc}", error=True)
            return

        self._filtered_records = records
        self._update_stats(stats)
        total = len(records)
        pages = max(1, int(math.ceil(total / PAGE_SIZE)))
        if self._page >= pages:
            self._page = pages - 1
        if self._page < 0:
            self._page = 0

        previous_selected = self._selected_source_id if keep_selection else ""
        start = self._page * PAGE_SIZE
        page_records = records[start : start + PAGE_SIZE]

        self.source_list.blockSignals(True)
        self.source_list.clear()
        selected_row = -1
        for row, record in enumerate(page_records):
            sid = str(_rec_get(record, "source_id", "") or "")
            item = QListWidgetItem(self._list_text(record))
            item.setData(Qt.UserRole, sid)
            self.source_list.addItem(item)
            if sid and sid == previous_selected:
                selected_row = row
        self.source_list.blockSignals(False)

        if page_records and selected_row < 0:
            selected_row = 0
        if page_records:
            self.source_list.setCurrentRow(selected_row)
            # setCurrentRow can be a no-op when the row was already current before
            # a clear; explicitly synchronize the detail pane in every case.
            self._on_row_changed(selected_row)
        else:
            self._selected_source_id = ""
            self._update_detail(None)

        self._update_pager(total, pages)

    def _update_pager(self, total: int, pages: int) -> None:
        shown = self._page + 1 if total else 0
        self.page_label.setText(f"第 {shown} / {pages} 页 · 共 {total} 条")
        self.prev_btn.setEnabled(total > 0 and self._page > 0 and not self._closed)
        self.next_btn.setEnabled(
            total > 0 and self._page + 1 < pages and not self._closed
        )

    # =============================================================== filters
    def _on_keyword_changed(self, _text: str = "") -> None:
        if not self._closed:
            self._filter_timer.start()

    def _on_filter_timer(self) -> None:
        self._apply_filters_from_controls()

    def _on_filter_immediate(self) -> None:
        self._filter_timer.stop()
        self._apply_filters_from_controls()

    def _on_filter_controls_changed(self, *_args: Any) -> None:
        self._filter_timer.stop()
        self._apply_filters_from_controls()

    def _apply_filters_from_controls(self) -> None:
        if self._closed:
            return
        self._page = 0
        self.reload_sources()

    def _on_prev_page(self) -> None:
        if self._closed or self._page <= 0:
            return
        self._page -= 1
        self.reload_sources()

    def _on_next_page(self) -> None:
        if self._closed:
            return
        pages = max(1, int(math.ceil(len(self._filtered_records) / PAGE_SIZE)))
        if self._page + 1 >= pages:
            return
        self._page += 1
        self.reload_sources()

    def _on_row_changed(self, row: int) -> None:
        if self._closed:
            return
        item = self.source_list.item(row) if row >= 0 else None
        sid = str(item.data(Qt.UserRole) or "") if item is not None else ""
        self._selected_source_id = sid
        record = self._record_by_id(sid)
        self._update_detail(record)

    # ================================================================ tasks
    def _start_task(
        self,
        kind: str,
        fn: Callable[[], Any],
        on_success: Callable[[Any], None] | None,
        on_error: Callable[[str], None] | None = None,
        *,
        only_latest: bool = True,
    ) -> str:
        if self._closed:
            return ""
        self._task_seq += 1
        token = f"{kind}-{self._task_seq}"
        thread = _LegadoTask(token, fn)
        thread.succeeded.connect(self._on_task_succeeded)
        thread.failed.connect(self._on_task_failed)
        thread.finished.connect(lambda t=thread: self._on_thread_finished(t))
        thread.finished.connect(thread.deleteLater)
        self._tasks[token] = (kind, on_success, on_error, only_latest)
        if only_latest:
            self._latest[kind] = token
        self._threads[token] = thread
        try:
            thread.start()
        except Exception as exc:  # noqa: BLE001 - thread start rarely fails
            self._tasks.pop(token, None)
            self._threads.pop(token, None)
            self._latest.pop(kind, None)
            if on_error is not None:
                on_error(str(exc) or "无法启动后台任务")
            return ""
        return token

    def _on_thread_finished(self, thread: _LegadoTask) -> None:
        for token, candidate in list(self._threads.items()):
            if candidate is thread:
                self._threads.pop(token, None)
                break

    def _on_task_succeeded(self, token: str, result: Any) -> None:
        task = self._tasks.pop(token, None)
        if task is None or self._closed:
            return
        _kind, on_success, _on_error, only_latest = task
        if only_latest and self._latest.get(_kind) != token:
            return
        if on_success is None:
            return
        try:
            on_success(result)
        except Exception:  # noqa: BLE001 - UI callback bugs stay off the host thread
            logger.exception("legado task %s result handler failed", token)
            self._set_status("界面更新失败，详情请查看日志。", error=True)

    def _on_task_failed(self, token: str, message: str) -> None:
        task = self._tasks.pop(token, None)
        if task is None or self._closed:
            return
        kind, _on_success, on_error, only_latest = task
        if only_latest and self._latest.get(kind) != token:
            return
        if on_error is not None:
            try:
                on_error(message)
            except Exception:  # noqa: BLE001
                logger.exception("legado task %s error handler failed", token)

    def shutdown(self) -> None:
        """Detach pending callbacks and release running threads safely."""
        if self._closed:
            return
        self._closed = True
        try:
            self._filter_timer.stop()
        except RuntimeError:
            pass
        self._tasks.clear()
        self._latest.clear()
        self.test_btn.setText("测试书源")
        threads = list(self._threads.items())
        self._threads.clear()
        for _token, thread in threads:
            try:
                thread.succeeded.disconnect(self._on_task_succeeded)
            except (TypeError, RuntimeError):
                pass
            try:
                thread.failed.disconnect(self._on_task_failed)
            except (TypeError, RuntimeError):
                pass
            try:
                thread.finished.disconnect()
            except (TypeError, RuntimeError):
                pass
            if thread.isRunning():
                _LEGADO_ORPHAN_THREADS.add(thread)
                thread.finished.connect(lambda t=thread: _discard_orphan(t))
                thread.finished.connect(thread.deleteLater)
                thread.quit()
            else:
                thread.deleteLater()

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt event name
        self.shutdown()
        super().closeEvent(event)

    # ============================================================== imports
    def _on_import_file_clicked(self) -> None:
        path, _selected = QFileDialog.getOpenFileName(
            self,
            "选择 Legado 书源文件",
            "",
            "Legado 书源 JSON (*.json);;所有文件 (*)",
        )
        if path:
            self.import_file(path)

    def _on_import_url_clicked(self) -> None:
        self.import_url()

    def import_file(self, path: Any) -> str:
        """Import a local JSON file on a worker thread; returns the task token."""
        if self._closed:
            return ""
        text = str(path)
        self._reset_clear_armed()
        self._set_status("正在后台导入本地书源文件…")
        return self._start_task(
            "legado-import-file",
            lambda: self.plugin.import_legado_file(text),
            self._on_import_done,
            self._on_import_failed,
            only_latest=False,
        )

    def import_url(self, url: str | None = None) -> str:
        """Fetch and import a subscription URL on a worker thread."""
        if self._closed:
            return ""
        target = self.url_input.text().strip() if url is None else str(url).strip()
        if not target:
            self._set_status("请输入书源 JSON 订阅链接（http/https）。", error=True)
            return ""
        if url is not None and target != self.url_input.text().strip():
            self.url_input.setText(target)
        self._reset_clear_armed()
        self._set_status("正在后台从链接拉取并导入书源…")
        return self._start_task(
            "legado-import-url",
            lambda: self.plugin.import_legado_url(target),
            self._on_import_done,
            self._on_import_failed,
            only_latest=False,
        )

    def _on_import_done(self, result: Any) -> None:
        data = result if isinstance(result, Mapping) else {}
        added = int(data.get("added", data.get("imported", 0)) or 0)
        updated = int(data.get("updated", 0) or 0)
        skipped = int(data.get("skipped", data.get("invalid", 0)) or 0)
        js_count = int(data.get("js", data.get("js_sources", 0)) or 0)
        self._set_status(
            f"导入完成：新增 {added}，更新 {updated}，跳过 {skipped}，"
            f"含 JS {js_count} 条（含 JS 书源不会被启用）。"
        )
        self.reload_sources()
        self.sourcesChanged.emit()

    def _on_import_failed(self, message: str) -> None:
        self._set_status(f"导入失败：{message}", error=True)

    # ======================================================== single actions
    def _on_toggle_selected(self) -> None:
        if self._closed:
            return
        sid = self._selected_source_id
        record = self._record_by_id(sid)
        if record is None:
            self._set_status("请先选择一个书源。", error=True)
            return
        name = str(_rec_get(record, "name", "") or sid)
        currently_enabled = bool(_rec_get(record, "enabled", False))
        if not currently_enabled and not bool(_rec_get(record, "supports_js", True)):
            self._set_status(
                f"书源“{name}”含 JS 脚本（暂不支持），无法启用，保持未勾选状态。",
                error=True,
            )
            self.reload_sources()
            return
        target_enabled = not currently_enabled
        try:
            ok = bool(self.plugin.set_legado_source_enabled(sid, target_enabled))
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"更新书源状态失败：{exc}", error=True)
            return
        if not ok:
            self._set_status(f"无法更新书源“{name}”的状态。", error=True)
            self.reload_sources()
            return
        action = "启用" if target_enabled else "禁用"
        self._set_status(f"已{action}书源“{name}”。")
        self.reload_sources()
        self.sourcesChanged.emit()

    def _on_delete_selected(self) -> None:
        if self._closed:
            return
        sid = self._selected_source_id
        record = self._record_by_id(sid)
        if record is None or not sid:
            self._set_status("请先选择要删除的书源。", error=True)
            return
        name = str(_rec_get(record, "name", "") or sid)
        self._reset_clear_armed()
        try:
            removed = int(self.plugin.remove_legado_sources([sid]) or 0)
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"删除书源失败：{exc}", error=True)
            return
        if removed <= 0:
            self._set_status("未删除任何书源（可能已被移除）。", error=True)
            self.reload_sources()
            return
        self._test_results.pop(sid, None)
        self._selected_source_id = ""
        self._set_status(f"已删除书源“{name}”。")
        self.reload_sources(keep_selection=False)
        self.sourcesChanged.emit()

    # ============================================================ test flow
    def _on_test_clicked(self) -> None:
        self.test_source()

    def test_source(self, source_id: str | None = None, keyword: str | None = None) -> str:
        """Run the plugin's search/toc/first-chapter diagnostic on a worker."""
        if self._closed:
            return ""
        sid = str(source_id if source_id is not None else self._selected_source_id)
        record = self._record_by_id(sid)
        if record is None or not sid:
            self._set_status("请先选择一个书源。", error=True)
            return ""
        if keyword is None:
            keyword = self.test_keyword_input.text().strip()
        keyword = str(keyword or "").strip()
        if not keyword:
            raw = _rec_get(record, "raw", {})
            candidate = str(raw.get("checkKeyWord") or "").strip() if isinstance(raw, Mapping) else ""
            keyword = candidate or "测试"
        name = str(_rec_get(record, "name", "") or sid)
        self.test_btn.setEnabled(False)
        self.test_btn.setText("测试中…")
        self._set_status(f"正在后台测试书源“{name}”（关键词：{keyword}）…")

        def done(result: Any) -> None:
            self.test_btn.setText("测试书源")
            self._on_test_done(sid, result)

        def failed(message: str) -> None:
            self.test_btn.setText("测试书源")
            if not self._closed:
                self.test_btn.setEnabled(True)
            self._on_test_failed(message)

        return self._start_task(
            "legado-test",
            lambda: self.plugin.test_legado_source(sid, keyword),
            done,
            failed,
            only_latest=True,
        )

    @staticmethod
    def _format_test_result(result: Mapping[str, Any]) -> tuple[str, bool]:
        status = str(result.get("status") or "").lower()
        ok = bool(result.get("ok", status == "ok"))
        elapsed = int(result.get("elapsed_ms", 0) or 0)
        if ok:
            searched = int(result.get("searched", 0) or 0)
            chapters = int(result.get("chapters", 0) or 0)
            content_length = int(result.get("content_length", 0) or 0)
            title = str(result.get("title") or "").strip()
            title_part = f"《{title}》" if title else "首条结果"
            return (
                f"测试成功（耗时 {elapsed} ms）：搜索 {searched} 条 · "
                f"{title_part} · 目录 {chapters} 章 · 首章 {content_length} 字",
                True,
            )
        message = str(
            result.get("error") or result.get("message") or "未知错误"
        ).strip()
        if status == "unsupported":
            return f"测试不支持：{message}（耗时 {elapsed} ms）", False
        return f"测试失败（耗时 {elapsed} ms）：{message}", False

    def _on_test_done(self, sid: str, result: Any) -> None:
        data = result if isinstance(result, Mapping) else {}
        text, ok = self._format_test_result(data)
        self._test_results[sid] = text
        if self._selected_source_id == sid:
            self.detail_test_label.setText(text)
        self._set_status(f"书源测试结果 — {text}", error=not ok)
        self.reload_sources()
        if not self._closed:
            self.test_btn.setEnabled(True)

    def _on_test_failed(self, message: str) -> None:
        sid = self._selected_source_id
        text = f"测试失败：{message}"
        if sid:
            self._test_results[sid] = text
            if self._selected_source_id == sid:
                self.detail_test_label.setText(text)
        self._set_status(text, error=True)

    # ========================================================== batch actions
    def _current_page_records(self) -> list[Any]:
        start = self._page * PAGE_SIZE
        return self._filtered_records[start : start + PAGE_SIZE]

    def _on_enable_page_runnable(self) -> None:
        if self._closed:
            return
        ids: list[str] = []
        for record in self._current_page_records():
            if bool(_rec_get(record, "supports_js", True)):
                sid = str(_rec_get(record, "source_id", "") or "")
                if sid:
                    ids.append(sid)
        if not ids:
            self._set_status("本页没有可启用的纯规则书源。", error=True)
            return
        self._reset_clear_armed()
        try:
            result = self.plugin.batch_set_legado_enabled(ids, True)
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"批量启用失败：{exc}", error=True)
            return
        updated = int(_rec_get(result, "updated", len(ids)) or 0)
        rejected = int(_rec_get(result, "rejected", 0) or 0)
        self._set_status(
            f"本页纯规则书源已启用 {updated} 个"
            + (f"（{rejected} 个被拒绝）" if rejected else "")
            + "。提示：单次搜索最多使用前 15 个已启用的纯规则书源。"
        )
        self.reload_sources()
        if updated:
            self.sourcesChanged.emit()

    def _on_disable_all(self) -> None:
        if self._closed:
            return
        self._reset_clear_armed()
        try:
            enabled_records = list(
                self.plugin.list_legado_sources(
                    enabled_only=True, offset=0, limit=None
                )
            )
            ids = [
                str(_rec_get(record, "source_id", "") or "")
                for record in enabled_records
            ]
            ids = [sid for sid in ids if sid]
            if not ids:
                self._set_status("当前没有已启用的 Legado 书源。")
                return
            result = self.plugin.batch_set_legado_enabled(ids, False)
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"批量禁用失败：{exc}", error=True)
            return
        updated = int(_rec_get(result, "updated", len(ids)) or 0)
        self._set_status(f"已禁用全部 {updated} 个已启用的 Legado 书源。")
        self.reload_sources()
        if updated:
            self.sourcesChanged.emit()

    def _on_clear_all(self) -> None:
        if self._closed:
            return
        if not self._clear_armed:
            try:
                stats = self.plugin.legado_stats()
                total = int(_rec_get(stats, "total", 0) or 0)
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"读取书源数量失败：{exc}", error=True)
                return
            if total <= 0:
                self._set_status("当前没有可清空的 Legado 书源。")
                return
            self._clear_armed = True
            self.clear_all_btn.setText("确认清空全部？")
            self._set_status(
                f"将永久删除全部 {total} 条 Legado 书源。再次点击“确认清空全部？”执行清空。"
            )
            return
        self._reset_clear_armed()
        try:
            removed = int(self.plugin.clear_legado_sources() or 0)
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"清空书源失败：{exc}", error=True)
            return
        self._test_results.clear()
        self._selected_source_id = ""
        self._page = 0
        self._set_status(f"已清空全部 {removed} 条 Legado 书源。")
        self.reload_sources(keep_selection=False)
        self.sourcesChanged.emit()
