"""Legado 手动登录与 Cookie 同步窗口。

登录只在用户可见的窗口中手动完成；本模块不识别验证码、不绕过人机校验、
不保存账号密码。密码输入只交给插件内存中的登录动作，界面与日志不展示
密码或 Cookie 明文。QtWebEngine 通过 ``load_qtwebengine()`` 懒加载，
不可用时仍可手动粘贴 Cookie 并使用动态登录表单。
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from minireader import qt as host_qt
from minireader.qt import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTabWidget,
    QThread,
    QUrl,
    QVBoxLayout,
    QWidget,
    Signal,
)

WEBENGINE_UNAVAILABLE_MESSAGE = (
    "当前环境未启用 QtWebEngine（可选组件缺失或不可用）。"
    "已降级为纯 Cookie 粘贴与登录表单模式；请先在浏览器中手动登录后粘贴 Cookie。"
)
NO_LOGIN_FORM_MESSAGE = "该书源没有提供可执行的登录表单（loginUi）。"

_ORPHAN_THREADS: set["_LoginActionTask"] = set()
_HTTP_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


def _discard_orphan(thread: Any) -> None:
    _ORPHAN_THREADS.discard(thread)


def _text_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    data = getattr(value, "data", None)
    if callable(data):
        try:
            raw = data()
            if isinstance(raw, (bytes, bytearray)):
                return bytes(raw).decode("utf-8", "replace")
            if isinstance(raw, str):
                return raw
        except Exception:  # noqa: BLE001
            pass
    return str(value or "")


def _host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _cookie_domain_matches(host: str, domain: str) -> bool:
    if not host:
        return False
    normalized = domain.lower().lstrip(".")
    return normalized == host or host.endswith("." + normalized)


class _LoginActionTask(QThread):
    """Run one user-clicked loginUi action off the UI thread."""

    succeeded = Signal(str, object)
    failed = Signal(str, str)

    def __init__(self, token: str, fn: Any) -> None:
        super().__init__()
        self._token = token
        self._fn = fn

    def run(self) -> None:  # noqa: D401 - QThread entry point
        try:
            result = self._fn()
        except Exception as exc:  # noqa: BLE001 - isolate plugin failures
            self.failed.emit(self._token, f"{type(exc).__name__}: {exc}")
        else:
            self.succeeded.emit(self._token, result)


class LegadoLoginDialog(QDialog):
    """Non-modal per-source login and Cookie synchronization dialog."""

    sessionChanged = Signal(str)

    def __init__(self, plugin: Any, source_id: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.plugin = plugin
        self.source_id = str(source_id or "").strip()
        self.setObjectName("LegadoLoginDialog")
        self.setModal(False)
        self.setWindowTitle("Legado 登录 / Cookie")
        self._closed = False
        self._task_seq = 0
        self._current_token = ""
        self._login_running = False
        self._threads: dict[str, _LoginActionTask] = {}
        # Values are captured for the exact action that was launched, so a
        # later form edit cannot defeat result redaction while it is running.
        self._action_values: dict[str, dict[str, Any]] = {}
        self._browser_cookies: dict[tuple[str, str], str] = {}
        self._cookie_buffer: list[tuple[str, str]] = []

        self.profile: Any = None
        self.page: Any = None
        self.web_view: Any = None
        self.cookie_store: Any = None
        self.webengine_available = False
        self.webengine_reason = ""

        self._record = self._read_record()
        self._raw = self._raw_source(self._record)
        self.source_name = str(
            getattr(self._record, "name", "")
            or self._raw.get("bookSourceName")
            or self.source_id
            or "未命名书源"
        )
        self.default_login_url = self._compute_default_login_url()
        self.login_fields: list[dict[str, Any]] = []
        self.form_inputs: list[QLineEdit] = []
        self.input_values: dict[str, QLineEdit] = {}
        self.login_buttons: list[QPushButton] = []

        self._build_ui()
        self._setup_webengine()
        self._load_login_ui()
        self._update_action_states()

    # ------------------------------------------------------------ read source
    def _read_record(self) -> Any:
        getter = getattr(self.plugin, "get_legado_source", None)
        if not callable(getter):
            return None
        try:
            return getter(self.source_id)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _raw_source(record: Any) -> dict[str, Any]:
        if isinstance(record, dict):
            raw = record.get("raw")
            if isinstance(raw, dict):
                return raw
            return record
        raw = getattr(record, "raw", None)
        if isinstance(raw, dict):
            return raw
        url = str(getattr(record, "url", "") or "")
        name = str(getattr(record, "name", "") or "")
        return {"bookSourceUrl": url, "bookSourceName": name}

    def _compute_default_login_url(self) -> str:
        login_url = str(self._raw.get("loginUrl") or "").strip()
        base_url = str(
            self._raw.get("bookSourceUrl")
            or getattr(self._record, "url", "")
            or ""
        ).strip()
        if _HTTP_URL_RE.match(login_url):
            return login_url
        if _HTTP_URL_RE.match(base_url):
            return base_url
        return ""

    # ------------------------------------------------------------------ UI
    def _button(self, text: str, *, name: str = "") -> QPushButton:
        button = QPushButton(text)
        if name:
            button.setObjectName(name)
        return button

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        heading = QLabel(
            f"书源：{self.source_name}\n"
            "请在下方可见窗口中手动登录。MiniReader 不会读取或保存您的账号密码，"
            "也不会自动绕过验证码；登录完成后同步当前站点 Cookie 即可。"
        )
        heading.setObjectName("LegadoLoginHeading")
        heading.setWordWrap(True)
        root.addWidget(heading)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("LegadoLoginTabs")
        self.web_tab = QWidget()
        self.web_tab.setObjectName("LegadoWebLoginTab")
        self.form_tab = QWidget()
        self.form_tab.setObjectName("LegadoLoginFormTab")
        self.tabs.addTab(self.web_tab, "网页登录")
        self.tabs.addTab(self.form_tab, "登录表单")
        root.addWidget(self.tabs, 1)
        self._build_web_tab()
        self._build_form_tab()

        self.login_status_label = QLabel("就绪")
        self.login_status_label.setObjectName("LegadoLoginStatusLabel")
        self.login_status_label.setWordWrap(True)
        self.status_label = self.login_status_label
        root.addWidget(self.login_status_label)

    def _build_web_tab(self) -> None:
        layout = QVBoxLayout(self.web_tab)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        nav = QHBoxLayout()
        nav.setSpacing(6)
        self.url_input = QLineEdit(self.default_login_url)
        self.url_input.setObjectName("LegadoLoginUrlInput")
        self.url_input.setPlaceholderText("输入 http/https 登录网址")
        self.url_input.setClearButtonEnabled(True)
        self.url_input.returnPressed.connect(self._on_go_clicked)
        nav.addWidget(QLabel("网址"))
        nav.addWidget(self.url_input, 1)
        self.go_btn = self._button("打开", name="LegadoLoginGoButton")
        self.go_btn.clicked.connect(self._on_go_clicked)
        nav.addWidget(self.go_btn)
        layout.addLayout(nav)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        self.back_btn = self._button("后退", name="LegadoLoginBackButton")
        self.forward_btn = self._button("前进", name="LegadoLoginForwardButton")
        self.reload_btn = self._button("刷新", name="LegadoLoginReloadButton")
        self.sync_cookie_btn = self._button(
            "同步当前站点 Cookie", name="LegadoSyncCookieButton"
        )
        self.clear_session_btn = self._button(
            "清除该源登录态", name="LegadoClearSessionButton"
        )
        self.clear_login_btn = self.clear_session_btn
        self.back_btn.clicked.connect(self._on_back_clicked)
        self.forward_btn.clicked.connect(self._on_forward_clicked)
        self.reload_btn.clicked.connect(self._on_reload_clicked)
        self.sync_cookie_btn.clicked.connect(self._on_sync_clicked)
        self.clear_session_btn.clicked.connect(self._on_clear_session_clicked)
        for button in (
            self.back_btn,
            self.forward_btn,
            self.reload_btn,
            self.sync_cookie_btn,
            self.clear_session_btn,
        ):
            toolbar.addWidget(button)
        toolbar.addStretch(1)
        layout.addLayout(toolbar)

        self.webengine_notice_label = QLabel("")
        self.webengine_notice_label.setObjectName("LegadoWebEngineNotice")
        self.webengine_notice_label.setWordWrap(True)
        self.webengine_notice_label.hide()
        layout.addWidget(self.webengine_notice_label)

        self.web_container = QWidget()
        self.web_container.setObjectName("LegadoWebEngineContainer")
        self.web_layout = QVBoxLayout(self.web_container)
        self.web_layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.web_container, 1)

        manual_row = QHBoxLayout()
        manual_row.setSpacing(6)
        manual_row.addWidget(QLabel("手动粘贴 Cookie"))
        self.cookie_input = QLineEdit()
        self.cookie_input.setObjectName("LegadoManualCookieInput")
        self.cookie_input.setPlaceholderText("粘贴当前站点的 Cookie 请求头（仅保存在插件数据目录）")
        self.cookie_input.setClearButtonEnabled(True)
        self.manual_cookie_input = self.cookie_input
        manual_row.addWidget(self.cookie_input, 1)
        self.manual_cookie_btn = self._button(
            "保存手动 Cookie", name="LegadoManualCookieButton"
        )
        self.manual_cookie_btn.clicked.connect(self._on_manual_cookie_clicked)
        manual_row.addWidget(self.manual_cookie_btn)
        layout.addLayout(manual_row)

    def _build_form_tab(self) -> None:
        self.form_layout = QVBoxLayout(self.form_tab)
        self.form_layout.setContentsMargins(8, 8, 8, 8)
        self.form_layout.setSpacing(6)

    # ---------------------------------------------------------- WebEngine
    def _profile_dir(self) -> Path:
        data_dir = getattr(self.plugin, "data_dir", None)
        root = (
            Path(data_dir) / "legado_login_profiles"
            if data_dir
            else Path(tempfile.gettempdir()) / "minireader-legado-login-profiles"
        )
        digest = hashlib.sha1(self.source_id.encode("utf-8")).hexdigest()[:16]
        return root / digest

    def _setup_webengine(self) -> None:
        loader = getattr(host_qt, "load_qtwebengine", None)
        view_cls = profile_cls = page_cls = None
        if callable(loader):
            try:
                view_cls, profile_cls, page_cls = loader()
            except Exception:  # noqa: BLE001
                view_cls = profile_cls = page_cls = None
        if not (view_cls and profile_cls and page_cls):
            self._show_webengine_fallback("")
            return
        try:
            profile_dir = self._profile_dir()
            persistent = profile_dir / "persistent"
            cache = profile_dir / "cache"
            persistent.mkdir(parents=True, exist_ok=True)
            cache.mkdir(parents=True, exist_ok=True)
            profile_name = f"minireader_legado_{hashlib.sha1(self.source_id.encode('utf-8')).hexdigest()[:16]}"
            try:
                profile = profile_cls(profile_name, self)
            except TypeError:
                profile = profile_cls(self)
            try:
                profile.setPersistentStoragePath(str(persistent))
                profile.setCachePath(str(cache))
            except Exception:  # noqa: BLE001
                pass
            view = view_cls(self.web_container)
            page = page_cls(profile, view)
            view.setPage(page)
            self.profile = profile
            self.page = page
            self.web_view = view
            self.web_layout.addWidget(view)
            try:
                view.urlChanged.connect(self._on_url_changed)
                view.loadFinished.connect(self._on_load_finished)
            except Exception:  # noqa: BLE001
                pass
            try:
                store = profile.cookieStore()
                self.cookie_store = store
                store.cookieAdded.connect(self._on_cookie_added)
            except Exception:  # noqa: BLE001
                self.cookie_store = None
            self.webengine_available = True
            if _HTTP_URL_RE.match(self.default_login_url):
                self.url_input.setText(self.default_login_url)
                view.load(QUrl(self.default_login_url))
            else:
                self._set_status("请输入 http/https 登录网址并在窗口中手动登录。")
        except Exception as exc:  # noqa: BLE001 - optional WebEngine failure
            self._cleanup_webengine()
            self._show_webengine_fallback(f"{type(exc).__name__}")

    def _show_webengine_fallback(self, detail: str) -> None:
        self.webengine_available = False
        message = WEBENGINE_UNAVAILABLE_MESSAGE
        if detail:
            message += f"（原因类型：{detail}）"
        self.webengine_reason = message
        self.webengine_notice_label.setText(message)
        self.webengine_notice_label.show()
        for button in (
            self.go_btn,
            self.back_btn,
            self.forward_btn,
            self.reload_btn,
        ):
            button.setEnabled(False)

    def _on_url_changed(self, url: Any) -> None:
        if self._closed:
            return
        try:
            text = url.toString() if hasattr(url, "toString") else str(url)
        except Exception:  # noqa: BLE001
            return
        if text:
            self.url_input.setText(text)

    def _on_load_finished(self, ok: bool) -> None:
        if self._closed:
            return
        self._set_status("网页加载完成，请手动登录后同步 Cookie。" if ok else "网页加载失败，可检查网址或改用手动粘贴 Cookie。", error=not ok)

    def _validate_url(self, text: str) -> str:
        value = str(text or "").strip()
        if not _HTTP_URL_RE.match(value) or not _host_of(value):
            self._set_status("请输入有效的 http/https 登录网址。", error=True)
            return ""
        return value

    def _on_go_clicked(self) -> None:
        url = self._validate_url(self.url_input.text())
        if not url:
            return
        if self.web_view is None:
            self._set_status(WEBENGINE_UNAVAILABLE_MESSAGE, error=True)
            return
        self.url_input.setText(url)
        self.web_view.load(QUrl(url))

    def _on_back_clicked(self) -> None:
        if self.web_view is not None:
            self.web_view.back()

    def _on_forward_clicked(self) -> None:
        if self.web_view is not None:
            self.web_view.forward()

    def _on_reload_clicked(self) -> None:
        if self.web_view is not None:
            self.web_view.reload()

    # ------------------------------------------------------------ Cookies
    def _on_cookie_added(self, cookie: Any) -> None:
        """Remember a cookie event without logging or displaying its value."""
        if self._closed:
            return
        try:
            name = _text_of(cookie.name())
            value = _text_of(cookie.value())
            domain = _text_of(cookie.domain())
        except Exception:  # noqa: BLE001
            return
        if not name:
            return
        if domain:
            self._browser_cookies[(domain.lower(), name)] = value
        else:
            self._cookie_buffer.append((name, value))

    def _current_host(self) -> str:
        text = self.url_input.text().strip()
        if not _HTTP_URL_RE.match(text) and self.web_view is not None:
            try:
                text = self.web_view.url().toString()
            except Exception:  # noqa: BLE001
                text = ""
        return _host_of(text)

    def _collected_cookie_header(self) -> str:
        host = self._current_host()
        if not host:
            return ""
        items: list[tuple[str, str]] = []
        for (domain, name), value in self._browser_cookies.items():
            if domain == "" or _cookie_domain_matches(host, domain):
                items.append((name, value))
        items.extend(self._cookie_buffer)
        # Preserve the most recent value per cookie name.
        latest: dict[str, str] = {}
        for name, value in items:
            latest[name] = value
        return "; ".join(f"{name}={value}" for name, value in latest.items())

    def _set_status(self, message: str, *, error: bool = False) -> None:
        self.login_status_label.setText(str(message))
        try:
            self.login_status_label.setProperty("error", bool(error))
            style = self.login_status_label.style()
            if style is not None:
                style.unpolish(self.login_status_label)
                style.polish(self.login_status_label)
        except Exception:  # noqa: BLE001
            pass

    def _save_cookie_header(self, raw_cookie: str, *, url: str = "") -> bool:
        if not raw_cookie:
            self._set_status("没有可保存的 Cookie。", error=True)
            return False
        target_url = url or self.url_input.text().strip() or self.default_login_url
        try:
            setter = getattr(self.plugin, "set_legado_source_cookies", None)
            if not callable(setter):
                raise RuntimeError("当前阅读插件不支持 Cookie 同步。")
            setter(self.source_id, target_url, raw_cookie)
        except Exception as exc:  # noqa: BLE001
            # Exception text can contain the cookie header; never echo it.
            self._set_status(f"保存 Cookie 失败（{type(exc).__name__}）。", error=True)
            return False
        self.cookie_input.clear()
        self._cookie_buffer.clear()
        self._set_status("已保存该书源的 Cookie 登录态，后续请求会自动携带。")
        self.sessionChanged.emit(self.source_id)
        return True

    def sync_browser_cookies(self) -> bool:
        """Collect cookies for the current site and persist them via the plugin."""
        raw_cookie = self._collected_cookie_header()
        if not raw_cookie:
            if self.cookie_input.text().strip():
                self._set_status("未捕获到浏览器的站点 Cookie；可使用下方“保存手动 Cookie”。", error=True)
            else:
                self._set_status("未捕获到当前站点的 Cookie，请先手动登录后再试。", error=True)
            return False
        return self._save_cookie_header(raw_cookie)

    def apply_manual_cookie(self) -> bool:
        """Persist a user-pasted Cookie request header after input validation."""
        raw_cookie = self.cookie_input.text().strip()
        if not raw_cookie:
            self._set_status("请先粘贴 Cookie 请求头。", error=True)
            return False
        # A Cookie header must be one line of name=value pairs. Do not echo input.
        if "\n" in raw_cookie or "\r" in raw_cookie or "=" not in raw_cookie:
            self._set_status("Cookie 格式无效：请输入单行 name=value; name2=value2。", error=True)
            return False
        url = self.url_input.text().strip()
        if url and not _HTTP_URL_RE.match(url):
            self._set_status("当前网址不是 http/https，无法确定 Cookie 保存位置。", error=True)
            return False
        return self._save_cookie_header(raw_cookie, url=url or self.default_login_url)

    def clear_session(self) -> bool:
        """Clear this source's persisted cookies, login header, and browser cookies."""
        try:
            cleaner = getattr(self.plugin, "clear_legado_source_session", None)
            if callable(cleaner):
                cleaner(self.source_id)
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"清除登录态失败（{type(exc).__name__}）。", error=True)
            return False
        self._browser_cookies.clear()
        self._cookie_buffer.clear()
        self.cookie_input.clear()
        try:
            if self.cookie_store is not None:
                self.cookie_store.deleteAllCookies()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.profile is not None and hasattr(self.profile, "clearHttpCache"):
                self.profile.clearHttpCache()
        except Exception:  # noqa: BLE001
            pass
        self._set_status("已清除该书源的登录态与已保存 Cookie。")
        self.sessionChanged.emit(self.source_id)
        return True

    def _on_manual_cookie_clicked(self) -> None:
        self.apply_manual_cookie()

    def _on_sync_clicked(self) -> None:
        self.sync_browser_cookies()

    def _on_clear_session_clicked(self) -> None:
        self.clear_session()

    # ----------------------------------------------------------- login form
    def _load_login_ui(self) -> None:
        getter = getattr(self.plugin, "get_legado_login_ui", None)
        notice = QLabel(NO_LOGIN_FORM_MESSAGE)
        notice.setObjectName("LegadoLoginFormNotice")
        notice.setWordWrap(True)
        if not callable(getter):
            self.form_layout.addWidget(notice)
            return
        try:
            fields = list(getter(self.source_id) or [])
        except Exception as exc:  # noqa: BLE001
            failed = QLabel(f"读取登录表单失败（{type(exc).__name__}）。仍可使用网页登录或手动 Cookie。")
            failed.setObjectName("LegadoLoginFormError")
            failed.setWordWrap(True)
            self.form_layout.addWidget(failed)
            return
        self.login_fields = [dict(item) for item in fields if isinstance(item, dict)]
        if not self.login_fields:
            self.form_layout.addWidget(notice)
            self.form_layout.addStretch(1)
            return
        for index, field in enumerate(self.login_fields):
            kind = str(field.get("type") or "text").lower()
            label = str(field.get("label") or field.get("title") or field.get("name") or "")
            if kind == "title":
                title = QLabel(label)
                title.setObjectName(f"LegadoLoginFormTitle_{index}")
                title.setWordWrap(True)
                self.form_layout.addWidget(title)
                continue
            if kind == "button":
                button = self._button(label or "登录", name=f"LegadoLoginActionButton_{index}")
                button.clicked.connect(
                    lambda _checked=False, field=field: self._on_login_action(field)
                )
                self.login_buttons.append(button)
                self.form_layout.addWidget(button)
                continue
            wrapper = QHBoxLayout()
            if label:
                caption = QLabel(label)
                caption.setObjectName(f"LegadoLoginFormLabel_{index}")
                wrapper.addWidget(caption)
            edit = QLineEdit()
            edit.setObjectName(f"LegadoLoginInput_{index}")
            if kind == "password":
                edit.setEchoMode(QLineEdit.Password)
            edit.setPlaceholderText(str(field.get("placeholder") or ""))
            value = field.get("value")
            if kind != "password" and value not in (None, ""):
                edit.setText(str(value))
            wrapper.addWidget(edit, 1)
            self.form_layout.addLayout(wrapper)
            self.form_inputs.append(edit)
            self.input_values[str(field.get("name") or "")] = edit
        self.form_layout.addStretch(1)

    def _collect_form_values(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for field in self.login_fields:
            kind = str(field.get("type") or "text").lower()
            if kind not in ("text", "password"):
                continue
            name = str(field.get("name") or "")
            edit = self.input_values.get(name)
            if name and edit is not None:
                values[name] = edit.text()
        return values

    def _redact_action_text(self, text: str, values: dict[str, Any]) -> str:
        output = str(text or "")
        for field in self.login_fields:
            if str(field.get("type") or "").lower() != "password":
                continue
            secret = str(values.get(str(field.get("name") or ""), "") or "")
            if secret:
                output = output.replace(secret, "***")
        pasted_cookie = self.cookie_input.text().strip()
        if len(pasted_cookie) >= 8:
            output = output.replace(pasted_cookie, "***")
        return output

    def _on_login_action(self, field: dict[str, Any]) -> None:
        if self._closed or self._login_running:
            return
        values = self._collect_form_values()
        action = str(field.get("action") or field.get("name") or "").strip()
        self._task_seq += 1
        token = f"login-{self._task_seq}"
        self._action_values[token] = values
        self._current_token = token
        self._login_running = True
        self._set_status("正在执行登录操作，请稍候…")
        self._update_action_states()
        runner = getattr(self.plugin, "run_legado_login_action", None)

        def work() -> Any:
            if not callable(runner):
                raise RuntimeError("当前阅读插件不支持登录动作。")
            return runner(self.source_id, action, values)

        thread = _LoginActionTask(token, work)
        self._threads[token] = thread
        thread.succeeded.connect(self._on_action_succeeded)
        thread.failed.connect(self._on_action_failed)
        thread.finished.connect(lambda t=thread, k=token: self._on_action_thread_finished(k, t))
        thread.start()

    def _on_action_succeeded(self, token: str, result: Any) -> None:
        if self._closed or token != self._current_token:
            return
        self._login_running = False
        self._update_action_states()
        if isinstance(result, dict):
            ok = bool(result.get("ok"))
            message = str(result.get("message") or ("登录操作已完成。" if ok else "登录操作失败。"))
        else:
            ok = bool(result)
            message = "登录操作已完成。" if ok else "登录操作失败。"
        # The adapter redacts secrets; redact with the values that were sent
        # as a second safety net even if the form was edited in the meantime.
        values = self._action_values.get(token, {})
        message = self._redact_action_text(message, values)
        self._set_status(message, error=not ok)
        if ok:
            self.sessionChanged.emit(self.source_id)

    def _on_action_failed(self, token: str, message: str) -> None:
        if self._closed or token != self._current_token:
            return
        self._login_running = False
        self._update_action_states()
        safe = self._redact_action_text(message, self._action_values.get(token, {}))
        self._set_status(f"登录操作失败：{safe}", error=True)

    def _on_action_thread_finished(self, token: str, thread: Any) -> None:
        self._threads.pop(token, None)
        if self._current_token == token:
            self._login_running = False
            self._update_action_states()
        try:
            thread.deleteLater()
        except RuntimeError:
            pass

    def _update_action_states(self) -> None:
        enabled = not self._closed and not self._login_running
        for button in self.login_buttons:
            button.setEnabled(enabled)
        if hasattr(self, "manual_cookie_btn"):
            self.manual_cookie_btn.setEnabled(not self._closed)
        if hasattr(self, "sync_cookie_btn"):
            self.sync_cookie_btn.setEnabled(not self._closed)
        if hasattr(self, "clear_session_btn"):
            self.clear_session_btn.setEnabled(not self._closed)

    # --------------------------------------------------------------- cleanup
    def _cleanup_webengine(self) -> None:
        if self.web_view is not None:
            try:
                if self.web_view.page() is not None:
                    self.web_view.setPage(None)
            except Exception:  # noqa: BLE001
                pass
        if self.page is not None:
            try:
                self.page.deleteLater()
            except RuntimeError:
                pass
        if self.profile is not None:
            try:
                self.profile.deleteLater()
            except RuntimeError:
                pass
        if self.web_view is not None:
            try:
                self.web_view.deleteLater()
            except RuntimeError:
                pass
        self.cookie_store = None
        self.page = None
        self.profile = None
        self.web_view = None

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt event name
        if not self._closed:
            self._closed = True
            self._current_token = ""
            self._login_running = False
            self._action_values.clear()
            threads = list(self._threads.items())
            self._threads.clear()
            for _token, thread in threads:
                for signal in (thread.succeeded, thread.failed, thread.finished):
                    try:
                        signal.disconnect()
                    except (TypeError, RuntimeError):
                        pass
                if thread.isRunning():
                    _ORPHAN_THREADS.add(thread)
                    thread.finished.connect(lambda t=thread: _discard_orphan(t))
                    thread.finished.connect(thread.deleteLater)
                    thread.quit()
                else:
                    thread.deleteLater()
            self._cleanup_webengine()
        super().closeEvent(event)


__all__ = ["LegadoLoginDialog"]
