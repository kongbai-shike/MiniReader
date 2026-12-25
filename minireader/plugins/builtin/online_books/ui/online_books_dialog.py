"""在线书架对话框 —— 在线书籍的搜索、详情、书架、历史与渠道管理界面。

界面只依赖 :mod:`minireader.qt` 的兼容导出，既能在 Qt 5（PyQt5）上运行，也能在
Qt 6（PySide6）上运行；文件内不出现任何具体的 Qt 绑定名称，也不硬编码颜色值：
所有颜色来自 :mod:`minireader.ui.theme` 的活动调色板，主题切换时重新套用样式表。

所有网络/磁盘密集操作（搜索、详情、目录、封面、健康检查、打开书籍、渠道状态
变更）都不在 GUI 线程执行：它们运行在后台 ``QThread`` 中，结果通过 Qt 信号排队
回到对话框线程。每个任务有递增令牌；较旧的同类任务结果、或对话框关闭之后才
到达的结果一律丢弃。对话框关闭时会断开结果回调，因此插件停用/卸载后不再有
悬空回调触碰已经关闭的界面。
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Mapping
from typing import Any

from minireader.core.formats import dialog_filters
from minireader.plugins.builtin.online_books.models import OnlineBookMeta
from minireader.ui import theme
from minireader.plugins.builtin.online_books.ui.legado_sources_widget import LegadoSourcesWidget
from minireader.qt import (
    QCheckBox,
    QComboBox,
    QDesktopServices,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPixmap,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSize,
    QTabWidget,
    QThread,
    QTimer,
    Qt,
    QUrl,
    QVBoxLayout,
    QWidget,
    Signal,
)

logger = logging.getLogger(__name__)

#: 对话框已经关闭、但仍有后台任务在收尾的线程。保留强引用直到线程结束，
#: 避免 Qt 在运行中的 QThread 上销毁其 Python 包装对象。
_ORPHAN_THREADS: set["_BackgroundTask"] = set()

#: 渠道配置里常见的敏感字段名片段。即使渠道清单忘了声明 ``secret``，
#: 对话框也不会把保存的令牌/密码以明文显示在输入框里。
_SECRET_FIELD_HINTS = (
    "token", "cookie", "secret", "password", "passwd", "apikey", "api_key", "authorization",
)


def _discard_orphan(thread: "_BackgroundTask") -> None:
    _ORPHAN_THREADS.discard(thread)


def _rec_get(record: Any, key: str, default: Any = None) -> Any:
    """Read *key* from attribute-access records and plain mappings alike."""
    if record is None:
        return default
    if isinstance(record, Mapping):
        value = record.get(key, default)
        return default if value is None else value
    value = getattr(record, key, default)
    return default if value is None else value


def _record_dict(record: Any) -> dict:
    if isinstance(record, Mapping):
        return dict(record)
    try:
        return dict(vars(record))
    except TypeError:
        return {}


def _is_secret_schema_field(key: str, desc: Mapping) -> bool:
    if bool(desc.get("secret")):
        return True
    lowered = str(key).lower()
    return any(hint in lowered for hint in _SECRET_FIELD_HINTS)


def _format_timestamp(value: Any) -> str:
    """Format a stored epoch timestamp for shelf/history rows; empty if unknown."""
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return ""
    if stamp <= 0:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp))
    except (OverflowError, OSError, ValueError):
        return ""


class _BackgroundTask(QThread):
    """One off-GUI-thread callable whose outcome is delivered by queued signals."""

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
            logger.warning("online books background task %s failed: %s", self._token, exc)
            self.failed.emit(self._token, message)
        else:
            self.succeeded.emit(self._token, result)


class OnlineBooksDialog(QWidget):
    """Non-modal online-books window owned by the ``online_books`` plugin."""

    def __init__(self, plugin: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.plugin = plugin
        self.setObjectName("OnlineBooksDialog")
        self.setWindowTitle("在线书架")
        self.setWindowFlags(Qt.Tool | Qt.WindowTitleHint | Qt.WindowCloseButtonHint)
        self.resize(1120, 720)
        self.setMinimumSize(900, 580)

        self._closed = False
        self._task_seq = 0
        self._tasks: dict[str, tuple[str, Callable | None, Callable | None, bool]] = {}
        self._latest: dict[str, str] = {}
        self._threads: dict[str, _BackgroundTask] = {}

        # ---- search state
        self._search_results: list[OnlineBookMeta] = []
        self._search_checkboxes: dict[str, QCheckBox] = {}
        self._search_checked_ids: dict[str, bool] = {}
        self._search_channel_id = ""
        self._usable_search_ids: list[str] = []
        self._filling_search = False

        # ---- detail state
        self._detail_meta: OnlineBookMeta | None = None
        self._detail_loaded = False
        self._detail_chapters: list[Any] = []
        self._detail_toc_meta_id = ""
        self._opening = False

        # ---- shelf / history state
        self._shelf_entries: list[dict[str, Any]] = []
        self._history_entries: list[Any] = []
        self._filling_shelf = False
        self._filling_history = False

        # ---- channel state
        self._channel_infos: list[Any] = []
        self._channel_fields: dict[str, tuple[str, QWidget]] = {}
        self._selected_channel_id = ""
        self._channel_populating = False
        self._channel_busy = False

        # ---- explore state
        self._explore_sources: list[dict[str, str]] = []
        self._explore_categories: list[dict[str, Any]] = []
        self._explore_results: list[OnlineBookMeta] = []
        self._explore_source_id = ""
        self._explore_active_category: dict[str, Any] | None = None
        self._explore_page = 1
        self._explore_busy = False
        # Async request generations: a result is only allowed to update the UI
        # when it still belongs to the latest request for that part of the view.
        self._explore_sources_seq = 0
        self._explore_categories_seq = 0
        self._explore_results_seq = 0

        self._build_ui()
        self.apply_theme()

        # Populate purely local state synchronously; nothing here does network I/O.
        self._refresh_search_channels()
        self._refresh_shelf()
        self._refresh_history()
        self._refresh_channels()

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
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("在线书架")
        title.setObjectName("SectionTitle")
        subtitle = QLabel("聚合阅读在线电子书 · 不写入本地书库")
        subtitle.setObjectName("MutedText")
        header.addWidget(title)
        header.addSpacing(10)
        header.addWidget(subtitle)
        header.addStretch(1)
        self.close_btn = self._button("关闭", name="CloseDialogButton")
        self.close_btn.clicked.connect(self.close)
        header.addWidget(self.close_btn)
        root.addLayout(header)

        # Status labels are used while building each page, so create them first.
        self.detail_status_label = self._make_status_label("DetailStatusLabel")
        self.search_status_label = self._make_status_label("SearchStatusLabel")
        self.shelf_status_label = self._make_status_label("ShelfStatusLabel")
        self.history_status_label = self._make_status_label("HistoryStatusLabel")
        self.channel_status_label = self._make_status_label("ChannelStatusLabel")
        self.explore_status_label = self._make_status_label("ExploreStatusLabel")
        self.search_status_label.setText("输入关键词并选择渠道后开始搜索。")

        self.tabs = QTabWidget()
        self.tabs.setObjectName("OnlineBooksTabs")
        root.addWidget(self.tabs, 1)

        self.search_page = self._build_search_page()
        self.shelf_page = self._build_shelf_page()
        self.history_page = self._build_history_page()
        self.channels_page = self._build_channels_page()
        self.legado_page = LegadoSourcesWidget(self.plugin)
        self.explore_page = self._build_explore_page()
        self.tabs.addTab(self.search_page, "搜索与发现")
        self.tabs.addTab(self.shelf_page, "在线书架")
        self.tabs.addTab(self.history_page, "阅读历史")
        self.tabs.addTab(self.channels_page, "渠道管理")
        self.tabs.addTab(self.legado_page, "Legado 书源")
        self.tabs.addTab(self.explore_page, "发现")
        self.legado_page.sourcesChanged.connect(self._on_legado_sources_changed)
        self.tabs.currentChanged.connect(self._on_tab_changed)

    def _make_status_label(self, name: str) -> QLabel:
        label = QLabel("")
        label.setObjectName("StatusText")
        label.setProperty("error", "false")
        label.setWordWrap(True)
        label.setProperty("role_name", name)
        return label

    def _build_search_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("BooksPage")
        outer = QVBoxLayout(page)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(8)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addWidget(QLabel("关键词"))
        self.search_input = QLineEdit()
        self.search_input.setObjectName("SearchInput")
        self.search_input.setPlaceholderText("输入书名或作者，回车搜索")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.returnPressed.connect(self._on_search_requested)
        bar.addWidget(self.search_input, 1)
        self.search_btn = self._button("搜索", primary=True, name="SearchButton")
        self.search_btn.clicked.connect(self._on_search_requested)
        bar.addWidget(self.search_btn)
        outer.addLayout(bar)

        options_row = QHBoxLayout()
        options_row.setSpacing(8)
        options_row.addWidget(QLabel("搜索方式"))
        self.search_mode_combo = QComboBox()
        self.search_mode_combo.setObjectName("SearchModeCombo")
        self.search_mode_combo.addItem("按书名", "title")
        self.search_mode_combo.addItem("按作者", "author")
        self.search_mode_combo.setToolTip("选择按书名或按作者检索；不同渠道支持的检索方式可能不同。")
        options_row.addWidget(self.search_mode_combo)
        options_row.addSpacing(8)
        options_row.addWidget(QLabel("搜索渠道"))
        self.search_channel_combo = QComboBox()
        self.search_channel_combo.setObjectName("SearchChannelCombo")
        self.search_channel_combo.setMinimumWidth(220)
        self.search_channel_combo.setToolTip("选择“全部已启用渠道”，或只搜索某一个已启用的在线渠道。")
        self.search_channel_combo.currentIndexChanged.connect(self._on_search_channel_changed)
        options_row.addWidget(self.search_channel_combo, 1)
        outer.addLayout(options_row)
        # 兼容旧代码的属性名；渠道筛选现在是下拉框，不再使用复选框。
        self.search_channels_layout = QHBoxLayout()

        body = QHBoxLayout()
        body.setSpacing(12)
        left = QVBoxLayout()
        left.setSpacing(6)
        self.search_results = QListWidget()
        self.search_results.setObjectName("SearchResultsList")
        self.search_results.setMinimumWidth(300)
        self.search_results.currentRowChanged.connect(self._on_search_row_changed)
        left.addWidget(self.search_results, 1)
        left.addWidget(self.search_status_label)
        body.addLayout(left, 2)

        self.detail_panel = self._build_detail_panel()
        body.addWidget(self.detail_panel, 3)
        outer.addLayout(body, 1)
        return page

    def _build_detail_panel(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("DetailPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(6, 0, 0, 0)
        layout.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(12)
        self.detail_cover_label = QLabel("无封面")
        self.detail_cover_label.setObjectName("CoverPlaceholder")
        self.detail_cover_label.setAlignment(Qt.AlignCenter)
        self.detail_cover_label.setFixedSize(96, 128)
        self.detail_cover_label.setWordWrap(True)
        top.addWidget(self.detail_cover_label, 0, Qt.AlignTop)
        info = QVBoxLayout()
        info.setSpacing(4)
        self.detail_title_label = QLabel("请选择一本书查看详情")
        self.detail_title_label.setObjectName("DetailTitle")
        self.detail_title_label.setWordWrap(True)
        self.detail_meta_label = QLabel("")
        self.detail_meta_label.setObjectName("MutedText")
        self.detail_meta_label.setWordWrap(True)
        self.detail_status_label = self._make_status_label("DetailStatusLabel")
        info.addWidget(self.detail_title_label)
        info.addWidget(self.detail_meta_label)
        info.addWidget(self.detail_status_label)
        info.addStretch(1)
        top.addLayout(info, 1)
        layout.addLayout(top)

        section = QLabel("内容简介")
        section.setObjectName("MutedText")
        layout.addWidget(section)
        self.detail_summary = QPlainTextEdit()
        self.detail_summary.setObjectName("SummaryView")
        self.detail_summary.setReadOnly(True)
        self.detail_summary.setPlaceholderText("书籍简介会显示在这里。")
        self.detail_summary.setMaximumHeight(150)
        layout.addWidget(self.detail_summary)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.detail_shelf_btn = self._button("加入书架", name="DetailAddShelfButton")
        self.detail_read_btn = self._button("立即阅读", primary=True, name="DetailReadButton")
        self.detail_toc_btn = self._button("查看目录", name="DetailTocButton")
        self.detail_refresh_btn = self._button("刷新详情", name="DetailRefreshButton")
        self.detail_shelf_btn.clicked.connect(self._on_detail_add_shelf)
        self.detail_read_btn.clicked.connect(self._on_detail_read)
        self.detail_toc_btn.clicked.connect(self._on_detail_toc_requested)
        self.detail_refresh_btn.clicked.connect(self._on_detail_refresh)
        actions.addWidget(self.detail_shelf_btn)
        actions.addWidget(self.detail_read_btn)
        actions.addWidget(self.detail_toc_btn)
        actions.addWidget(self.detail_refresh_btn)
        actions.addStretch(1)
        layout.addLayout(actions)

        toc_title = QLabel("目录")
        toc_title.setObjectName("MutedText")
        self.detail_toc_title = toc_title
        layout.addWidget(toc_title)
        self.detail_toc_list = QListWidget()
        self.detail_toc_list.setObjectName("TocList")
        self.detail_toc_list.setMaximumHeight(190)
        self.detail_toc_list.itemClicked.connect(self._on_toc_item_activated)
        self.detail_toc_list.itemActivated.connect(self._on_toc_item_activated)
        layout.addWidget(self.detail_toc_list, 1)
        toc_title.setVisible(False)
        self.detail_toc_list.setVisible(False)
        self._update_detail_buttons()
        return panel

    def _build_shelf_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("BooksPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        top = QHBoxLayout()
        top.setSpacing(8)
        self.shelf_summary_label = QLabel("收藏的书籍保存在插件独立数据目录，不写入本地书库。")
        self.shelf_summary_label.setObjectName("MutedText")
        self.shelf_summary_label.setWordWrap(True)
        top.addWidget(self.shelf_summary_label, 1)
        self.shelf_filter_combo = QComboBox()
        self.shelf_filter_combo.setObjectName("ShelfFilterCombo")
        self.shelf_filter_combo.addItem("全部书籍", "all")
        self.shelf_filter_combo.addItem("在线书籍", "online")
        self.shelf_filter_combo.addItem("本地书库", "local")
        self.shelf_filter_combo.currentIndexChanged.connect(lambda _idx=0: self._refresh_shelf())
        top.addWidget(self.shelf_filter_combo)
        layout.addLayout(top)
        self.shelf_list = QListWidget()
        self.shelf_list.setObjectName("ShelfList")
        self.shelf_list.currentRowChanged.connect(self._on_shelf_selection_changed)
        self.shelf_list.itemDoubleClicked.connect(self._on_shelf_double_clicked)
        layout.addWidget(self.shelf_list, 1)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.shelf_import_local_btn = self._button("导入本地书…", name="ShelfImportLocalButton")
        self.shelf_import_local_btn.clicked.connect(self._on_shelf_import_local)
        self.shelf_refresh_btn = self._button("刷新", name="ShelfRefreshButton")
        self.shelf_continue_btn = self._button("继续阅读", primary=True, name="ShelfContinueButton")
        self.shelf_remove_btn = self._button("移出书架", name="ShelfRemoveButton")
        self.shelf_refresh_btn.clicked.connect(self._refresh_shelf)
        self.shelf_continue_btn.clicked.connect(self._on_shelf_continue)
        self.shelf_remove_btn.clicked.connect(self._on_shelf_remove)
        actions.addWidget(self.shelf_import_local_btn)
        actions.addWidget(self.shelf_refresh_btn)
        actions.addStretch(1)
        actions.addWidget(self.shelf_continue_btn)
        actions.addWidget(self.shelf_remove_btn)
        layout.addLayout(actions)
        layout.addWidget(self.shelf_status_label)
        return page

    def _build_history_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("BooksPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        self.history_summary_label = QLabel("阅读历史仅记录在插件独立数据目录中。")
        self.history_summary_label.setObjectName("MutedText")
        self.history_summary_label.setWordWrap(True)
        layout.addWidget(self.history_summary_label)
        self.history_list = QListWidget()
        self.history_list.setObjectName("HistoryList")
        self.history_list.currentRowChanged.connect(self._on_history_selection_changed)
        self.history_list.itemDoubleClicked.connect(self._on_history_double_clicked)
        layout.addWidget(self.history_list, 1)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.history_refresh_btn = self._button("刷新", name="HistoryRefreshButton")
        self.history_continue_btn = self._button("继续阅读", primary=True, name="HistoryContinueButton")
        self.history_add_shelf_btn = self._button("加入书架", name="HistoryAddShelfButton")
        self.history_remove_btn = self._button("删除记录", name="HistoryRemoveButton")
        self.history_refresh_btn.clicked.connect(self._refresh_history)
        self.history_continue_btn.clicked.connect(self._on_history_continue)
        self.history_add_shelf_btn.clicked.connect(self._on_history_add_shelf)
        self.history_remove_btn.clicked.connect(self._on_history_remove)
        actions.addWidget(self.history_refresh_btn)
        actions.addStretch(1)
        actions.addWidget(self.history_continue_btn)
        actions.addWidget(self.history_add_shelf_btn)
        actions.addWidget(self.history_remove_btn)
        layout.addLayout(actions)
        layout.addWidget(self.history_status_label)
        return page

    def _build_channels_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("BooksPage")
        outer = QHBoxLayout(page)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(12)

        left = QVBoxLayout()
        left.setSpacing(6)
        left.addWidget(QLabel("在线渠道"))
        self.channel_list = QListWidget()
        self.channel_list.setObjectName("ChannelList")
        self.channel_list.setFixedWidth(230)
        self.channel_list.currentRowChanged.connect(self._on_channel_row_changed)
        left.addWidget(self.channel_list, 1)
        outer.addLayout(left)

        self.channel_scroll = QScrollArea()
        self.channel_scroll.setObjectName("ChannelDetailPanel")
        self.channel_scroll.setWidgetResizable(True)
        self.channel_scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        content.setObjectName("ChannelDetailContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 8, 14, 12)
        layout.setSpacing(8)

        self.channel_name_label = QLabel("请选择一个渠道")
        self.channel_name_label.setObjectName("SectionTitle")
        self.channel_name_label.setWordWrap(True)
        layout.addWidget(self.channel_name_label)
        self.channel_meta_label = QLabel("")
        self.channel_meta_label.setObjectName("MutedText")
        self.channel_meta_label.setWordWrap(True)
        layout.addWidget(self.channel_meta_label)
        self.channel_description_label = QLabel("")
        self.channel_description_label.setObjectName("ChannelDescription")
        self.channel_description_label.setWordWrap(True)
        layout.addWidget(self.channel_description_label)
        self.channel_caps_label = QLabel("")
        self.channel_caps_label.setObjectName("ChannelCapabilities")
        self.channel_caps_label.setWordWrap(True)
        layout.addWidget(self.channel_caps_label)
        self.channel_compliance_label = QLabel("")
        self.channel_compliance_label.setObjectName("ComplianceNote")
        self.channel_compliance_label.setWordWrap(True)
        layout.addWidget(self.channel_compliance_label)
        self.channel_error_label = QLabel("")
        self.channel_error_label.setObjectName("ChannelErrors")
        self.channel_error_label.setWordWrap(True)
        layout.addWidget(self.channel_error_label)
        self.channel_health_label = QLabel("最近自检：尚未检测")
        self.channel_health_label.setObjectName("ChannelHealth")
        self.channel_health_label.setWordWrap(True)
        layout.addWidget(self.channel_health_label)

        form_title = QLabel("渠道配置")
        form_title.setObjectName("MutedText")
        layout.addWidget(form_title)
        self.channel_form_widget = QWidget()
        self.channel_form_widget.setObjectName("ChannelConfigForm")
        self.channel_form = QFormLayout(self.channel_form_widget)
        self.channel_form.setContentsMargins(0, 0, 0, 0)
        self.channel_form.setSpacing(8)
        layout.addWidget(self.channel_form_widget)

        actions = QGridLayout()
        actions.setHorizontalSpacing(8)
        actions.setVerticalSpacing(8)
        self.channel_enable_btn = self._button("启用", primary=True, name="ChannelEnableButton")
        self.channel_disable_btn = self._button("禁用", name="ChannelDisableButton")
        self.channel_check_btn = self._button("检测状态", name="ChannelCheckButton")
        self.channel_save_btn = self._button("保存配置", name="ChannelSaveButton")
        self.channel_folder_btn = self._button("打开用户渠道目录", name="ChannelFolderButton")
        self.channel_refresh_btn = self._button("刷新渠道", name="ChannelRefreshButton")
        self.channel_enable_btn.clicked.connect(self._on_channel_enable)
        self.channel_disable_btn.clicked.connect(self._on_channel_disable)
        self.channel_check_btn.clicked.connect(self._on_channel_check)
        self.channel_save_btn.clicked.connect(self._on_channel_save)
        self.channel_folder_btn.clicked.connect(self._on_channel_open_folder)
        self.channel_refresh_btn.clicked.connect(self._on_channel_refresh)
        actions.addWidget(self.channel_enable_btn, 0, 0)
        actions.addWidget(self.channel_disable_btn, 0, 1)
        actions.addWidget(self.channel_check_btn, 0, 2)
        actions.addWidget(self.channel_save_btn, 1, 0)
        actions.addWidget(self.channel_folder_btn, 1, 1)
        actions.addWidget(self.channel_refresh_btn, 1, 2)
        layout.addLayout(actions)
        layout.addWidget(self.channel_status_label)
        layout.addStretch(1)

        self.channel_scroll.setWidget(content)
        outer.addWidget(self.channel_scroll, 1)
        return page

    def _build_explore_page(self) -> QWidget:
        """Build the sixth tab: source discovery, paging and lightweight actions."""
        page = QWidget()
        page.setObjectName("ExplorePage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        hint = QLabel("选择已启用且支持发现的书源，再选择分类浏览；结果可查看详情、加入书架或直接阅读。")
        hint.setObjectName("MutedText")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        source_row = QHBoxLayout()
        source_row.setSpacing(8)
        source_row.addWidget(QLabel("发现书源"))
        self.explore_source_combo = QComboBox()
        self.explore_source_combo.setObjectName("ExploreSourceCombo")
        self.explore_source_combo.currentIndexChanged.connect(self._on_explore_source_changed)
        source_row.addWidget(self.explore_source_combo, 1)
        self.explore_refresh_btn = self._button("刷新书源", name="ExploreRefreshSourcesButton")
        self.explore_refresh_btn.clicked.connect(self._on_explore_refresh_sources)
        source_row.addWidget(self.explore_refresh_btn)
        layout.addLayout(source_row)

        columns = QHBoxLayout()
        columns.setSpacing(10)

        category_column = QVBoxLayout()
        category_column.setSpacing(5)
        category_column.addWidget(QLabel("分类"))
        self.explore_category_list = QListWidget()
        self.explore_category_list.setObjectName("ExploreCategoryList")
        self.explore_category_list.setMaximumHeight(150)
        self.explore_category_list.itemClicked.connect(self._on_explore_category_clicked)
        self.explore_category_list.itemActivated.connect(self._on_explore_category_clicked)
        category_column.addWidget(self.explore_category_list)
        columns.addLayout(category_column, 1)

        results_column = QVBoxLayout()
        results_column.setSpacing(5)
        results_column.addWidget(QLabel("发现结果"))
        self.explore_results_list = QListWidget()
        self.explore_results_list.setObjectName("ExploreResultsList")
        self.explore_results_list.currentRowChanged.connect(self._on_explore_result_changed)
        results_column.addWidget(self.explore_results_list, 1)

        pager = QHBoxLayout()
        pager.setSpacing(8)
        self.explore_prev_btn = self._button("上一页", name="ExplorePrevButton")
        self.explore_next_btn = self._button("下一页", name="ExploreNextButton")
        self.explore_prev_btn.clicked.connect(self._on_explore_prev_page)
        self.explore_next_btn.clicked.connect(self._on_explore_next_page)
        self.explore_page_label = QLabel("第 1 页")
        self.explore_page_label.setObjectName("ExplorePageLabel")
        pager.addWidget(self.explore_prev_btn)
        pager.addWidget(self.explore_page_label)
        pager.addWidget(self.explore_next_btn)
        pager.addStretch(1)
        results_column.addLayout(pager)
        columns.addLayout(results_column, 2)
        layout.addLayout(columns, 1)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.explore_detail_btn = self._button("查看详情", name="ExploreDetailButton")
        self.explore_shelf_btn = self._button("加入书架", name="ExploreShelfButton")
        self.explore_read_btn = self._button("开始阅读", primary=True, name="ExploreReadButton")
        self.explore_detail_btn.clicked.connect(self._on_explore_detail)
        self.explore_shelf_btn.clicked.connect(self._on_explore_add_shelf)
        self.explore_read_btn.clicked.connect(self._on_explore_read)
        actions.addWidget(self.explore_detail_btn)
        actions.addWidget(self.explore_shelf_btn)
        actions.addWidget(self.explore_read_btn)
        actions.addStretch(1)
        layout.addLayout(actions)
        layout.addWidget(self.explore_status_label)
        # Convenience aliases for integrations and UI tests.
        self.explore_sources_combo = self.explore_source_combo
        self.explore_refresh_sources_btn = self.explore_refresh_btn
        self.explore_categories_list = self.explore_category_list
        self.explore_add_shelf_btn = self.explore_shelf_btn
        self._update_explore_buttons()
        return page

    # =============================================================== styling
    def apply_theme(self) -> None:
        """Re-apply the dialog stylesheet from the host's active theme palette."""
        p = theme.PALETTE
        x = theme.ACTIVE_EXTRAS
        self.setStyleSheet(
            f"""
            QWidget#OnlineBooksDialog {{
                background: {p['bg']};
                color: {p['fg']};
            }}
            QWidget#OnlineBooksDialog QLabel {{
                color: {p['fg']};
                background: transparent;
            }}
            QLabel#SectionTitle {{
                color: {p['fg']};
                font-size: 17px;
                font-weight: 600;
            }}
            QLabel#MutedText {{
                color: {p['muted']};
            }}
            QLabel#StatusText {{
                color: {p['muted']};
            }}
            QLabel#StatusText[error="true"] {{
                color: {p['warn']};
            }}
            QLabel#CoverPlaceholder {{
                color: {p['muted']};
                background: {p['card']};
                border: 1px solid {p['border']};
                border-radius: 8px;
            }}
            QLabel#DetailTitle {{
                color: {p['fg']};
                font-size: 16px;
                font-weight: 600;
            }}
            QLabel#ComplianceNote {{
                color: {p['warn']};
                background: {p['card']};
                border: 1px solid {p['border']};
                border-left: 3px solid {p['warn']};
                border-radius: 6px;
                padding: 8px 10px;
            }}
            QLabel#ChannelErrors {{
                color: {p['warn']};
                background: {p['card']};
                border: 1px solid {p['border']};
                border-radius: 6px;
                padding: 6px 8px;
            }}
            QLabel#ChannelDescription, QLabel#ChannelCapabilities,
            QLabel#ChannelHealth, QLabel#ChannelMeta {{
                color: {p['fg']};
            }}
            QLineEdit, QPlainTextEdit {{
                background: {p['field']};
                color: {p['fg']};
                border: 1px solid {p['border']};
                border-radius: 8px;
                padding: 6px 8px;
                selection-background-color: {p['accent']};
                selection-color: {p['bg']};
            }}
            QLineEdit:focus, QPlainTextEdit:focus {{
                border: 1px solid {p['accent']};
            }}
            QPlainTextEdit#SummaryView {{
                padding: 8px;
            }}
            QPushButton {{
                background: {p['card']};
                color: {p['fg']};
                border: 1px solid {p['border']};
                border-radius: 8px;
                padding: 6px 14px;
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
            QTabWidget::pane {{
                border: 1px solid {p['border']};
                border-radius: 10px;
                background: {p['panel']};
                top: -1px;
            }}
            QTabBar::tab {{
                background: {p['bg']};
                color: {p['muted']};
                padding: 7px 16px;
                margin-right: 4px;
                border: 1px solid {p['border']};
                border-bottom: none;
                border-top-left-radius: 8px;
                border-top-right-radius: 8px;
            }}
            QTabBar::tab:selected {{
                background: {p['panel']};
                color: {p['fg']};
                font-weight: 600;
            }}
            QTabBar::tab:hover {{
                color: {p['fg']};
                background: {p['hover']};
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
            QScrollArea {{
                background: transparent;
                border: none;
            }}
            QWidget#ChannelDetailContent, QWidget#DetailPanel,
            QWidget#BooksPage {{
                background: transparent;
            }}
            QToolTip {{
                background: {x['tooltip_bg']};
                color: {x['tooltip_fg']};
                border: 1px solid {x['tooltip_border']};
                padding: 4px 6px;
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 10px;
                margin: 2px;
            }}
            QScrollBar::handle:vertical {{
                background: {x['scrollbar_handle']};
                border-radius: 4px;
                min-height: 24px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: {x['scrollbar_handle_hover']};
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0;
            }}
            """
        )
        legado_page = getattr(self, "legado_page", None)
        if legado_page is not None:
            legado_page.apply_theme()
        self.update()

    def _set_status(self, label: QLabel, text: str, *, error: bool = False) -> None:
        label.setText(text)
        label.setProperty("error", "true" if error else "false")
        style = label.style()
        if style is not None:
            style.unpolish(label)
            style.polish(label)

    def _current_status_label(self) -> QLabel:
        index = self.tabs.currentIndex()
        labels = (
            self.search_status_label,
            self.shelf_status_label,
            self.history_status_label,
            self.channel_status_label,
            self.legado_page.status_label,
            self.explore_status_label,
        )
        if 0 <= index < len(labels):
            return labels[index]
        return self.search_status_label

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
        thread = _BackgroundTask(token, fn)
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

    def _on_thread_finished(self, thread: _BackgroundTask) -> None:
        for token, candidate in list(self._threads.items()):
            if candidate is thread:
                self._threads.pop(token, None)
                break

    def _on_task_succeeded(self, token: str, result: Any) -> None:
        task = self._tasks.pop(token, None)
        if task is None or self._closed:
            return
        kind, on_success, _on_error, only_latest = task
        if only_latest and self._latest.get(kind) != token:
            return
        if on_success is None:
            return
        try:
            on_success(result)
        except Exception:  # noqa: BLE001 - a UI callback bug must not crash the host
            logger.exception("online books task %s result handler failed", token)
            self._set_status(self._current_status_label(), "界面更新失败，详情请查看日志。", error=True)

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
                logger.exception("online books task %s error handler failed", token)

    def shutdown(self) -> None:
        """Detach every pending result callback; safe to call more than once."""
        legado_page = getattr(self, "legado_page", None)
        if legado_page is not None:
            legado_page.shutdown()
        if self._closed:
            return
        self._closed = True
        self._tasks.clear()
        self._latest.clear()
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
                _ORPHAN_THREADS.add(thread)
                thread.finished.connect(lambda t=thread: _discard_orphan(t))
                thread.finished.connect(thread.deleteLater)
                thread.quit()
            else:
                thread.deleteLater()

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt event name
        self.shutdown()
        callback = getattr(self.plugin, "_on_dialog_closed", None)
        if callable(callback):
            try:
                callback(self)
            except Exception:  # noqa: BLE001
                logger.exception("online books plugin close notification failed")
        super().closeEvent(event)

    # ================================================================ tabs
    def _on_tab_changed(self, _index: int) -> None:
        index = self.tabs.currentIndex()
        if index == 1:
            self._refresh_shelf()
        elif index == 2:
            self._refresh_history()
        elif index == 3:
            self._refresh_channels()
        elif index == 4:
            self.legado_page.refresh_sources()
        elif index == 5:
            self._refresh_explore_sources()
        elif index == 0:
            self._refresh_search_channels()

    def _on_legado_sources_changed(self) -> None:
        """Keep search availability and channel status in sync with source state."""
        if self._closed:
            return
        self._refresh_search_channels()
        self._refresh_channels()
        if not self._closed and hasattr(self, "explore_source_combo"):
            self._refresh_explore_sources()

    # =============================================================== search
    def _channel_info_map(self) -> dict[str, Any]:
        manager = getattr(self.plugin, "channel_manager", None)
        if manager is None:
            return {}
        try:
            infos = manager.list_channels(include_disabled=True)
        except Exception:  # noqa: BLE001
            logger.exception("cannot list online channels")
            return {}
        result: dict[str, Any] = {}
        for info in infos or []:
            cid = str(info.get("id") or "")
            if cid:
                result[cid] = info
        return result

    def _channel_display_name(self, channel_id: str) -> str:
        info = self._channel_info_map().get(channel_id)
        return str(info.get("name") or channel_id) if info is not None else channel_id

    def _channel_status_text(self, info: Any) -> str:
        """Human-readable channel state shared by the list, detail and filter."""
        if not isinstance(info, Mapping):
            info = _record_dict(info)
        health = info.get("health")
        health_data = _record_dict(health) if health is not None else {}
        status = str(info.get("status") or "")
        if (
            bool(info.get("synthetic"))
            or bool(info.get("init_error"))
            or status == "error"
            or str(health_data.get("status") or "").lower() == "error"
        ):
            return "异常"
        if not bool(info.get("available", True)):
            return "不可用"
        schema = info.get("config_schema") or {}
        config = info.get("config") or {}
        if isinstance(schema, Mapping) and isinstance(config, Mapping):
            for key, desc in schema.items():
                desc = desc if isinstance(desc, Mapping) else {}
                if not bool(desc.get("required")):
                    continue
                value = config.get(key)
                if value is None or (isinstance(value, str) and not value.strip()):
                    return "未配置"
        if status == "enabled" or bool(info.get("enabled")):
            return "可用"
        return "未启用"

    def _usable_search_channel_ids(self) -> list[str]:
        usable: list[str] = []
        for cid, info in self._channel_info_map().items():
            caps = info.get("capabilities") or {}
            if (
                bool(info.get("enabled"))
                and bool(info.get("available", True))
                and bool(caps.get("search", False))
                and not bool(info.get("init_error"))
            ):
                usable.append(cid)
        return usable

    def _refresh_search_channels(self) -> None:
        # The filter is a dropdown: preserve the chosen channel across channel
        # refreshes, but fall back to “all enabled channels” when it disappears.
        combo = self.search_channel_combo
        previous = ""
        try:
            data = combo.currentData()
            previous = "" if data in (None, "") else str(data)
        except Exception:  # noqa: BLE001
            previous = ""
        if not previous:
            previous = self._search_channel_id
        self._search_checkboxes = {}
        self._search_checked_ids = {}
        infos = self._channel_info_map()
        usable: list[Any] = []
        for info in infos.values():
            caps = info.get("capabilities") or {}
            if (
                bool(info.get("enabled"))
                and bool(info.get("available", True))
                and bool(caps.get("search", False))
                and not bool(info.get("init_error"))
            ):
                usable.append(info)
        self._usable_search_ids = [str(info.get("id") or "") for info in usable]
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("全部已启用渠道", "")
        for info in usable:
            cid = str(info.get("id") or "")
            combo.addItem(str(info.get("name") or cid), cid)
            desc = str(info.get("description") or "")
        index = combo.findData(previous) if previous else 0
        if index < 0:
            index = 0
        combo.setCurrentIndex(index)
        if not usable:
            combo.setItemText(0, "全部已启用渠道（暂无可用）")
        combo.setEnabled(bool(usable) and not self._closed)
        combo.blockSignals(False)
        selected = combo.currentData()
        self._search_channel_id = "" if selected in (None, "") else str(selected)
        self.search_btn.setEnabled(bool(usable) and not self._closed)

    def _checked_search_channel_ids(self) -> list[str]:
        """Selected channel filter: all usable channels unless one is chosen."""
        usable = list(self._usable_search_ids)
        if not usable:
            return []
        selected = ""
        try:
            data = self.search_channel_combo.currentData()
            selected = "" if data in (None, "") else str(data)
        except Exception:  # noqa: BLE001
            selected = self._search_channel_id
        if not selected:
            return usable
        return [selected] if selected in usable else []

    def _on_search_channel_changed(self, _index: int) -> None:
        data = self.search_channel_combo.currentData()
        self._search_channel_id = "" if data in (None, "") else str(data)

    def _search_partial_warnings(self, channel_ids: list[str]) -> list[str]:
        infos = self._channel_info_map()
        warnings: list[str] = []
        for cid in channel_ids:
            info = infos.get(cid)
            if info is None:
                continue
            health = _record_dict(info.get("health")) if info.get("health") is not None else {}
            last_error = str(info.get("last_error") or "").strip()
            unhealthy = bool(health) and (
                str(health.get("status") or "").lower() == "error"
            )
            if not last_error and not unhealthy:
                continue
            detail = last_error or str(health.get("message") or "最近自检异常")
            name = str(info.get("name") or cid)
            warnings.append(f"{name}（{detail}）")
        return warnings

    def _on_search_requested(self) -> None:
        if self._closed:
            return
        query = self.search_input.text().strip()
        if not query:
            self._set_status(self.search_status_label, "请输入要搜索的书名或作者。", error=True)
            self.search_input.setFocus()
            return
        channel_ids = self._checked_search_channel_ids()
        if not channel_ids:
            if not self._usable_search_ids:
                message = "暂无已启用的可用在线渠道，请先到“渠道管理”启用并配置渠道。"
            else:
                message = "所选渠道当前不可用，请重新选择搜索渠道。"
            self._set_status(self.search_status_label, message, error=True)
            return
        by = str(self.search_mode_combo.currentData() or "title")
        plugin = self.plugin
        self.search_btn.setEnabled(False)
        self._set_status(self.search_status_label, f"正在搜索“{query}”…")

        def work() -> Any:
            return plugin.search_books(query, by=by, page=1, channel_ids=channel_ids)

        def done(result: Any) -> None:
            self.search_btn.setEnabled(bool(self._usable_search_ids) and not self._closed)
            metas = [OnlineBookMeta.from_dict(item) for item in (result or [])]
            warnings = self._search_partial_warnings(channel_ids)
            self._show_search_results(metas, warnings=warnings)

        def failed(message: str) -> None:
            self.search_btn.setEnabled(bool(self._usable_search_ids) and not self._closed)
            self._show_search_results([])
            self._set_status(self.search_status_label, f"搜索失败：{message}", error=True)

        self._start_task("search", work, done, failed)

    def _show_search_results(self, metas: list[OnlineBookMeta], *, warnings: list[str] | None = None) -> None:
        self._search_results = list(metas)
        warning_text = "；".join(warnings or [])
        self._filling_search = True
        self.search_results.blockSignals(True)
        self.search_results.clear()
        for meta in self._search_results:
            title = meta.title or meta.remote_id
            author = meta.author or "佚名"
            channel = self._channel_display_name(meta.channel_id)
            parts = [title, author, channel]
            if meta.category:
                parts.append(f"分类：{meta.category}")
            if meta.latest_chapter:
                parts.append(f"最新章节：{meta.latest_chapter}")
            item = QListWidgetItem(" · ".join(parts))
            tooltip = "\n".join(piece for piece in (meta.intro, f"最新章节：{meta.latest_chapter}" if meta.latest_chapter else "", f"状态：{meta.status}" if meta.status else "") if piece)
            if tooltip:
                item.setToolTip(tooltip)
            self.search_results.addItem(item)
        self.search_results.setCurrentRow(-1)
        self.search_results.blockSignals(False)
        self._filling_search = False
        if not self._search_results:
            self._clear_detail()
            message = "未找到匹配的在线书籍，请更换关键词或渠道。"
            if warning_text:
                message = f"{message} 部分渠道可能出错：{warning_text}"
            self._set_status(self.search_status_label, message, error=bool(warning_text))
            return
        message = f"找到 {len(self._search_results)} 本在线书籍，选择一本查看详情。"
        if warning_text:
            message = f"{message} 部分渠道可能出错：{warning_text}"
        self._set_status(
            self.search_status_label,
            message,
            error=bool(warning_text),
        )
        self.search_results.setCurrentRow(0)

    def _on_search_row_changed(self, row: int) -> None:
        if self._filling_search or self._closed:
            return
        if not (0 <= row < len(self._search_results)):
            return
        self._request_detail(self._search_results[row])

    def _clear_detail(self) -> None:
        self._detail_meta = None
        self._detail_loaded = False
        self._detail_chapters = []
        self._detail_toc_meta_id = ""
        self.detail_title_label.setText("请选择一本书查看详情")
        self.detail_meta_label.setText("")
        self.detail_summary.setPlainText("")
        self.detail_cover_label.setPixmap(QPixmap())
        self.detail_cover_label.setText("无封面")
        self.detail_toc_list.clear()
        self.detail_toc_list.setVisible(False)
        self.detail_toc_title.setVisible(False)
        self._update_detail_buttons()

    def _request_detail(self, meta: OnlineBookMeta, *, announce: bool = True) -> None:
        if self._closed:
            return
        plugin = self.plugin
        prev = self._detail_meta
        self._detail_meta = meta
        self._detail_loaded = False
        self._detail_chapters = []
        self._detail_toc_meta_id = ""
        self.detail_title_label.setText(meta.title or meta.remote_id)
        initial_pieces = [
            meta.author or "佚名",
            f"来源渠道：{self._channel_display_name(meta.channel_id)}",
        ]
        if meta.category:
            initial_pieces.append(f"分类：{meta.category}")
        if meta.updated_at:
            initial_pieces.append(f"更新时间：{meta.updated_at}")
        if meta.latest_chapter:
            initial_pieces.append(f"最新章节：{meta.latest_chapter}")
        self.detail_meta_label.setText(" · ".join(initial_pieces))
        self.detail_summary.setPlainText("正在加载详情…" if announce else (self.detail_summary.toPlainText() or "正在加载详情…"))
        if prev is None or prev.id != meta.id:
            self.detail_toc_list.clear()
            self.detail_toc_list.setVisible(False)
            self.detail_toc_title.setVisible(False)
            self.detail_cover_label.setPixmap(QPixmap())
            self.detail_cover_label.setText("加载中…")
        self._update_detail_buttons()
        if announce:
            self._set_status(self.detail_status_label, "正在加载书籍详情…")

        def work() -> Any:
            return plugin.get_book_detail(meta.channel_id, meta.remote_id)

        def done(result: Any) -> None:
            detail = OnlineBookMeta.from_dict(result)
            self._detail_meta = detail
            self._detail_loaded = True
            self.detail_title_label.setText(detail.title or meta.title or detail.remote_id)
            pieces = [
                detail.author or "佚名",
                f"来源渠道：{self._channel_display_name(detail.channel_id)}",
            ]
            if detail.category:
                pieces.append(f"分类：{detail.category}")
            if detail.status:
                pieces.append(str(detail.status))
            pieces.append(f"更新时间：{detail.updated_at or '未知'}")
            if detail.total_chapters:
                pieces.append(f"共 {detail.total_chapters} 章")
            if detail.latest_chapter:
                pieces.append(f"最新章节：{detail.latest_chapter}")
            self.detail_meta_label.setText(" · ".join(pieces))
            summary = detail.intro or "（暂无简介）"
            self.detail_summary.setPlainText(summary)
            self._set_status(self.detail_status_label, "详情已更新。")
            self._update_detail_buttons()
            self._load_cover(detail)

        def failed(message: str) -> None:
            self._detail_loaded = False
            self.detail_cover_label.setPixmap(QPixmap())
            self.detail_cover_label.setText("无封面")
            self.detail_summary.setPlainText(f"无法加载详情：{message}")
            self._set_status(self.detail_status_label, f"加载详情失败：{message}", error=True)
            self._update_detail_buttons()

        self._start_task("detail", work, done, failed)

    def _load_cover(self, meta: OnlineBookMeta) -> None:
        manager = getattr(self.plugin, "channel_manager", None)
        if manager is None or not meta.cover_url:
            self.detail_cover_label.setPixmap(QPixmap())
            self.detail_cover_label.setText("无封面")
            return
        self.detail_cover_label.setPixmap(QPixmap())
        self.detail_cover_label.setText("加载封面…")
        ch, rid, cover_url = meta.channel_id, meta.remote_id, meta.cover_url

        def work() -> Any:
            return manager.get_cover(ch, rid, cover_url=cover_url)

        def done(data: Any) -> None:
            if self._closed or self._detail_meta is None or self._detail_meta.id != meta.id:
                return
            pixmap = QPixmap()
            if isinstance(data, (bytes, bytearray)) and data and pixmap.loadFromData(bytes(data)):
                self.detail_cover_label.setPixmap(
                    pixmap.scaled(QSize(96, 128), Qt.KeepAspectRatio, Qt.SmoothTransformation)
                )
                self.detail_cover_label.setText("")
            else:
                self.detail_cover_label.setPixmap(QPixmap())
                self.detail_cover_label.setText("无封面")

        def failed(_message: str) -> None:
            if self._detail_meta is not None and self._detail_meta.id == meta.id:
                self.detail_cover_label.setPixmap(QPixmap())
                self.detail_cover_label.setText("封面加载失败")

        self._start_task("cover", work, done, failed)

    def _in_shelf(self, book_id: str) -> bool:
        store = getattr(self.plugin, "shelf_store", None)
        if store is None:
            return False
        try:
            return bool(store.is_in_shelf(book_id))
        except Exception:  # noqa: BLE001
            return False

    def _saved_progress(self, book_id: str) -> Any:
        store = getattr(self.plugin, "shelf_store", None)
        if store is None:
            return None
        try:
            return store.get_progress(book_id)
        except Exception:  # noqa: BLE001
            return None

    def _update_detail_buttons(self) -> None:
        if not hasattr(self, "detail_read_btn"):
            return
        meta = self._detail_meta
        loaded = bool(meta is not None and self._detail_loaded and not self._opening)
        in_shelf = bool(meta is not None and self._in_shelf(meta.id))
        self.detail_shelf_btn.setText("移出书架" if in_shelf else "加入书架")
        self.detail_shelf_btn.setEnabled(bool(loaded))
        self.detail_read_btn.setEnabled(loaded)
        if meta is not None and loaded:
            progress = self._saved_progress(meta.id)
            chapter = int(_rec_get(progress, "chapter", 0) or 0) if progress is not None else 0
            offset = int(_rec_get(progress, "offset", 0) or 0) if progress is not None else 0
            has_progress = bool(chapter > 0 or offset > 0 or _rec_get(progress, "updated_at", 0) not in (None, "", 0))
            self.detail_read_btn.setToolTip("从上次阅读位置继续。" if has_progress else "从第一章开始阅读。")
        else:
            self.detail_read_btn.setToolTip("")
        self.detail_read_btn.setText("立即阅读")
        self.detail_toc_btn.setEnabled(loaded)
        self.detail_refresh_btn.setEnabled(bool(meta is not None and not self._opening))

    def _on_detail_add_shelf(self) -> None:
        meta = self._detail_meta
        if meta is None or not self._detail_loaded:
            return
        title = meta.title or meta.remote_id
        if self._in_shelf(meta.id):
            try:
                ok = bool(self.plugin.remove_from_shelf(meta.id))
            except Exception as exc:  # noqa: BLE001
                self._set_status(self.detail_status_label, f"移出书架失败：{exc}", error=True)
                return
            self._refresh_shelf()
            self._refresh_history()
            self._update_detail_buttons()
            self._update_history_buttons()
            if ok:
                self._set_status(self.detail_status_label, f"已移出书架：《{title}》")
            else:
                self._set_status(self.detail_status_label, "移出书架失败，请稍后重试。", error=True)
            return
        try:
            ok = bool(self.plugin.add_to_shelf(meta))
        except Exception as exc:  # noqa: BLE001
            self._set_status(self.detail_status_label, f"加入书架失败：{exc}", error=True)
            return
        if ok:
            self._set_status(self.detail_status_label, f"已加入书架：《{title}》")
            self._refresh_shelf()
            self._refresh_history()
            self._update_detail_buttons()
            self._update_history_buttons()
        else:
            self._set_status(self.detail_status_label, "加入书架失败，请稍后重试。", error=True)

    def _on_detail_read(self) -> None:
        meta = self._detail_meta
        if meta is None or not self._detail_loaded or self._opening:
            return
        self._request_open(meta, source="detail", restore_progress=True)

    def _on_detail_refresh(self) -> None:
        meta = self._detail_meta
        if meta is None or self._opening:
            return
        self._request_detail(meta, announce=True)

    def _on_detail_toc_requested(self) -> None:
        meta = self._detail_meta
        if meta is None or not self._detail_loaded or self._opening:
            return
        plugin = self.plugin
        self.detail_toc_btn.setEnabled(False)
        self._set_status(self.detail_status_label, "正在加载目录…")

        def work() -> Any:
            return plugin.fetch_chapters(meta.channel_id, meta.remote_id, use_cache=False)

        def done(result: Any) -> None:
            chapters = list(result or [])
            self._detail_chapters = chapters
            self._detail_toc_meta_id = meta.id
            self.detail_toc_list.clear()
            for position, chapter in enumerate(chapters):
                title = str(_rec_get(chapter, "title", "") or _rec_get(chapter, "chapter_id", ""))
                item = QListWidgetItem(f"{position + 1}. {title}")
                self.detail_toc_list.addItem(item)
            visible = bool(chapters)
            self.detail_toc_title.setVisible(True)
            self.detail_toc_list.setVisible(True)
            self.detail_toc_btn.setEnabled(True)
            if visible:
                self._set_status(self.detail_status_label, f"目录已加载，共 {len(chapters)} 章，点击章节即可阅读。")
            else:
                self._set_status(self.detail_status_label, "该书籍暂无可用目录。", error=True)

        def failed(message: str) -> None:
            self._detail_chapters = []
            self._detail_toc_meta_id = ""
            self.detail_toc_list.clear()
            self.detail_toc_btn.setEnabled(True)
            self._set_status(self.detail_status_label, f"加载目录失败：{message}", error=True)

        self._start_task("toc", work, done, failed)

    def _on_toc_item_activated(self, item: QListWidgetItem) -> None:
        if self._closed or self._opening:
            return
        meta = self._detail_meta
        row = self.detail_toc_list.row(item)
        if meta is None or self._detail_toc_meta_id != meta.id or not (0 <= row < len(self._detail_chapters)):
            return
        chapter = self._detail_chapters[row]
        index = int(_rec_get(chapter, "index", row) or 0)
        # Clicking a concrete chapter must beat old saved progress.
        self._request_open(meta, source="detail", chapter_index=index, offset=0, restore_progress=False)

    # =============================================================== open
    def _request_open(
        self,
        meta: OnlineBookMeta,
        *,
        source: str,
        chapter_index: int | None = None,
        offset: int = 0,
        restore_progress: bool = True,
    ) -> None:
        if self._closed or self._opening:
            return
        plugin = self.plugin
        self._opening = True
        self._update_detail_buttons()
        self._update_shelf_buttons()
        self._update_history_buttons()
        self._update_explore_buttons()
        status_label = (
            self.detail_status_label if source == "detail"
            else self.shelf_status_label if source == "shelf"
            else self.explore_status_label if source == "explore"
            else self.history_status_label
        )
        self._set_status(status_label, f"正在打开《{meta.title or meta.remote_id}》…")

        def work() -> Any:
            prepare = getattr(plugin, "prepare_online_book", None)
            if callable(prepare):
                return prepare(
                    meta,
                    chapter_index=chapter_index,
                    offset=offset,
                    restore_progress=restore_progress,
                )
            return plugin.open_online_book(meta, chapter_index=chapter_index, offset=offset)

        def done(result: Any) -> None:
            self._opening = False
            if self._closed:
                return
            deliver = getattr(plugin, "deliver_online_book", None)
            try:
                if callable(deliver):
                    deliver(result)
            except Exception as exc:  # noqa: BLE001
                self._set_status(status_label, f"打开书籍失败：{exc}", error=True)
                self._update_detail_buttons()
                self._update_shelf_buttons()
                self._update_history_buttons()
                self._update_explore_buttons()
                return
            # The book is now handed to the host reader; release the floating
            # online window so it never covers the page being read.
            self._update_detail_buttons()
            self._update_shelf_buttons()
            self._update_history_buttons()
            self._update_explore_buttons()
            self.close()

        def failed(message: str) -> None:
            self._opening = False
            self._set_status(status_label, f"打开书籍失败：{message}", error=True)
            self._update_detail_buttons()
            self._update_shelf_buttons()
            self._update_history_buttons()
            self._update_explore_buttons()

        self._start_task("open", work, done, failed)

    # =============================================================== shelf
    def _host_window(self) -> Any:
        parent = self.parent()
        if parent is not None and (
            hasattr(parent, "library") or callable(getattr(parent, "load_path", None))
        ):
            return parent
        return None

    def _host_library(self) -> Any:
        host = self._host_window()
        return getattr(host, "library", None) if host is not None else None

    def _local_shelf_records(self) -> list[dict]:
        library = self._host_library()
        books = getattr(library, "books", None) if library is not None else None
        if not isinstance(books, list):
            return []
        return [b for b in books if isinstance(b, dict) and b.get("path")]

    def _format_local_shelf_row(self, record: Mapping[str, Any]) -> str:
        path = str(record.get("path") or "")
        title = str(record.get("title") or os.path.basename(path) or "未命名书籍")
        pieces = [f"[本地] {title}"]
        ext = os.path.splitext(path)[1].lstrip(".").upper()
        if ext:
            pieces.append(ext)
        book_key = str(record.get("id") or "")
        host = self._host_window()
        progress_store = getattr(host, "progress", None) if host is not None else None
        total_chapters = int(record.get("chapters", 0) or 0)
        prog = None
        if progress_store is not None and book_key:
            try:
                prog = progress_store.get(book_key)
            except Exception:  # noqa: BLE001
                prog = None
        if prog is not None and int(getattr(prog, "chapter", 0) or 0) >= 0 and (
            getattr(prog, "chapter", 0) or getattr(prog, "offset", 0)
        ):
            ch_idx = int(getattr(prog, "chapter", 0) or 0) + 1
            if total_chapters > 0:
                pieces.append(f"读到第 {ch_idx}/{total_chapters} 章")
            else:
                pieces.append(f"读到第 {ch_idx} 章")
        elif total_chapters > 0:
            pieces.append(f"共 {total_chapters} 章")
        if path and not os.path.exists(path):
            pieces.append("文件已移动或缺失")
        return " · ".join(pieces)

    def _refresh_shelf(self) -> None:
        store = getattr(self.plugin, "shelf_store", None)
        online_entries: list[Any] = []
        error = ""
        if store is not None:
            try:
                online_entries = list(store.list_shelf_entries() or [])
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
        local_records = self._local_shelf_records()
        filter_mode = "all"
        if hasattr(self, "shelf_filter_combo"):
            filter_mode = str(self.shelf_filter_combo.currentData() or "all")

        combined: list[dict[str, Any]] = []
        if filter_mode in ("all", "online"):
            for entry in online_entries:
                combined.append({"kind": "online", "entry": entry})
        if filter_mode in ("all", "local"):
            for record in local_records:
                combined.append({"kind": "local", "record": record})

        self._shelf_entries = combined
        self._filling_shelf = True
        self.shelf_list.blockSignals(True)
        self.shelf_list.clear()
        for row_data in combined:
            if row_data["kind"] == "local":
                self.shelf_list.addItem(
                    QListWidgetItem(self._format_local_shelf_row(row_data["record"]))
                )
                continue
            entry = row_data["entry"]
            meta = OnlineBookMeta.from_dict(_rec_get(entry, "book", entry))
            author = meta.author or "佚名"
            pieces = [meta.title or meta.remote_id, author, self._channel_display_name(meta.channel_id)]
            progress = self._saved_progress(meta.id)
            if progress is not None:
                chapter = int(_rec_get(progress, "chapter", 0) or 0)
                pieces.append(f"读到第 {chapter + 1} 章")
                stamp = _format_timestamp(_rec_get(progress, "updated_at", None))
                if stamp:
                    pieces.append(f"最近阅读：{stamp}")
            else:
                stamp = _format_timestamp(_rec_get(entry, "added_at", None))
                if stamp:
                    pieces.append(f"收藏于：{stamp}")
            self.shelf_list.addItem(QListWidgetItem(" · ".join(pieces)))
        self.shelf_list.blockSignals(False)
        self._filling_shelf = False

        online_count = len(online_entries)
        local_count = len(local_records)
        if local_count == 0 and filter_mode == "all":
            self.shelf_summary_label.setText(
                f"收藏的书籍保存在插件独立数据目录（共 {online_count} 本），不写入本地书库。"
            )
        else:
            self.shelf_summary_label.setText(
                f"共 {len(combined)} 本（在线 {online_count} 本 · 本地 {local_count} 本）"
                "· 在线收藏与本地书库独立存储。"
            )
        if combined:
            self.shelf_list.setCurrentRow(0)
        if error:
            self._set_status(self.shelf_status_label, f"读取书架失败：{error}", error=True)
        self._update_shelf_buttons()

    def _update_shelf_buttons(self) -> None:
        if not hasattr(self, "shelf_continue_btn"):
            return
        row = self.shelf_list.currentRow()
        valid = bool(0 <= row < len(self._shelf_entries)) and not self._opening
        self.shelf_continue_btn.setEnabled(valid)
        self.shelf_remove_btn.setEnabled(valid)
        if hasattr(self, "shelf_import_local_btn"):
            host = self._host_window()
            self.shelf_import_local_btn.setEnabled(
                callable(getattr(host, "load_path", None)) and not self._opening
            )

    def add_local_book(self, path: str) -> bool:
        """Open a local book via the host window so it is recorded on the shelf."""
        host = self._host_window()
        loader = getattr(host, "load_path", None) if host is not None else None
        if not callable(loader):
            self._set_status(self.shelf_status_label, "当前窗口不支持导入本地书籍。", error=True)
            return False
        target = str(path or "").strip()
        if not target or not os.path.exists(target):
            self._set_status(self.shelf_status_label, f"本地文件不存在：{target}", error=True)
            return False
        ok = bool(loader(target))
        self._refresh_shelf()
        if ok:
            self._set_status(
                self.shelf_status_label,
                f"已导入并打开本地书籍：《{os.path.basename(target)}》",
            )
        else:
            self._set_status(
                self.shelf_status_label,
                f"无法打开本地书籍：{os.path.basename(target)}",
                error=True,
            )
        return ok

    def _on_shelf_import_local(self) -> None:
        path, _selected = QFileDialog.getOpenFileName(
            self, "导入本地书籍到书架", os.path.expanduser("~"), dialog_filters()
        )
        if path:
            self.add_local_book(path)

    def _on_shelf_selection_changed(self, _row: int) -> None:
        self._update_shelf_buttons()

    def _on_shelf_double_clicked(self, _item: QListWidgetItem) -> None:
        self._on_shelf_continue()

    def _on_shelf_continue(self) -> None:
        row = self.shelf_list.currentRow()
        if not (0 <= row < len(self._shelf_entries)) or self._opening:
            return
        row_data = self._shelf_entries[row]
        if row_data["kind"] == "local":
            record = row_data["record"]
            path = str(record.get("path") or "")
            title = str(record.get("title") or os.path.basename(path))
            host = self._host_window()
            loader = getattr(host, "load_path", None) if host is not None else None
            if not callable(loader):
                self._set_status(self.shelf_status_label, "当前窗口无法打开本地书籍。", error=True)
                return
            if not path or not os.path.exists(path):
                self._set_status(self.shelf_status_label, f"本地文件不存在或已移动：《{title}》", error=True)
                return
            if loader(path):
                self._refresh_shelf()
                self._set_status(self.shelf_status_label, f"已打开本地书籍：《{title}》")
            else:
                self._set_status(self.shelf_status_label, f"打开本地书籍失败：《{title}》", error=True)
            return
        entry = row_data["entry"]
        meta = OnlineBookMeta.from_dict(_rec_get(entry, "book", entry))
        self._request_open(meta, source="shelf", restore_progress=True)

    def _on_shelf_remove(self) -> None:
        row = self.shelf_list.currentRow()
        if not (0 <= row < len(self._shelf_entries)):
            return
        row_data = self._shelf_entries[row]
        if row_data["kind"] == "local":
            record = row_data["record"]
            book_key = str(record.get("id") or "")
            title = str(record.get("title") or os.path.basename(str(record.get("path") or "")))
            library = self._host_library()
            remover = getattr(library, "remove", None) if library is not None else None
            if not callable(remover):
                self._set_status(self.shelf_status_label, "当前书库不支持移出本地书籍。", error=True)
                return
            ok = bool(remover(book_key))
            saver = getattr(library, "save", None)
            if ok and callable(saver):
                saver()
            self._refresh_shelf()
            if ok:
                self._set_status(self.shelf_status_label, f"已从书架移出本地书籍：《{title}》（不会删除硬盘文件）")
            else:
                self._set_status(self.shelf_status_label, f"移出书架失败：《{title}》可能已不在书库中。", error=True)
            return
        entry = row_data["entry"]
        meta = OnlineBookMeta.from_dict(_rec_get(entry, "book", entry))
        title = meta.title or meta.remote_id
        try:
            ok = bool(self.plugin.remove_from_shelf(meta.id))
        except Exception as exc:  # noqa: BLE001
            self._set_status(self.shelf_status_label, f"移出书架失败：{exc}", error=True)
            return
        self._refresh_shelf()
        self._refresh_history()
        self._update_history_buttons()
        self._update_detail_buttons()
        if ok:
            self._set_status(self.shelf_status_label, f"已移出书架：《{title}》")
        else:
            self._set_status(self.shelf_status_label, f"移出书架失败：《{title}》可能已不在书架中。", error=True)

    # ============================================================= history
    def _history_dict(self, entry: Any) -> dict:
        data = _record_dict(entry)
        if "book" in data and isinstance(data["book"], (Mapping, OnlineBookMeta)):
            book = _record_dict(data["book"])
            merged = dict(book)
            for key in ("chapter", "offset", "read_at"):
                if key in data:
                    merged[key] = data[key]
            if "id" not in merged or not merged.get("id"):
                merged["id"] = getattr(data["book"], "id", "")
            return merged
        return data

    def _history_meta(self, entry: Any) -> OnlineBookMeta:
        return OnlineBookMeta.from_dict(self._history_dict(entry))

    def _refresh_history(self) -> None:
        store = getattr(self.plugin, "shelf_store", None)
        entries: list[Any] = []
        error = ""
        if store is not None:
            try:
                entries = list(store.list_history_entries() or [])
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
        self._history_entries = entries
        self._filling_history = True
        self.history_list.blockSignals(True)
        self.history_list.clear()
        for entry in entries:
            data = self._history_dict(entry)
            title = str(data.get("title") or data.get("remote_id") or "未命名书籍")
            author = str(data.get("author") or "佚名")
            channel = self._channel_display_name(str(data.get("channel_id") or ""))
            chapter = int(data.get("chapter", 0) or 0) + 1
            pieces = [title, author, channel, f"第 {chapter} 章"]
            stamp = _format_timestamp(data.get("read_at"))
            if stamp:
                pieces.append(f"阅读于：{stamp}")
            self.history_list.addItem(QListWidgetItem(" · ".join(pieces)))
        self.history_list.blockSignals(False)
        self._filling_history = False
        self.history_summary_label.setText(f"阅读历史仅记录在插件独立数据目录中（共 {len(entries)} 条）。")
        if entries:
            self.history_list.setCurrentRow(0)
        if error:
            self._set_status(self.history_status_label, f"读取历史失败：{error}", error=True)
        self._update_history_buttons()

    def _update_history_buttons(self) -> None:
        if not hasattr(self, "history_continue_btn"):
            return
        row = self.history_list.currentRow()
        valid = bool(0 <= row < len(self._history_entries)) and not self._opening
        self.history_continue_btn.setEnabled(valid)
        self.history_remove_btn.setEnabled(valid)
        in_shelf = bool(valid and self._in_shelf(self._history_meta(self._history_entries[row]).id))
        self.history_add_shelf_btn.setText("已在书架" if in_shelf else "加入书架")
        self.history_add_shelf_btn.setEnabled(bool(valid and not in_shelf))

    def _on_history_selection_changed(self, _row: int) -> None:
        self._update_history_buttons()

    def _on_history_double_clicked(self, _item: QListWidgetItem) -> None:
        self._on_history_continue()

    def _on_history_continue(self) -> None:
        row = self.history_list.currentRow()
        if not (0 <= row < len(self._history_entries)) or self._opening:
            return
        data = self._history_dict(self._history_entries[row])
        meta = OnlineBookMeta.from_dict(data)
        chapter = int(data.get("chapter", 0) or 0)
        offset = int(data.get("offset", 0) or 0)
        self._request_open(
            meta,
            source="history",
            chapter_index=chapter,
            offset=offset,
            restore_progress=True,
        )

    def _on_history_add_shelf(self) -> None:
        row = self.history_list.currentRow()
        if not (0 <= row < len(self._history_entries)):
            return
        meta = self._history_meta(self._history_entries[row])
        try:
            ok = bool(self.plugin.add_to_shelf(meta))
        except Exception as exc:  # noqa: BLE001
            self._set_status(self.history_status_label, f"加入书架失败：{exc}", error=True)
            return
        self._refresh_shelf()
        self._update_detail_buttons()
        self._update_history_buttons()
        if ok:
            self._set_status(self.history_status_label, f"已加入书架：《{meta.title or meta.remote_id}》")
        else:
            self._set_status(self.history_status_label, "加入书架失败，请稍后重试。", error=True)

    def _on_history_remove(self) -> None:
        row = self.history_list.currentRow()
        if not (0 <= row < len(self._history_entries)):
            return
        meta = self._history_meta(self._history_entries[row])
        store = getattr(self.plugin, "shelf_store", None)
        try:
            ok = bool(store.remove_history(meta.id)) if store is not None else False
        except Exception as exc:  # noqa: BLE001
            self._set_status(self.history_status_label, f"删除记录失败：{exc}", error=True)
            return
        self._refresh_history()
        if ok:
            self._set_status(self.history_status_label, f"已删除阅读记录：《{meta.title or meta.remote_id}》")
        else:
            self._set_status(self.history_status_label, "删除记录失败，该记录可能已不存在。", error=True)

    # ============================================================= channels
    def _refresh_channels(self, select_id: str | None = None) -> None:
        if self._closed:
            return
        target = select_id if select_id is not None else self._selected_channel_id
        infos = list(self._channel_info_map().values())
        self._channel_infos = infos
        self._channel_populating = True
        self.channel_list.blockSignals(True)
        self.channel_list.clear()
        target_row = 0 if infos else -1
        for row, info in enumerate(infos):
            cid = str(info.get("id") or "")
            name = str(info.get("name") or cid)
            suffix = f" · {self._channel_status_text(info)}"
            self.channel_list.addItem(QListWidgetItem(f"{name}{suffix}"))
            if target and cid == target:
                target_row = row
        self.channel_list.setCurrentRow(target_row)
        self.channel_list.blockSignals(False)
        self._channel_populating = False
        self._on_channel_selected(target_row)
        self._refresh_search_channels()

    def _on_channel_row_changed(self, row: int) -> None:
        if self._channel_populating or self._closed:
            return
        self._on_channel_selected(row)

    def _on_channel_selected(self, row: int) -> None:
        if not (0 <= row < len(self._channel_infos)):
            self._selected_channel_id = ""
            self.channel_name_label.setText("请选择一个渠道")
            self.channel_meta_label.setText("")
            self.channel_description_label.setText("")
            self.channel_caps_label.setText("")
            self.channel_compliance_label.setText("")
            self.channel_compliance_label.setVisible(False)
            self.channel_error_label.setText("")
            self.channel_error_label.setVisible(False)
            self.channel_health_label.setText("最近自检：尚未检测")
            self._clear_channel_form()
            self._update_channel_buttons(info=None)
            return
        info = self._channel_infos[row]
        cid = str(info.get("id") or "")
        self._selected_channel_id = cid
        available = bool(info.get("available", True))
        enabled = bool(info.get("enabled"))
        self.channel_name_label.setText(str(info.get("name") or cid))
        version = str(info.get("version") or "—")
        provider = str(info.get("provider") or "—")
        self.channel_meta_label.setText(
            f"ID：{cid} · 版本：{version} · 来源：{provider} · 状态：{self._channel_status_text(info)}"
        )
        self.channel_description_label.setText(str(info.get("description") or "（该渠道暂无说明）"))
        caps = info.get("capabilities") or {}
        if not isinstance(caps, Mapping):
            caps = _record_dict(caps)
        labels = (
            ("search", "搜索"),
            ("search_by_author", "按作者搜索"),
            ("book_detail", "书籍详情"),
            ("toc", "目录"),
            ("chapter_content", "章节正文"),
            ("latest_chapter", "最新章节"),
            ("cover", "封面"),
        )
        yes = [label for key, label in labels if bool(caps.get(key))]
        no = [label for key, label in labels if not bool(caps.get(key))]
        cap_lines = [
            f"支持：{'、'.join(yes) if yes else '无'}",
            f"不支持：{'、'.join(no) if no else '无'}",
        ]
        if bool(caps.get("requires_auth")):
            cap_lines.append("需要登录：是")
        self.channel_caps_label.setText("\n".join(cap_lines))
        compliance = str(info.get("compliance_note") or "").strip()
        self.channel_compliance_label.setText(compliance)
        self.channel_compliance_label.setVisible(bool(compliance))
        error_parts: list[str] = []
        init_error = str(info.get("init_error") or "").strip()
        last_error = str(info.get("last_error") or "").strip()
        if init_error:
            error_parts.append(f"初始化错误：{init_error}")
        if last_error and last_error != init_error:
            error_parts.append(f"最近错误：{last_error}")
        if info.get("synthetic"):
            error_parts.append("该条目是加载用户渠道失败后留下的错误占位，不参与搜索。")
        self.channel_error_label.setText("\n".join(error_parts))
        self.channel_error_label.setVisible(bool(error_parts))
        self._show_channel_health(info.get("health"))
        self._rebuild_channel_form(info)
        self._update_channel_buttons(info=info)

    def _show_channel_health(self, health: Any) -> None:
        data = _record_dict(health) if health is not None else {}
        if not data:
            self.channel_health_label.setText("最近自检：尚未检测")
            return
        ok = bool(data.get("ok", True))
        status = str(data.get("status") or ("ok" if ok else "error"))
        text = "正常" if ok else "异常"
        parts = [f"最近自检：{text}（{status}）"]
        message = str(data.get("message") or "").strip()
        if message:
            parts.append(message)
        latency = data.get("latency_ms")
        if latency not in (None, "", 0):
            parts.append(f"耗时 {latency} ms")
        self.channel_health_label.setText(" · ".join(parts))

    def _update_channel_buttons(self, info: Any) -> None:
        if not hasattr(self, "channel_enable_btn"):
            return
        if info is None:
            for button in (
                self.channel_enable_btn, self.channel_disable_btn, self.channel_check_btn,
                self.channel_save_btn,
            ):
                button.setEnabled(False)
            return
        manager = getattr(self.plugin, "channel_manager", None)
        synthetic = bool(info.get("synthetic"))
        available = bool(info.get("available", True))
        enabled = bool(info.get("enabled"))
        schema = info.get("config_schema") or {}
        self.channel_enable_btn.setEnabled(bool(manager is not None and not synthetic and available and not enabled and not self._channel_busy))
        self.channel_disable_btn.setEnabled(bool(manager is not None and not synthetic and enabled and not self._channel_busy))
        self.channel_check_btn.setEnabled(bool(manager is not None and not synthetic and not self._channel_busy))
        self.channel_save_btn.setEnabled(bool(manager is not None and not synthetic and isinstance(schema, Mapping) and bool(schema) and not self._channel_busy))

    def _clear_channel_form(self) -> None:
        self._channel_fields = {}
        while self.channel_form.rowCount():
            self.channel_form.removeRow(0)

    def _rebuild_channel_form(self, info: Any) -> None:
        self._clear_channel_form()
        schema = info.get("config_schema") or {}
        if not isinstance(schema, Mapping):
            schema = {}
        raw_config = info.get("config") or {}
        if not isinstance(raw_config, Mapping):
            raw_config = _record_dict(raw_config)
        if not schema:
            hint = QLabel("该渠道没有可配置项。")
            hint.setObjectName("MutedText")
            hint.setWordWrap(True)
            self.channel_form.addRow(hint)
            return
        for key, desc in schema.items():
            desc = desc if isinstance(desc, Mapping) else {}
            label_text = str(desc.get("label") or key)
            if bool(desc.get("required")):
                label_text += " *"
            label_widget = QLabel(label_text)
            help_text = str(desc.get("help") or "").strip()
            default = desc.get("default", "")
            value = raw_config.get(key, default)
            kind_raw = str(desc.get("type") or "").strip().lower()
            if kind_raw == "bool" or (not kind_raw and isinstance(default, bool)):
                widget: QWidget = QCheckBox()
                if isinstance(value, bool):
                    checked = value
                elif isinstance(value, (int, float)):
                    checked = bool(value)
                else:
                    checked = str(value).strip().lower() in ("1", "true", "yes", "on")
                widget.setChecked(checked)
                kind = "bool"
            else:
                edit = QLineEdit()
                edit.setText("" if value is None else str(value))
                if kind_raw == "int":
                    edit.setPlaceholderText("整数")
                elif kind_raw == "float":
                    edit.setPlaceholderText("数字")
                if _is_secret_schema_field(str(key), desc):
                    edit.setEchoMode(QLineEdit.Password)
                    if value not in (None, ""):
                        edit.setPlaceholderText("已保存，留空或保持掩码即不修改")
                widget = edit
                kind = "text"
            if help_text:
                label_widget.setToolTip(help_text)
                widget.setToolTip(help_text)
            self.channel_form.addRow(label_widget, widget)
            self._channel_fields[str(key)] = (kind, widget)

    def _collect_channel_config(self) -> dict:
        values: dict[str, Any] = {}
        for key, (kind, widget) in self._channel_fields.items():
            if kind == "bool" and isinstance(widget, QCheckBox):
                values[key] = widget.isChecked()
            elif isinstance(widget, QLineEdit):
                values[key] = widget.text()
        return values

    def _channel_action_error(self, channel_id: str, fallback: str) -> str:
        record = None
        manager = getattr(self.plugin, "channel_manager", None)
        if manager is not None:
            try:
                record = manager.get_channel(channel_id)
            except Exception:  # noqa: BLE001
                record = None
        detail = str(_rec_get(record, "last_error", "") or "").strip()
        return detail or fallback

    def _channel_action_done(self, channel_id: str, message: str, *, error: bool = False,
                             health: Any = None) -> None:
        if self._closed:
            return
        self._refresh_channels(select_id=channel_id)
        info = next((i for i in self._channel_infos if str(i.get("id") or "") == channel_id), None)
        if health is not None:
            self._show_channel_health(health)
        if info is not None:
            self._update_channel_buttons(info=info)
        self._set_status(self.channel_status_label, message, error=error)

    def _on_channel_enable(self) -> None:
        cid = self._selected_channel_id
        manager = getattr(self.plugin, "channel_manager", None)
        if not cid or manager is None or self._channel_busy:
            return
        self._channel_busy = True
        self._update_channel_buttons(next((i for i in self._channel_infos if str(i.get("id") or "") == cid), None))
        self._set_status(self.channel_status_label, "正在启用渠道…")

        def work() -> Any:
            return manager.enable_channel(cid)

        def done(ok: Any) -> None:
            self._channel_busy = False
            if bool(ok):
                self._channel_action_done(cid, "渠道已启用。")
            else:
                message = self._channel_action_error(cid, "渠道不可用或初始化失败")
                self._channel_action_done(cid, f"启用渠道失败：{message}", error=True)

        def failed(message: str) -> None:
            self._channel_busy = False
            self._channel_action_done(cid, f"启用渠道失败：{message}", error=True)

        self._start_task("channel_enable", work, done, failed)

    def _on_channel_disable(self) -> None:
        cid = self._selected_channel_id
        manager = getattr(self.plugin, "channel_manager", None)
        if not cid or manager is None or self._channel_busy:
            return
        self._channel_busy = True
        self._update_channel_buttons(next((i for i in self._channel_infos if str(i.get("id") or "") == cid), None))
        self._set_status(self.channel_status_label, "正在禁用渠道…")

        def work() -> Any:
            return manager.disable_channel(cid)

        def done(ok: Any) -> None:
            self._channel_busy = False
            if bool(ok):
                self._channel_action_done(cid, "渠道已禁用。")
            else:
                message = self._channel_action_error(cid, "禁用渠道失败")
                self._channel_action_done(cid, f"禁用渠道失败：{message}", error=True)

        def failed(message: str) -> None:
            self._channel_busy = False
            self._channel_action_done(cid, f"禁用渠道失败：{message}", error=True)

        self._start_task("channel_disable", work, done, failed)

    def _on_channel_save(self) -> None:
        cid = self._selected_channel_id
        manager = getattr(self.plugin, "channel_manager", None)
        if not cid or manager is None or self._channel_busy:
            return
        config = self._collect_channel_config()
        self._channel_busy = True
        self._update_channel_buttons(next((i for i in self._channel_infos if str(i.get("id") or "") == cid), None))
        self._set_status(self.channel_status_label, "正在保存渠道配置…")

        def work() -> Any:
            return manager.configure_channel(cid, config)

        def done(ok: Any) -> None:
            self._channel_busy = False
            if bool(ok):
                self._channel_action_done(cid, "渠道配置已保存。")
            else:
                message = self._channel_action_error(cid, "配置不合法")
                self._channel_action_done(cid, f"保存配置失败：{message}", error=True)

        def failed(message: str) -> None:
            self._channel_busy = False
            self._channel_action_done(cid, f"保存配置失败：{message}", error=True)

        self._start_task("channel_save", work, done, failed)

    def _on_channel_check(self) -> None:
        cid = self._selected_channel_id
        manager = getattr(self.plugin, "channel_manager", None)
        if not cid or manager is None or self._channel_busy:
            return
        self._channel_busy = True
        self._update_channel_buttons(next((i for i in self._channel_infos if str(i.get("id") or "") == cid), None))
        self._set_status(self.channel_status_label, "正在检测渠道状态…")

        def work() -> Any:
            return manager.check_channel(cid)

        def done(health: Any) -> None:
            self._channel_busy = False
            data = _record_dict(health)
            ok = bool(data.get("ok", True))
            message = str(data.get("message") or "").strip()
            if ok:
                text = "渠道状态检测正常" + (f"：{message}" if message else "。")
            else:
                text = "渠道状态检测异常" + (f"：{message or '未知错误'}" if message else "：未知错误")
            self._channel_action_done(cid, text, error=not ok, health=health)

        def failed(message: str) -> None:
            self._channel_busy = False
            self._channel_action_done(cid, f"渠道状态检测失败：{message}", error=True)

        self._start_task("channel_check", work, done, failed)

    def _on_channel_open_folder(self) -> None:
        manager = getattr(self.plugin, "channel_manager", None)
        if manager is None:
            self._set_status(self.channel_status_label, "在线渠道管理器不可用。", error=True)
            return
        folder = getattr(manager, "user_channels_dir", None) or getattr(manager, "user_dir", None)
        if folder is None:
            self._set_status(self.channel_status_label, "未配置用户渠道目录。", error=True)
            return
        try:
            path = str(folder)
            import os

            os.makedirs(path, exist_ok=True)
            opened = bool(QDesktopServices.openUrl(QUrl.fromLocalFile(path)))
        except Exception as exc:  # noqa: BLE001
            self._set_status(self.channel_status_label, f"打开用户渠道目录失败：{exc}", error=True)
            return
        if opened:
            self._set_status(self.channel_status_label, f"已打开用户渠道目录：{path}")
        else:
            self._set_status(self.channel_status_label, f"无法打开用户渠道目录：{path}", error=True)

    def _on_channel_refresh(self) -> None:
        manager = getattr(self.plugin, "channel_manager", None)
        if manager is None or self._channel_busy:
            self._refresh_channels()
            return
        cid = self._selected_channel_id
        self._channel_busy = True
        self._set_status(self.channel_status_label, "正在刷新渠道列表…")

        def work() -> Any:
            loader = getattr(manager, "load_user_channels", None)
            if callable(loader):
                loader(reload=True)
            return manager.list_channels(include_disabled=True)

        def done(_result: Any) -> None:
            self._channel_busy = False
            self._refresh_channels(select_id=cid)
            self._set_status(self.channel_status_label, f"已刷新渠道列表，共 {len(self._channel_infos)} 个渠道。")

        def failed(message: str) -> None:
            self._channel_busy = False
            self._refresh_channels(select_id=cid)
            self._set_status(self.channel_status_label, f"刷新渠道列表失败：{message}", error=True)

        self._start_task("channel_refresh", work, done, failed)

    # ============================================================== explore
    def _explore_api(self, name: str) -> Callable[..., Any]:
        fn = getattr(self.plugin, name, None)
        if not callable(fn):
            raise RuntimeError("当前阅读插件不支持 Legado 书源发现。")
        return fn

    def _set_explore_message(self, text: str, *, error: bool = False) -> None:
        self._set_status(self.explore_status_label, text, error=error)

    def _selected_explore_meta(self) -> OnlineBookMeta | None:
        row = self.explore_results_list.currentRow()
        if row < 0 or row >= len(self._explore_results):
            return None
        return self._explore_results[row]

    def _update_explore_buttons(self) -> None:
        if not hasattr(self, "explore_detail_btn"):
            return
        selected = self._selected_explore_meta() is not None
        busy = bool(self._explore_busy or getattr(self, "_opening", False))
        self.explore_detail_btn.setEnabled(selected and not busy)
        self.explore_shelf_btn.setEnabled(selected and not busy)
        self.explore_read_btn.setEnabled(selected and not busy)
        self.explore_prev_btn.setEnabled(
            not busy and self._explore_page > 1
        )
        self.explore_next_btn.setEnabled(not busy and bool(self._explore_results))

    def _clear_explore_results(self) -> None:
        self._explore_results = []
        self.explore_results_list.clear()
        self._update_explore_buttons()

    def _refresh_explore_sources(self) -> None:
        if self._closed:
            return
        previous = self._explore_source_id
        self._explore_sources_seq += 1
        seq = self._explore_sources_seq
        self._set_explore_message("正在加载可用的发现书源…")

        def work() -> Any:
            return self._explore_api("list_legado_explore_sources")() or []

        def done(result: Any) -> None:
            if self._closed or seq != self._explore_sources_seq:
                return
            rows: list[dict[str, str]] = []
            try:
                for raw in list(result or []):
                    sid = str(_rec_get(raw, "source_id", "") or _rec_get(raw, "id", "") or "")
                    name = str(_rec_get(raw, "name", "") or sid)
                    if sid:
                        rows.append({"source_id": sid, "name": name})
            except Exception as exc:  # noqa: BLE001
                self._set_explore_message(f"解析发现书源失败：{exc}", error=True)
                return
            self._explore_sources = rows
            self.explore_source_combo.blockSignals(True)
            try:
                self.explore_source_combo.clear()
                for row in rows:
                    self.explore_source_combo.addItem(row["name"], row["source_id"])
                ids = [row["source_id"] for row in rows]
                preferred = self._explore_source_id or previous
                target = preferred if preferred in ids else (ids[0] if ids else "")
                if target:
                    index = self.explore_source_combo.findData(target)
                    if index >= 0:
                        self.explore_source_combo.setCurrentIndex(index)
            finally:
                self.explore_source_combo.blockSignals(False)
            if target:
                self._explore_source_id = target
                self._load_explore_categories(target)
            else:
                self._explore_categories_seq += 1
                self._explore_results_seq += 1
                self._explore_source_id = ""
                self._explore_active_category = None
                self._explore_page = 1
                self._explore_busy = False
                self._explore_categories = []
                self.explore_category_list.clear()
                self._clear_explore_results()
                self.explore_page_label.setText("第 1 页")
                self._set_explore_message("没有可用的发现书源；请先在 Legado 书源中启用带 exploreUrl 的规则。")

        def failed(message: str) -> None:
            if self._closed or seq != self._explore_sources_seq:
                return
            self._set_explore_message(f"加载发现书源失败：{message}", error=True)

        self._start_task("explore_sources", work, done, failed)

    def _on_explore_refresh_sources(self) -> None:
        self._refresh_explore_sources()

    def _on_explore_source_changed(self, index: int) -> None:
        if self._closed:
            return
        sid = str(self.explore_source_combo.itemData(index) or "") if index >= 0 else ""
        self._explore_categories_seq += 1
        self._explore_results_seq += 1
        self._explore_source_id = sid
        self._explore_active_category = None
        self._explore_page = 1
        self._explore_busy = False
        self._explore_categories = []
        self.explore_category_list.clear()
        self._clear_explore_results()
        self.explore_page_label.setText("第 1 页")
        if sid:
            self._load_explore_categories(sid)

    def _load_explore_categories(self, source_id: str) -> None:
        if self._closed or not source_id:
            return
        self._explore_categories_seq += 1
        seq = self._explore_categories_seq
        self._explore_active_category = None
        self._explore_page = 1
        self._explore_categories = []
        self.explore_category_list.clear()
        self.explore_page_label.setText("第 1 页")
        self._explore_busy = False
        self._clear_explore_results()
        self._set_explore_message("正在加载发现分类…")

        def work() -> Any:
            return self._explore_api("get_legado_explore_categories")(source_id) or []

        def done(result: Any) -> None:
            if (
                self._closed
                or seq != self._explore_categories_seq
                or source_id != self._explore_source_id
            ):
                return
            rows: list[dict[str, Any]] = []
            try:
                for raw in list(result or []):
                    title = str(_rec_get(raw, "title", "") or _rec_get(raw, "name", "") or "")
                    url = str(_rec_get(raw, "url", "") or "")
                    if not title and not url:
                        continue
                    rows.append(
                        {
                            "title": title,
                            "url": url,
                            "is_header": bool(_rec_get(raw, "is_header", False)) or not url,
                            "style": dict(_rec_get(raw, "style", {}) or {}),
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                self._set_explore_message(f"解析发现分类失败：{exc}", error=True)
                return
            self._explore_categories = rows
            self.explore_category_list.clear()
            for row in rows:
                item = QListWidgetItem(row["title"] or "分组")
                if row["is_header"] or not row["url"]:
                    # Group headings stay visible as separators but cannot be explored.
                    item.setFlags(Qt.NoItemFlags)
                self.explore_category_list.addItem(item)
            if rows:
                self._set_explore_message(f"已加载 {len(rows)} 个分类，选择非标题项开始发现。")
            else:
                self._set_explore_message("当前书源没有可用的发现分类。")

        def failed(message: str) -> None:
            if (
                self._closed
                or seq != self._explore_categories_seq
                or source_id != self._explore_source_id
            ):
                return
            self._explore_categories = []
            self.explore_category_list.clear()
            self._set_explore_message(f"加载发现分类失败：{message}", error=True)

        self._start_task("explore_categories", work, done, failed)

    def _on_explore_category_clicked(self, item: QListWidgetItem) -> None:
        if self._closed:
            return
        row = self.explore_category_list.row(item)
        if row < 0 or row >= len(self._explore_categories):
            return
        category = self._explore_categories[row]
        if category.get("is_header") or not str(category.get("url") or "").strip():
            return
        self._explore_active_category = category
        self._explore_page = 1
        self._load_explore_results()

    def _load_explore_results(self) -> None:
        if self._closed or self._explore_active_category is None:
            return
        self._explore_results_seq += 1
        seq = self._explore_results_seq
        sid = self._explore_source_id
        category = self._explore_active_category
        category_url = str(category.get("url") or "")
        title = str(category.get("title") or "分类")
        target_page = max(1, int(self._explore_page))
        self._explore_busy = True
        self._clear_explore_results()
        self._update_explore_buttons()
        self._set_explore_message(f"正在加载「{title}」第 {target_page} 页…")

        def work() -> Any:
            return self._explore_api("explore_legado_source")(
                sid, category_url, page=target_page
            ) or []

        def done(result: Any) -> None:
            if self._closed or seq != self._explore_results_seq:
                return
            if sid != self._explore_source_id or self._explore_active_category is not category:
                return
            self._explore_busy = False
            metas: list[OnlineBookMeta] = []
            try:
                for raw in list(result or []):
                    if isinstance(raw, OnlineBookMeta):
                        metas.append(raw)
                    else:
                        metas.append(OnlineBookMeta.from_dict(dict(raw)))
            except Exception as exc:  # noqa: BLE001
                self._clear_explore_results()
                self._set_explore_message(f"解析发现结果失败：{exc}", error=True)
                return
            self._explore_results = metas
            self._explore_page = target_page
            self.explore_page_label.setText(f"第 {self._explore_page} 页")
            self.explore_results_list.clear()
            for meta in metas:
                label = meta.title or meta.remote_id or "（无标题）"
                author = f" · {meta.author}" if meta.author else ""
                self.explore_results_list.addItem(f"{label}{author}")
            if metas:
                self._set_explore_message(f"第 {target_page} 页找到 {len(metas)} 本图书。")
            else:
                self._set_explore_message("当前分类没有发现结果，可尝试返回上一页或换一个分类。")
            self._update_explore_buttons()

        def failed(message: str) -> None:
            if self._closed or seq != self._explore_results_seq:
                return
            if sid != self._explore_source_id or self._explore_active_category is not category:
                return
            self._explore_busy = False
            self._clear_explore_results()
            self._set_explore_message(f"浏览发现分类失败：{message}", error=True)
            self._update_explore_buttons()

        self._start_task("explore_results", work, done, failed)

    def _on_explore_prev_page(self) -> None:
        if self._closed or self._explore_busy or self._explore_page <= 1:
            return
        self._explore_page -= 1
        self._load_explore_results()

    def _on_explore_next_page(self) -> None:
        if self._closed or self._explore_busy or not self._explore_results:
            return
        self._explore_page += 1
        self._load_explore_results()

    def _on_explore_result_changed(self, _row: int) -> None:
        self._update_explore_buttons()

    def _on_explore_detail(self) -> None:
        meta = self._selected_explore_meta()
        if meta is None or self._explore_busy or getattr(self, "_opening", False):
            return
        index = self.tabs.indexOf(self.search_page)
        if index >= 0:
            self.tabs.setCurrentIndex(index)
        self._request_detail(meta)

    def _on_explore_add_shelf(self) -> None:
        meta = self._selected_explore_meta()
        if meta is None or self._explore_busy:
            return
        try:
            added = bool(self.plugin.add_to_shelf(meta))
        except Exception as exc:  # noqa: BLE001
            self._set_explore_message(f"加入书架失败：{exc}", error=True)
            return
        if added:
            self._set_explore_message(f"已将《{meta.title or meta.remote_id}》加入在线书架。")
            self._refresh_shelf()
        else:
            self._set_explore_message(f"《{meta.title or meta.remote_id}》可能已在书架中。")

    def _on_explore_read(self) -> None:
        meta = self._selected_explore_meta()
        if meta is None or self._explore_busy or getattr(self, "_opening", False):
            return
        self._request_open(meta, source="explore", restore_progress=True)


__all__ = ["OnlineBooksDialog"]
