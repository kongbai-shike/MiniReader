"""Non-modal 摸鱼网页小窗 dialog backed by lazy QtWebEngine.

Compliance boundary
-------------------
This is a plain embedded browser for official websites.  It only permits
http(s) navigation, never injects scripts into pages, never hides or bypasses
paywalls/login/anti-bot restrictions, and never reads credentials or page text
outside QtWebEngine's own rendering.  A dedicated persistent WebEngine profile
isolated in the plugin's data directory keeps cookies/login state separate from
other applications and from MiniReader's own settings.

Qt/WebEngine is optional: importing this module itself never imports
QtWebEngine, and ``load_qtwebengine()`` is called lazily by
``webengine_available()``/``WebReaderDialog``.
"""

from __future__ import annotations

import logging
import tempfile
import time
from pathlib import Path
from typing import Any

from minireader import qt as host_qt
from minireader.qt import (
    QEvent,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QTimer,
    QUrl,
    QVBoxLayout,
    QWidget,
    Qt,
    Signal,
)
from minireader.ui import theme

logger = logging.getLogger(__name__)

WINDOW_TITLE = "摸鱼网页小窗"
WEBENGINE_UNAVAILABLE_MESSAGE = (
    "当前环境未安装 QtWebEngine（可运行 pip install PySide6-WebEngine 启用）。"
)
DEFAULT_DIALOG_SIZE = (860, 640)
COMPACT_DIALOG_SIZE = (152, 44)
MIN_WIDTH = 560
MIN_HEIGHT = 360
OPACITY_MIN_PERCENT = 20
OPACITY_MAX_PERCENT = 100
CLEAR_CONFIRM_SECONDS = 6.0

INITIAL_STATUS = (
    "就绪 · 输入官网地址，或从书签选择官方站点；登录与访问限制由官网控制"
)
COMPLIANCE_HINT = (
    "合规说明：本小窗只是官方网页的嵌入式浏览器壳，不抓取正文、不解析章节、"
    "不注入脚本、不绕过登录/付费/广告/访问限制，也不保存您的账号密码。"
)
STATUS_LOADING = "正在加载…"
STATUS_READY = "就绪 · 页面加载完成"
STATUS_LOAD_FAILED = "加载失败：请检查网址或网络（部分站点可能限制嵌入访问）"
STATUS_BLOCKED_SCHEME = "已阻止非网页协议（仅允许 http/https 页面）"

_ALLOWED_PAGE_SCHEMES = frozenset({"http", "https", "about", "data", "blob"})


class WebEngineUnavailableError(RuntimeError):
    """Raised when QtWebEngine is not installed in the current environment."""


def _load_webengine() -> tuple[Any, Any, Any]:
    loader = getattr(host_qt, "load_qtwebengine", None)
    if not callable(loader):
        raise WebEngineUnavailableError(WEBENGINE_UNAVAILABLE_MESSAGE)
    try:
        view_cls, profile_cls, page_cls = loader()
    except Exception as exc:  # noqa: BLE001 - optional dependency availability
        raise WebEngineUnavailableError(WEBENGINE_UNAVAILABLE_MESSAGE) from exc
    if view_cls is None or profile_cls is None or page_cls is None:
        raise WebEngineUnavailableError(WEBENGINE_UNAVAILABLE_MESSAGE)
    return view_cls, profile_cls, page_cls


def webengine_available() -> bool:
    """Return True when QtWebEngine can be imported through the host loader."""
    try:
        _load_webengine()
    except WebEngineUnavailableError:
        return False
    except Exception:  # noqa: BLE001
        return False
    return True


def _rgb_css(value: str, fallback: str = "transparent") -> str:
    """Convert a theme hex color into CSS rgb()/rgba() without literal hex CSS."""
    text = str(value or "").strip()
    if text.startswith("#"):
        digits = text[1:]
        if len(digits) == 3:
            digits = "".join(ch * 2 for ch in digits)
        if len(digits) in (6, 8):
            try:
                red = int(digits[0:2], 16)
                green = int(digits[2:4], 16)
                blue = int(digits[4:6], 16)
                alpha = int(digits[6:8], 16) / 255.0 if len(digits) == 8 else 1.0
            except ValueError:
                return fallback
            if alpha < 1.0:
                return f"rgba({red}, {green}, {blue}, {alpha:.3f})"
            return f"rgb({red}, {green}, {blue})"
    return text or fallback


class WebReaderDialog(QWidget):
    """Resizable, minimizable (fish-mode) embedded official-webpage viewer."""

    def __init__(self, plugin: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.plugin = plugin
        self._host_widget = parent
        self._closed = False
        self._shutdown_done = False
        self._closed_notified = False
        self._ready = False
        self._always_on_top = False
        self._compact_mode = False
        self._opacity = 0.95
        self._hidden_by_host = False
        self._loading_external = False
        self._pending_internal = False
        self._showing_start = False
        self._current_url = ""
        self._normal_size: tuple[int, int] = DEFAULT_DIALOG_SIZE
        self._clear_armed = False
        self._clear_armed_at = 0.0
        self._style = ""
        self.profile: Any = None
        self.page: Any = None
        self.view: Any = None
        self._popup_pages: list[Any] = []

        cfg = self._plugin_config()
        self._opacity = self._safe_opacity(cfg.get("opacity", self._opacity))
        self._always_on_top = bool(cfg.get("always_on_top", True))
        self._compact_mode = bool(cfg.get("compact_mode", False))
        saved_size = self._safe_window_size(cfg.get("window_size"))
        self._normal_size = saved_size

        self.setObjectName("WebReaderDialog")
        self.setWindowTitle(WINDOW_TITLE)
        self.resize(*saved_size)
        self.setMinimumSize(MIN_WIDTH, MIN_HEIGHT)

        view_cls, profile_cls, page_cls = _load_webengine()
        self._init_webengine(view_cls, profile_cls, page_cls)
        self._build_ui()
        self._apply_initial_state()
        self._apply_window_flags()
        self.apply_theme()

        if self._host_widget is not None:
            try:
                self._host_widget.installEventFilter(self)
            except RuntimeError:
                pass

        self._ready = True
        self._load_initial_page()

    # -- configuration access -------------------------------------------------

    def _plugin_config(self) -> dict[str, Any]:
        try:
            cfg = getattr(self.plugin, "config", None)
        except Exception:  # noqa: BLE001
            return {}
        return cfg if isinstance(cfg, dict) else {}

    @staticmethod
    def _safe_opacity(value: Any) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0.95
        if number != number:  # NaN
            return 0.95
        return max(OPACITY_MIN_PERCENT / 100.0, min(1.0, round(number, 2)))

    @staticmethod
    def _safe_window_size(value: Any) -> tuple[int, int]:
        if isinstance(value, (list, tuple)) and len(value) == 2:
            try:
                width = int(value[0])
                height = int(value[1])
            except (TypeError, ValueError):
                width = height = 0
            if width >= MIN_WIDTH and height >= MIN_HEIGHT:
                return (min(4096, width), min(4096, height))
        return DEFAULT_DIALOG_SIZE

    @property
    def opacity(self) -> float:
        return self._opacity

    @property
    def always_on_top(self) -> bool:
        return self._always_on_top

    @property
    def compact_mode(self) -> bool:
        return self._compact_mode

    @property
    def current_url(self) -> str:
        return self._current_url

    @property
    def is_closed(self) -> bool:
        return self._closed

    # -- WebEngine setup ------------------------------------------------------

    def _storage_path(self) -> Path:
        base: Any = None
        try:
            base = getattr(self.plugin, "data_dir", None)
        except Exception:  # noqa: BLE001
            base = None
        if base is None:
            base = Path(tempfile.gettempdir()) / "minireader_web_reader"
        return Path(base) / "web_profile"

    def _init_webengine(self, view_cls: Any, profile_cls: Any, page_cls: Any) -> None:
        storage_path = self._storage_path()
        storage_path.mkdir(parents=True, exist_ok=True)

        profile = profile_cls("minireader_web_reader", self)
        try:
            profile.setPersistentStoragePath(str(storage_path))
            profile.setCachePath(str(storage_path))
            policy_holder = getattr(
                profile_cls, "PersistentCookiesPolicy", profile_cls
            )
            force_persistent = getattr(
                policy_holder, "ForcePersistentCookies", None
            )
            if force_persistent is not None:
                profile.setPersistentCookiesPolicy(force_persistent)
        except Exception:  # noqa: BLE001 - keep the browser usable if a hint is missing
            logger.exception("could not configure isolated WebEngine profile")
        self.profile = profile

        dialog = self
        base_page = page_cls

        class _ReaderPage(base_page):  # type: ignore[misc, valid-type]
            blocked = Signal(str)

            def __init__(self, parent_profile: Any, owner: Any) -> None:
                super().__init__(parent_profile, owner)
                self._owner = owner

            def createWindow(self, _window_type: Any) -> Any:
                owner = getattr(self, "_owner", None)
                creator = getattr(owner, "_create_redirect_page", None)
                if creator is None:
                    return None
                return creator(self)

            def acceptNavigationRequest(  # noqa: N802 - Qt virtual method
                self, url: QUrl, _nav_type: Any, _is_main_frame: bool
            ) -> bool:
                scheme = str(url.scheme()).lower()
                owner = getattr(self, "_owner", None)
                internal = bool(getattr(owner, "_pending_internal", False))
                if scheme in ("http", "https"):
                    return True
                if internal and scheme in ("about", "data", "blob"):
                    return True
                try:
                    self.blocked.emit(scheme or "未知协议")
                except Exception:  # noqa: BLE001
                    pass
                return False

        page = _ReaderPage(profile, dialog)
        self.page = page
        view = view_cls(dialog)
        self.view = view
        view.setPage(page)
        view.page().setBackgroundColor(host_qt.QColor(theme.PALETTE["bg"]))

        view.loadStarted.connect(self._on_load_started)
        view.loadProgress.connect(self._on_load_progress)
        view.loadFinished.connect(self._on_load_finished)
        view.titleChanged.connect(self._on_title_changed)
        view.urlChanged.connect(self._on_url_changed)
        page.blocked.connect(self._on_navigation_blocked)

    def _create_redirect_page(self, opener: Any) -> Any:
        """Capture target=_blank/window.open URLs and reuse the single view.

        Returning the main page itself would replace the current history
        entry.  Returning no page would open a separate window.  A short-lived
        page that is never shown catches the requested URL and asks the one
        reader view to navigate, so the dialog stays single and Back works.
        """
        if self._closed or self.profile is None:
            return None
        try:
            page = type(opener)(self.profile, self)
        except Exception:  # noqa: BLE001 - never break the opener page
            logger.exception("could not create redirect page for target=_blank")
            return None
        self._popup_pages.append(page)

        def _redirect(url: Any, popup: Any = page) -> None:
            if self._closed:
                self._forget_popup_page(popup)
                return
            try:
                scheme = str(url.scheme()).lower()
            except Exception:  # noqa: BLE001
                scheme = ""
            if scheme in ("http", "https"):
                try:
                    self._load_url(url.toString(), external=True)
                except Exception:  # noqa: BLE001
                    logger.exception("could not redirect popup request into reader")
            self._forget_popup_page(popup)

        page.urlChanged.connect(_redirect)
        return page

    def _forget_popup_page(self, page: Any) -> None:
        try:
            if page in self._popup_pages:
                self._popup_pages.remove(page)
            page._owner = None
            page.deleteLater()
        except (RuntimeError, AttributeError):
            pass

    def _release_webengine(self) -> None:
        view = self.view
        page = self.page
        profile = self.profile
        popups = list(self._popup_pages)
        self._popup_pages.clear()
        self.view = None
        self.page = None
        self.profile = None
        for popup in popups:
            try:
                popup._owner = None
                popup.deleteLater()
            except (RuntimeError, AttributeError):
                pass
        if view is not None:
            try:
                view.stop()
            except (RuntimeError, AttributeError):
                pass
            try:
                view.setPage(None)
            except (RuntimeError, AttributeError, TypeError):
                pass
        if page is not None:
            try:
                page._owner = None
            except (RuntimeError, AttributeError):
                pass
            try:
                page.deleteLater()
            except (RuntimeError, AttributeError):
                pass
        if profile is not None:
            try:
                profile.deleteLater()
            except (RuntimeError, AttributeError):
                pass
        if view is not None:
            try:
                view.deleteLater()
            except (RuntimeError, AttributeError):
                pass

    # -- UI construction ------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)

        self.main_panel = QWidget(self)
        self.main_panel.setObjectName("WebReaderMainPanel")
        main_layout = QVBoxLayout(self.main_panel)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(6)
        outer.addWidget(self.main_panel)

        # Toolbar ----------------------------------------------------------
        toolbar = QWidget(self.main_panel)
        toolbar.setObjectName("WebReaderToolbar")
        row = QHBoxLayout(toolbar)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)

        self.back_button = self._make_button("←", "后退", "WebReaderBack")
        self.back_button.clicked.connect(self.go_back)
        self.forward_button = self._make_button("→", "前进", "WebReaderForward")
        self.forward_button.clicked.connect(self.go_forward)
        self.refresh_button = self._make_button("刷新", "刷新当前网页", "WebReaderRefresh")
        self.refresh_button.clicked.connect(self.reload_page)

        self.address_edit = QLineEdit(toolbar)
        self.address_edit.setObjectName("WebReaderAddress")
        self.address_edit.setPlaceholderText("输入官方网址，例如 https://www.qidian.com")
        self.address_edit.setClearButtonEnabled(True)
        self.address_edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.address_edit.setMinimumWidth(180)
        self.address_edit.returnPressed.connect(self.navigate)

        self.go_button = self._make_button("前往", "打开输入的官方网页", "WebReaderGo")
        self.go_button.setDefault(False)
        self.go_button.setAutoDefault(False)
        # QAbstractButton.clicked emits a bool; navigate() takes an optional
        # address string, so bind it explicitly or the bool would be mistaken
        # for the address.
        self.go_button.clicked.connect(lambda _checked=False: self.navigate())

        for widget in (
            self.back_button,
            self.forward_button,
            self.refresh_button,
            self.address_edit,
            self.go_button,
        ):
            row.addWidget(widget)

        toolbar_row2_widget = QWidget(self.main_panel)
        toolbar_row2_widget.setObjectName("WebReaderToolbar")
        toolbar_row2 = QHBoxLayout(toolbar_row2_widget)
        toolbar_row2.setContentsMargins(0, 0, 0, 0)
        toolbar_row2.setSpacing(6)

        self.bookmark_button = QPushButton("☆ 书签", toolbar_row2_widget)
        self.bookmark_button.setObjectName("WebReaderBookmarks")
        self.bookmark_button.setToolTip("从书签打开官方站点，或收藏当前网页")
        self.bookmark_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.bookmark_menu = QMenu(self.bookmark_button)
        self.bookmark_menu.aboutToShow.connect(self._rebuild_bookmark_menu)
        self.bookmark_button.setMenu(self.bookmark_menu)
        toolbar_row2.addWidget(self.bookmark_button)

        self.bookmark_add_action: Any = None
        self.bookmark_remove_action: Any = None

        self.top_button = QPushButton("置顶", toolbar_row2_widget)
        self.top_button.setObjectName("WebReaderAlwaysOnTop")
        self.top_button.setToolTip("切换窗口始终置顶")
        self.top_button.setCheckable(True)
        self.top_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.top_button.toggled.connect(self._on_top_toggled)
        toolbar_row2.addWidget(self.top_button)

        self.compact_button = QPushButton("极简", toolbar_row2_widget)
        self.compact_button.setObjectName("WebReaderCompact")
        self.compact_button.setToolTip("折叠为悬浮小按钮（摸鱼模式）")
        self.compact_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.compact_button.clicked.connect(self.toggle_compact_mode)
        toolbar_row2.addWidget(self.compact_button)

        toolbar_row2.addStretch(1)
        self.clear_label = QLabel("透明度", toolbar_row2_widget)
        self.clear_label.setObjectName("WebReaderFieldLabel")
        toolbar_row2.addWidget(self.clear_label)
        self.opacity_slider = QSlider(Qt.Horizontal, toolbar_row2_widget)
        self.opacity_slider.setObjectName("WebReaderOpacity")
        self.opacity_slider.setRange(OPACITY_MIN_PERCENT, OPACITY_MAX_PERCENT)
        self.opacity_slider.setSingleStep(1)
        self.opacity_slider.setPageStep(5)
        self.opacity_slider.setFixedWidth(96)
        self.opacity_slider.setToolTip("调整网页小窗整体透明度（20%–100%）")
        self.opacity_slider.valueChanged.connect(self._on_opacity_changed)
        toolbar_row2.addWidget(self.opacity_slider)

        main_layout.addWidget(toolbar)
        main_layout.addWidget(toolbar_row2_widget)

        # Web view ---------------------------------------------------------
        view_holder = QWidget(self.main_panel)
        view_holder.setObjectName("WebReaderViewHolder")
        view_layout = QVBoxLayout(view_holder)
        view_layout.setContentsMargins(0, 0, 0, 0)
        view_layout.setSpacing(0)
        self.view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.view.setMinimumHeight(180)
        view_layout.addWidget(self.view)
        main_layout.addWidget(view_holder, 1)

        # Status + footer --------------------------------------------------
        self.status_label = QLabel(INITIAL_STATUS, self.main_panel)
        self.status_label.setObjectName("WebReaderStatus")
        self.status_label.setWordWrap(True)
        self.status_label.setProperty("error", False)
        main_layout.addWidget(self.status_label)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(6)
        self.hint_label = QLabel(COMPLIANCE_HINT, self.main_panel)
        self.hint_label.setObjectName("WebReaderHint")
        self.hint_label.setWordWrap(True)
        self.hint_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        footer.addWidget(self.hint_label, 1)
        self.clear_data_button = QPushButton("清除登录缓存", self.main_panel)
        self.clear_data_button.setObjectName("WebReaderClearCache")
        self.clear_data_button.setToolTip(
            "清除本小窗独立浏览器配置中的 Cookie、HTTP 缓存和访问记录；不清除 MiniReader 书签"
        )
        self.clear_data_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.clear_data_button.clicked.connect(self._on_clear_cache_clicked)
        footer.addWidget(self.clear_data_button, 0, Qt.AlignBottom)
        main_layout.addLayout(footer)

        # Compact (fish-mode) floating button panel -------------------------
        self.compact_panel = QWidget(self)
        self.compact_panel.setObjectName("WebReaderCompactPanel")
        compact_layout = QHBoxLayout(self.compact_panel)
        compact_layout.setContentsMargins(2, 2, 2, 2)
        compact_layout.setSpacing(4)
        self.compact_restore_button = QPushButton("展开", self.compact_panel)
        self.compact_restore_button.setObjectName("WebReaderCompactRestore")
        self.compact_restore_button.setToolTip("恢复网页小窗")
        self.compact_restore_button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.compact_restore_button.clicked.connect(self.exit_compact_mode)
        compact_layout.addWidget(self.compact_restore_button, 1)
        self.compact_close_button = QPushButton("×", self.compact_panel)
        self.compact_close_button.setObjectName("WebReaderCompactClose")
        self.compact_close_button.setToolTip("关闭网页小窗")
        self.compact_close_button.setFixedWidth(28)
        self.compact_close_button.clicked.connect(self.close)
        compact_layout.addWidget(self.compact_close_button, 0)
        outer.addWidget(self.compact_panel)

    def _make_button(self, text: str, tooltip: str, name: str) -> QPushButton:
        button = QPushButton(text, self.main_panel if hasattr(self, "main_panel") else self)
        button.setObjectName(name)
        button.setToolTip(tooltip)
        button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        return button

    def _apply_initial_state(self) -> None:
        for widget in (
            self.address_edit,
            self.opacity_slider,
            self.top_button,
        ):
            widget.blockSignals(True)
        try:
            self.opacity_slider.setValue(int(round(self._opacity * 100)))
            self.top_button.setChecked(self._always_on_top)
        finally:
            for widget in (
                self.address_edit,
                self.opacity_slider,
                self.top_button,
            ):
                widget.blockSignals(False)
        self._apply_window_opacity()
        self._rebuild_bookmark_menu()
        if self._compact_mode:
            self._set_compact_layout(True, initial=True)
        else:
            self._set_compact_layout(False, initial=True)

    def _apply_window_opacity(self) -> None:
        try:
            self.setWindowOpacity(self._opacity)
        except (RuntimeError, AttributeError):
            pass

    # -- theme / style --------------------------------------------------------

    def _build_qss(self) -> str:
        p = theme.PALETTE
        x = theme.ACTIVE_EXTRAS
        hover = p["hover"]
        pressed = x.get("pressed_bg", hover)
        disabled_fg = x.get("disabled_fg", p["faint"])
        disabled_bg = x.get("disabled_bg", p["bg"])
        menu_bg = x.get("menu_bg", p["panel"])
        menu_fg = x.get("menu_fg", p["fg"])
        menu_hover = x.get("menu_hover", hover)
        menu_border = x.get("menu_border", p["border"])
        return f"""
QWidget#WebReaderDialog, QWidget#WebReaderMainPanel, QWidget#WebReaderCompactPanel {{
    background: {p["bg"]};
    color: {p["fg"]};
}}
QWidget#WebReaderToolbar {{
    background: {p["bg"]};
}}
QPushButton {{
    background: {p["card"]};
    color: {p["fg"]};
    border: 1px solid {p["border"]};
    border-radius: 6px;
    padding: 5px 9px;
}}
QPushButton:hover {{
    background: {hover};
    border-color: {p["accent"]};
}}
QPushButton:pressed, QPushButton:checked {{
    background: {pressed};
    border-color: {p["accent"]};
}}
QPushButton:disabled {{
    color: {disabled_fg};
    background: {disabled_bg};
    border-color: {p["border"]};
}}
QPushButton#WebReaderCompact {{
    background: {p["field"]};
}}
QPushButton#WebReaderCompactRestore {{
    background: {p["accent"]};
    color: {p["bg"]};
    border: none;
    border-radius: 5px;
    padding: 4px 8px;
    font-weight: 600;
}}
QPushButton#WebReaderClearCache {{
    color: {p["warn"]};
}}
QLineEdit#WebReaderAddress {{
    background: {p["field"]};
    color: {p["fg"]};
    border: 1px solid {p["border"]};
    border-radius: 6px;
    padding: 5px 8px;
    selection-background-color: {p["accent"]};
    selection-color: {p["bg"]};
}}
QLineEdit#WebReaderAddress:focus {{
    border-color: {p["accent"]};
}}
QLabel#WebReaderFieldLabel {{
    color: {p["muted"]};
}}
QLabel#WebReaderStatus {{
    color: {p["muted"]};
    padding: 2px 2px;
}}
QLabel#WebReaderStatus[error="true"] {{
    color: {p["warn"]};
}}
QLabel#WebReaderHint {{
    color: {p["faint"]};
    font-size: 11px;
}}
QWidget#WebReaderViewHolder {{
    background: {p["panel"]};
    border: 1px solid {p["border"]};
    border-radius: 6px;
}}
QSlider#WebReaderOpacity::groove:horizontal {{
    height: 4px;
    background: {p["border"]};
    border-radius: 2px;
}}
QSlider#WebReaderOpacity::sub-page:horizontal {{
    background: {p["accent"]};
    border-radius: 2px;
}}
QSlider#WebReaderOpacity::handle:horizontal {{
    width: 12px;
    height: 12px;
    margin: -4px 0;
    border-radius: 6px;
    background: {p["accent"]};
}}
QMenu {{
    background: {menu_bg};
    color: {menu_fg};
    border: 1px solid {menu_border};
    padding: 4px;
}}
QMenu::item {{
    padding: 5px 18px 5px 10px;
    border-radius: 4px;
}}
QMenu::item:selected {{
    background: {menu_hover};
}}
QMenu::item:disabled {{
    color: {disabled_fg};
}}
QMenu::separator {{
    height: 1px;
    background: {menu_border};
    margin: 4px 6px;
}}
"""

    def apply_theme(self) -> None:
        """Rebuild QSS from the live palette; does not persist any theme."""
        if self._closed:
            return
        self._style = self._build_qss()
        try:
            self.setStyleSheet(self._style)
            self.bookmark_menu.setStyleSheet(self._style)
        except RuntimeError:
            return
        if self._engine_alive():
            try:
                self.view.page().setBackgroundColor(host_qt.QColor(theme.PALETTE["bg"]))
            except (RuntimeError, AttributeError):
                pass
        if self._showing_start and self._ready and self._engine_alive():
            self._render_start_page(preserve_status=True)

    def _engine_alive(self) -> bool:
        return self.view is not None and self.page is not None and self.profile is not None

    # -- initial page / start content ----------------------------------------

    def _build_start_html(self) -> str:
        p = theme.PALETTE
        bg = _rgb_css(p["bg"])
        panel = _rgb_css(p["panel"])
        fg = _rgb_css(p["fg"])
        muted = _rgb_css(p["muted"])
        faint = _rgb_css(p["faint"])
        accent = _rgb_css(p["accent"])
        border = _rgb_css(p["border"])
        return (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>摸鱼网页小窗</title><style>"
            "html,body{height:100%;margin:0;}"
            f"body{{background:{bg};color:{fg};font-family:'Microsoft YaHei UI','Microsoft YaHei','Segoe UI',sans-serif;"
            "display:flex;align-items:center;justify-content:center;}}"
            f".card{{max-width:520px;margin:24px;padding:26px 30px;background:{panel};"
            f"border:1px solid {border};border-radius:12px;text-align:center;}}"
            "h1{font-size:22px;margin:0 0 10px;font-weight:600;}"
            f"p{{font-size:13px;line-height:1.75;color:{muted};margin:8px 0;}}"
            f".tag{{color:{accent};font-size:12px;letter-spacing:1px;margin-bottom:10px;}}"
            f".fine{{font-size:12px;color:{faint};margin-top:16px;}}"
            f".dot{{display:inline-block;width:8px;height:8px;border-radius:4px;background:{accent};margin-right:6px;}}"
            "</style></head><body><div class='card'>"
            "<div class='tag'><span class='dot'></span>OFFICIAL WEB · 嵌入式小窗</div>"
            "<h1>摸鱼网页小窗</h1>"
            "<p>在上方输入官方网址，或从「☆ 书签」选择起点中文网、微信读书、晋江文学城等官方站点。</p>"
            "<p>本小窗只是浏览器壳：不抓取、不解析、不注入、不绕过登录与付费；正文与账号都在官网页面内。</p>"
            "<p class='fine'>可随时点「置顶」「极简」切换小窗形态；关闭或禁用插件后不保留后台线程。</p>"
            "</div></body></html>"
        )

    def _render_start_page(self, preserve_status: bool = False) -> None:
        view = self.view
        if view is None or self._closed:
            return
        self._pending_internal = True
        self._showing_start = True
        self._loading_external = False
        if not preserve_status:
            self._current_url = ""
            self._set_status(INITIAL_STATUS, error=False)
        try:
            view.setHtml(self._build_start_html(), QUrl("about:blank"))
        except RuntimeError:
            pass

    def _load_initial_page(self) -> None:
        last_url = ""
        try:
            last_url = str(getattr(self.plugin, "last_url", "") or "")
        except Exception:  # noqa: BLE001
            last_url = ""
        valid = False
        if last_url:
            try:
                from minireader.plugins.builtin.web_reader.storage import (
                    normalize_web_url,
                )

                last_url = normalize_web_url(last_url)
                valid = True
            except (ValueError, TypeError):
                valid = False
        if valid:
            self._showing_start = False
            self.address_edit.setText(last_url)
            self._load_url(last_url, external=True)
        else:
            self._render_start_page(preserve_status=False)

    # -- navigation -----------------------------------------------------------

    def navigate(self, text: str | None = None) -> bool:
        if self._closed:
            return False
        raw = self.address_edit.text() if text is None else text
        try:
            from minireader.plugins.builtin.web_reader.storage import (
                normalize_web_url,
            )

            url = normalize_web_url(raw)
        except (ValueError, TypeError) as exc:
            self._set_status(f"地址无效：{exc}", error=True)
            return False
        self.address_edit.setText(url)
        self._load_url(url, external=True)
        return True

    def _load_url(self, url: str, external: bool = True) -> None:
        if self._closed or self.view is None:
            return
        self._loading_external = bool(external)
        self._pending_internal = False
        self._showing_start = False
        self._current_url = url
        self._set_status(f"{STATUS_LOADING} {url}", error=False)
        try:
            self.view.setUrl(QUrl(url))
        except RuntimeError:
            pass

    def _open_bookmark(self, url: str) -> None:
        if self._closed:
            return
        try:
            from minireader.plugins.builtin.web_reader.storage import (
                normalize_web_url,
            )

            normalized = normalize_web_url(url)
        except (ValueError, TypeError) as exc:
            self._set_status(f"书签地址无效：{exc}", error=True)
            return
        self.address_edit.setText(normalized)
        self._load_url(normalized, external=True)

    def go_back(self) -> None:
        if self._closed or self.view is None:
            return
        try:
            history = self.view.history()
            if history is not None and history.canGoBack():
                self.view.back()
        except (RuntimeError, AttributeError):
            pass

    def go_forward(self) -> None:
        if self._closed or self.view is None:
            return
        try:
            history = self.view.history()
            if history is not None and history.canGoForward():
                self.view.forward()
        except (RuntimeError, AttributeError):
            pass

    def reload_page(self) -> None:
        if self._closed or self.view is None:
            return
        try:
            self.view.reload()
        except RuntimeError:
            pass

    def _set_status(self, text: str, error: bool = False) -> None:
        self._last_status = text
        try:
            self.status_label.setText(text)
            if bool(self.status_label.property("error")) != bool(error):
                self.status_label.setProperty("error", bool(error))
                style = self.status_label.style()
                if style is not None:
                    style.unpolish(self.status_label)
                    style.polish(self.status_label)
            self.status_label.update()
        except RuntimeError:
            pass

    @property
    def status_text(self) -> str:
        try:
            return self.status_label.text()
        except (RuntimeError, AttributeError):
            return getattr(self, "_last_status", "")

    # -- WebEngine signal handlers --------------------------------------------

    def _on_load_started(self) -> None:
        if self._closed or self._pending_internal:
            return
        if self._loading_external:
            self._set_status(STATUS_LOADING, error=False)

    def _on_load_progress(self, progress: int) -> None:
        if self._closed or self._pending_internal or not self._loading_external:
            return
        self._set_status(f"{STATUS_LOADING} {int(progress)}%", error=False)

    def _on_load_finished(self, ok: bool) -> None:
        if self._closed:
            return
        if self._pending_internal:
            self._pending_internal = False
            return
        if not self._loading_external:
            return
        self._loading_external = False
        if ok:
            self._set_status(STATUS_READY, error=False)
        else:
            self._set_status(STATUS_LOAD_FAILED, error=True)

    def _on_title_changed(self, title: str) -> None:
        if self._closed:
            return
        clean = (title or "").strip()
        if clean and clean != WINDOW_TITLE:
            self.setWindowTitle(f"{WINDOW_TITLE} · {clean[:60]}")
        else:
            self.setWindowTitle(WINDOW_TITLE)

    def _on_url_changed(self, url: Any) -> None:
        if self._closed:
            return
        try:
            scheme = str(url.scheme()).lower()
            if scheme not in ("http", "https"):
                return
            raw = url.toString()
            from minireader.plugins.builtin.web_reader.storage import (
                normalize_web_url,
            )

            normalized = normalize_web_url(raw)
        except (ValueError, TypeError, RuntimeError, AttributeError):
            return
        self._current_url = normalized
        self._showing_start = False
        if self.address_edit.text() != normalized:
            self.address_edit.setText(normalized)
        try:
            setter = getattr(self.plugin, "set_last_url", None)
            if callable(setter):
                setter(normalized)
        except Exception:  # noqa: BLE001 - a persistence issue must not stop browsing
            logger.exception("could not persist last_url")

    def _on_navigation_blocked(self, scheme: str) -> None:
        if self._closed:
            return
        self._set_status(
            f"{STATUS_BLOCKED_SCHEME}：{scheme}", error=True
        )

    # -- bookmarks ------------------------------------------------------------

    def _rebuild_bookmark_menu(self) -> None:
        try:
            menu = self.bookmark_menu
            menu.clear()
        except RuntimeError:
            return
        bookmarks: list[Any] = []
        try:
            bookmarks = list(getattr(self.plugin, "bookmarks", []) or [])
        except Exception:  # noqa: BLE001
            bookmarks = []
        from minireader.qt import QAction

        for item in bookmarks:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title", "") or "网页书签")
            url = str(item.get("url", "") or "")
            if not url:
                continue
            action = QAction(f"{title} · {url}", menu)
            action.setToolTip(url)
            action.setData(url)
            action.triggered.connect(
                lambda _checked=False, target=url: self._open_bookmark(target)
            )
            menu.addAction(action)
        menu.addSeparator()
        can_add = bool(self._current_url) and not self._is_current_bookmarked()
        can_remove = bool(self._current_url) and self._is_current_bookmarked()
        self.bookmark_add_action = QAction("添加当前页为书签", menu)
        self.bookmark_add_action.setEnabled(can_add)
        self.bookmark_add_action.triggered.connect(self.add_current_bookmark)
        menu.addAction(self.bookmark_add_action)
        self.bookmark_remove_action = QAction("移除当前页书签", menu)
        self.bookmark_remove_action.setEnabled(can_remove)
        self.bookmark_remove_action.triggered.connect(self.remove_current_bookmark)
        menu.addAction(self.bookmark_remove_action)

    def _is_current_bookmarked(self) -> bool:
        if not self._current_url:
            return False
        try:
            checker = getattr(self.plugin, "is_bookmarked", None)
            return bool(checker(self._current_url)) if callable(checker) else False
        except Exception:  # noqa: BLE001
            return False

    def add_current_bookmark(self) -> bool:
        if self._closed:
            return False
        if not self._current_url:
            self._set_status("当前没有可收藏的网页", error=True)
            return False
        title = ""
        try:
            if self.view is not None:
                title = self.view.title()
        except RuntimeError:
            title = ""
        try:
            adder = getattr(self.plugin, "add_bookmark", None)
            added = bool(adder(title, self._current_url)) if callable(adder) else False
        except Exception:  # noqa: BLE001
            added = False
        if added:
            self._set_status("已加入书签（保存于书签菜单）", error=False)
        else:
            self._set_status("添加书签失败：书签已满或地址无效", error=True)
        self._rebuild_bookmark_menu()
        return added

    def remove_current_bookmark(self) -> bool:
        if self._closed:
            return False
        if not self._current_url:
            self._set_status("当前没有可移除的书签", error=True)
            return False
        try:
            remover = getattr(self.plugin, "remove_bookmark", None)
            removed = (
                bool(remover(self._current_url)) if callable(remover) else False
            )
        except Exception:  # noqa: BLE001
            removed = False
        if removed:
            self._set_status("已移除当前页书签", error=False)
        else:
            self._set_status("当前网页不在书签中", error=True)
        self._rebuild_bookmark_menu()
        return removed

    # -- visual controls ------------------------------------------------------

    def set_opacity(self, value: float | int) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return self._opacity
        if number != number or number in (float("inf"), float("-inf")):
            return self._opacity
        number = max(OPACITY_MIN_PERCENT / 100.0, min(1.0, round(number, 2)))
        self._opacity = number
        try:
            self.opacity_slider.blockSignals(True)
            self.opacity_slider.setValue(int(round(number * 100)))
            self.opacity_slider.blockSignals(False)
        except RuntimeError:
            pass
        self._apply_window_opacity()
        if not self._closed:
            try:
                setter = getattr(self.plugin, "set_opacity", None)
                if callable(setter):
                    setter(number)
            except Exception:  # noqa: BLE001
                logger.exception("could not persist opacity")
        return number

    def _on_opacity_changed(self, value: int) -> None:
        if not self._ready or self._closed:
            return
        self.set_opacity(int(value) / 100.0)

    def set_always_on_top(self, enabled: bool) -> None:
        flag = bool(enabled)
        self._always_on_top = flag
        try:
            self.top_button.blockSignals(True)
            self.top_button.setChecked(flag)
            self.top_button.blockSignals(False)
        except RuntimeError:
            pass
        self._apply_window_flags()
        if not self._closed:
            try:
                setter = getattr(self.plugin, "set_always_on_top", None)
                if callable(setter):
                    setter(flag)
            except Exception:  # noqa: BLE001
                logger.exception("could not persist always_on_top")

    def _on_top_toggled(self, checked: bool) -> None:
        if not self._ready or self._closed:
            return
        self.set_always_on_top(checked)

    def _apply_window_flags(self) -> None:
        was_visible = self.isVisible()
        host = self._host_widget
        hide_from_taskbar = False
        try:
            hide_from_taskbar = bool(
                getattr(getattr(host, "settings", None), "hide_from_taskbar", False)
            )
        except Exception:  # noqa: BLE001
            hide_from_taskbar = False
        flags = Qt.Tool if hide_from_taskbar else Qt.Window
        flags |= Qt.WindowTitleHint | Qt.WindowCloseButtonHint
        if self._always_on_top:
            flags |= Qt.WindowStaysOnTopHint
        if self._host_widget is not None:
            # Keep Qt.Tool/Window behavior but let Qt manage ownership from parent.
            pass
        self.setWindowFlags(flags)
        if was_visible and not self._closed:
            self.show()
            if self._always_on_top:
                self.raise_()

    def set_compact_mode(self, enabled: bool, persist: bool = True) -> None:
        flag = bool(enabled)
        changed = flag != self._compact_mode
        self._set_compact_layout(flag, initial=False)
        if persist and not self._closed:
            try:
                setter = getattr(self.plugin, "set_compact_mode", None)
                if callable(setter):
                    setter(flag)
            except Exception:  # noqa: BLE001
                logger.exception("could not persist compact_mode")
        if changed:
            self._rebuild_bookmark_menu()

    def toggle_compact_mode(self) -> None:
        if self._closed:
            return
        self.set_compact_mode(not self._compact_mode)

    def exit_compact_mode(self) -> None:
        if self._closed:
            return
        if self._compact_mode:
            self.set_compact_mode(False)

    def _set_compact_layout(self, enabled: bool, initial: bool = False) -> None:
        if enabled:
            if not self._compact_mode and not initial:
                try:
                    size = self.size()
                    if size.width() >= MIN_WIDTH and size.height() >= MIN_HEIGHT:
                        self._normal_size = (size.width(), size.height())
                except RuntimeError:
                    pass
            self._compact_mode = True
            self.main_panel.setVisible(False)
            self.compact_panel.setVisible(True)
            self.setMinimumSize(0, 0)
            self.resize(*COMPACT_DIALOG_SIZE)
        else:
            self._compact_mode = False
            self.compact_panel.setVisible(False)
            self.main_panel.setVisible(True)
            self.setMinimumSize(MIN_WIDTH, MIN_HEIGHT)
            width, height = self._normal_size
            if width >= MIN_WIDTH and height >= MIN_HEIGHT:
                self.resize(width, height)
            else:
                self.resize(*DEFAULT_DIALOG_SIZE)

    # -- isolated profile cleanup ---------------------------------------------

    def clear_browsing_data(self, confirm: bool = True) -> bool:
        """Clear cookies/cache/visited links of this dialog's isolated profile.

        With ``confirm=True`` the first call only arms a confirmation and asks
        the user to click again ("再次点击确认清除"); the second call clears.
        Bookmarks and MiniReader data are never touched.
        """
        if self._closed:
            return False
        now = time.monotonic()
        if confirm:
            if not self._clear_armed or (now - self._clear_armed_at) > CLEAR_CONFIRM_SECONDS:
                self._clear_armed = True
                self._clear_armed_at = now
                try:
                    self.clear_data_button.setText("再次点击确认清除")
                except RuntimeError:
                    pass
                self._set_status(
                    "将清除本小窗独立浏览器配置中的 Cookie、缓存与访问记录（再次点击「清除登录缓存」确认；"
                    f"{int(CLEAR_CONFIRM_SECONDS)} 秒内有效）；不会清除书签或 MiniReader 数据。",
                    error=False,
                )
                return False
        self._clear_armed = False
        self._clear_armed_at = 0.0
        try:
            self.clear_data_button.setText("清除登录缓存")
        except RuntimeError:
            pass
        profile = self.profile
        if profile is None:
            self._set_status("清除登录缓存失败：网页视图已关闭", error=True)
            return False
        try:
            store = profile.cookieStore()
            if store is not None:
                store.deleteAllCookies()
            profile.clearHttpCache()
            clear_links = getattr(profile, "clearAllVisitedLinks", None)
            if callable(clear_links):
                clear_links()
        except (RuntimeError, AttributeError):
            self._set_status("清除登录缓存失败，请稍后重试", error=True)
            return False
        self._set_status(
            "已清除本小窗的 Cookie、HTTP 缓存与访问记录；书签和 MiniReader 数据未受影响。",
            error=False,
        )
        return True

    def _on_clear_cache_clicked(self) -> None:
        self.clear_browsing_data(confirm=True)

    # -- host visibility / shutdown -------------------------------------------

    def eventFilter(self, watched: Any, event: Any) -> bool:  # noqa: N802
        try:
            if (
                watched is self._host_widget
                and self._host_widget is not None
                and not self._closed
            ):
                event_type = event.type()
                if event_type == QEvent.Hide:
                    if self.isVisible():
                        self._hidden_by_host = True
                        self.hide()
                elif event_type == QEvent.Show and self._hidden_by_host:
                    self._hidden_by_host = False
                    QTimer.singleShot(0, self._restore_after_host_show)
        except RuntimeError:
            pass
        return super().eventFilter(watched, event)

    def _restore_after_host_show(self) -> None:
        if self._closed:
            return
        host = self._host_widget
        try:
            host_visible = host is not None and host.isVisible()
        except RuntimeError:
            host_visible = False
        if not host_visible:
            return
        try:
            self.show()
            if self._always_on_top:
                self.raise_()
        except RuntimeError:
            pass

    def shutdown(self) -> None:
        """Stop WebEngine, detach signals/events and release profile resources."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._closed = True
        self._hidden_by_host = False
        self._clear_armed = False
        try:
            if self._compact_mode:
                width, height = self._normal_size
            else:
                width, height = self.width(), self.height()
            if width >= MIN_WIDTH and height >= MIN_HEIGHT:
                size_setter = getattr(self.plugin, "set_window_size", None)
                if callable(size_setter):
                    size_setter(width, height)
            setter = getattr(self.plugin, "set_last_url", None)
            if callable(setter) and self._current_url:
                setter(self._current_url)
            for name, value in (
                ("set_opacity", self._opacity),
                ("set_always_on_top", self._always_on_top),
                ("set_compact_mode", self._compact_mode),
            ):
                callback = getattr(self.plugin, name, None)
                if callable(callback):
                    callback(value)
        except Exception:  # noqa: BLE001
            pass
        if self._host_widget is not None:
            try:
                self._host_widget.removeEventFilter(self)
            except RuntimeError:
                pass
        try:
            self.hide()
        except RuntimeError:
            pass
        self._release_webengine()
        try:
            self.deleteLater()
        except RuntimeError:
            pass

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        try:
            self.shutdown()
        except Exception:  # noqa: BLE001
            logger.exception("web reader dialog shutdown failed")
        if not self._closed_notified:
            self._closed_notified = True
            plugin = self.plugin
            callback = getattr(plugin, "_on_dialog_closed", None)
            if callable(callback):
                try:
                    callback(self)
                except Exception:  # noqa: BLE001
                    logger.exception("web reader dialog close callback failed")
        try:
            event.accept()
        except Exception:  # noqa: BLE001
            super().closeEvent(event)


__all__ = [
    "WINDOW_TITLE",
    "WEBENGINE_UNAVAILABLE_MESSAGE",
    "INITIAL_STATUS",
    "COMPLIANCE_HINT",
    "DEFAULT_DIALOG_SIZE",
    "COMPACT_DIALOG_SIZE",
    "WebEngineUnavailableError",
    "webengine_available",
    "WebReaderDialog",
]
