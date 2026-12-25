"""Pure-Python plugin shell for 摸鱼网页小窗（web_reader）.

Compliance boundary
-------------------
This plugin is only a minimized browser shell for official websites.  It does
not fetch/parse/cache chapter text, does not inject scripts to bypass paywalls,
ads or anti-bot checks, and never reads login credentials.  Login, rendering and
subscriptions stay inside the official pages loaded by the user's own account
in QtWebEngine.  The only network client is the browser engine itself.

The plugin package stays free of Qt imports; the WebEngine-backed dialog lives
in ``minireader.plugins.builtin.web_reader.ui.web_reader_dialog`` and is
imported only when the host entry
is activated.
"""

from __future__ import annotations

import copy
import logging
from importlib import import_module
from pathlib import Path
from typing import Any

from minireader.plugins.base import PluginBase, PluginContext

from .storage import (
    MAX_WINDOW_SIZE,
    MAX_BOOKMARKS,
    MAX_TITLE_LENGTH,
    MIN_WINDOW_SIZE,
    PLUGIN_ID,
    default_config,
    normalize_bookmark_title,
    normalize_opacity,
    normalize_web_url,
    sanitize_config,
)

logger = logging.getLogger(__name__)

ENTRY_ID = "web_reader_open"
ENTRY_LABEL = "摸鱼网页小窗"
ENTRY_TOOLTIP = "打开嵌入式官方网页阅读小窗（可在官网登录自有账号阅读）"
READY_MESSAGE = "摸鱼网页小窗已就绪。"
UI_UNAVAILABLE_MESSAGE = "网页小窗界面需要在带图形界面的 MiniReader 宿主中打开。"
ENGINE_UNAVAILABLE_MESSAGE = (
    "当前环境未安装 QtWebEngine（可运行 pip install PySide6-WebEngine 启用）。"
)
PLUGIN_REQUIRES_WEBENGINE = (
    "摸鱼网页小窗是官方站点的嵌入式浏览器壳，需要 QtWebEngine；"
    "本插件不抓取、不解析、不注入，也不会绕过任何登录、付费或访问限制。"
)


class WebReaderPlugin(PluginBase):
    """Manage the tiny embedded-browser panel and its persisted preferences."""

    def __init__(self) -> None:
        super().__init__()
        self.open_panel_hook: Any = None
        self._active = False
        self._dialog: Any = None
        self._data_dir: Path | None = None
        self._config: dict[str, Any] = default_config()

    # -- lifecycle ---------------------------------------------------------

    def on_load(self, ctx: PluginContext) -> None:
        super().on_load(ctx)
        self._data_dir = Path(ctx.get_data_dir())
        self._config = sanitize_config(ctx.load_config())
        ctx.on_theme_changed(self._on_theme_changed)
        ctx.register_entry(ENTRY_ID, ENTRY_LABEL, ENTRY_TOOLTIP, self._open_entry)

    def on_enable(self) -> None:
        self._active = True

    def on_disable(self) -> None:
        self._active = False
        self._close_dialog()

    def on_unload(self) -> None:
        self._active = False
        self._close_dialog()
        super().on_unload()

    # -- configuration helpers ---------------------------------------------

    @property
    def data_dir(self) -> Path | None:
        return self._data_dir

    @property
    def config(self) -> dict[str, Any]:
        """A copy of the validated current configuration."""
        return copy.deepcopy(self._config)

    @property
    def bookmarks(self) -> list[dict[str, str]]:
        return copy.deepcopy(self._config.get("bookmarks", []))

    @property
    def last_url(self) -> str:
        return str(self._config.get("last_url", ""))

    @property
    def opacity(self) -> float:
        return float(self._config.get("opacity", 0.95))

    @property
    def always_on_top(self) -> bool:
        return bool(self._config.get("always_on_top", True))

    @property
    def compact_mode(self) -> bool:
        return bool(self._config.get("compact_mode", False))

    @property
    def window_size(self) -> tuple[int, int]:
        raw = self._config.get("window_size")
        if isinstance(raw, (list, tuple)) and len(raw) == 2:
            try:
                width, height = int(raw[0]), int(raw[1])
            except (TypeError, ValueError):
                width, height = 860, 640
            if width > 0 and height > 0:
                return (
                    max(MIN_WINDOW_SIZE[0], min(MAX_WINDOW_SIZE[0], width)),
                    max(MIN_WINDOW_SIZE[1], min(MAX_WINDOW_SIZE[1], height)),
                )
        return (860, 640)

    def _persist(self) -> bool:
        ctx = self.context
        if ctx is None:
            return False
        try:
            ok, message = ctx.save_config(copy.deepcopy(self._config))
        except Exception as exc:  # noqa: BLE001 - a settings write must not crash reading
            logger.warning("web_reader config save raised: %s", exc)
            return False
        if not ok:
            logger.warning("web_reader config save failed: %s", message)
        return bool(ok)

    def add_bookmark(self, title: str, url: str) -> bool:
        """Add or update a bookmark (presets and custom entries alike)."""
        try:
            normalized = normalize_web_url(url)
        except (ValueError, TypeError):
            return False
        clean_title = normalize_bookmark_title(title, normalized)
        bookmarks = list(self._config.get("bookmarks", []))
        for item in bookmarks:
            if isinstance(item, dict) and item.get("url") == normalized:
                item["title"] = clean_title
                self._config["bookmarks"] = bookmarks
                return self._persist()
        if len(bookmarks) >= MAX_BOOKMARKS:
            return False
        bookmarks.append({"title": clean_title[:MAX_TITLE_LENGTH], "url": normalized})
        self._config["bookmarks"] = bookmarks
        return self._persist()

    def remove_bookmark(self, url: str) -> bool:
        """Remove a bookmark by URL; returns True only when something changed."""
        try:
            normalized = normalize_web_url(url)
        except (ValueError, TypeError):
            return False
        bookmarks = list(self._config.get("bookmarks", []))
        kept = [item for item in bookmarks if item.get("url") != normalized]
        if len(kept) == len(bookmarks):
            return False
        self._config["bookmarks"] = kept
        return self._persist()

    def is_bookmarked(self, url: str) -> bool:
        try:
            normalized = normalize_web_url(url)
        except (ValueError, TypeError):
            return False
        return any(item.get("url") == normalized for item in self._config.get("bookmarks", []))

    def set_last_url(self, url: str) -> bool:
        try:
            normalized = normalize_web_url(url)
        except (ValueError, TypeError):
            return False
        if self._config.get("last_url") == normalized:
            return True
        self._config["last_url"] = normalized
        return self._persist()

    def set_opacity(self, value: Any) -> bool:
        try:
            opacity = normalize_opacity(value)
        except (ValueError, TypeError):
            return False
        if self._config.get("opacity") == opacity:
            return True
        self._config["opacity"] = opacity
        return self._persist()

    def set_always_on_top(self, enabled: bool) -> bool:
        flag = bool(enabled)
        if self._config.get("always_on_top") == flag:
            return True
        self._config["always_on_top"] = flag
        return self._persist()

    def set_compact_mode(self, enabled: bool) -> bool:
        flag = bool(enabled)
        if self._config.get("compact_mode") == flag:
            return True
        self._config["compact_mode"] = flag
        return self._persist()

    def set_window_size(self, width: int, height: int) -> bool:
        try:
            clean_width = int(width)
            clean_height = int(height)
        except (TypeError, ValueError):
            return False
        if clean_width <= 0 or clean_height <= 0:
            return False
        clean_width = max(MIN_WINDOW_SIZE[0], min(MAX_WINDOW_SIZE[0], clean_width))
        clean_height = max(MIN_WINDOW_SIZE[1], min(MAX_WINDOW_SIZE[1], clean_height))
        if self._config.get("window_size") == [clean_width, clean_height]:
            return True
        self._config["window_size"] = [clean_width, clean_height]
        return self._persist()

    # -- entry / theme / dialog lifecycle ----------------------------------

    def _open_entry(self, *_args: Any) -> None:
        if not self._active:
            return
        ctx = self.context
        hook = self.open_panel_hook
        if not callable(hook):
            hook = getattr(self, "open_panel", None)
        if callable(hook):
            try:
                hook()
                return
            except Exception as exc:  # noqa: BLE001 - keep host callback isolation
                logger.exception("web_reader open_panel_hook failed")
                if ctx is not None:
                    try:
                        ctx.show_message("摸鱼网页小窗", f"打开小窗失败：{exc}", "error")
                    except Exception:  # noqa: BLE001
                        pass
                return

        host: Any = None
        is_widget = False
        if ctx is not None:
            try:
                host = ctx.host_window()
                checker = getattr(host, "isWidgetType", None)
                is_widget = callable(checker) and bool(checker())
            except Exception:  # noqa: BLE001 - fall back to friendly message
                logger.exception("cannot query host window for web_reader")
                host = None
                is_widget = False
        if not is_widget:
            if ctx is not None:
                ctx.show_message("摸鱼网页小窗", UI_UNAVAILABLE_MESSAGE, "info")
            return

        # The host UI module is imported on demand only: the plugin package and
        # the regular reader startup never import Qt/WebEngine through it.
        try:
            ui_module = import_module(
                "minireader.plugins.builtin.web_reader.ui.web_reader_dialog"
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("cannot import web reader dialog module")
            if ctx is not None:
                try:
                    ctx.show_message("摸鱼网页小窗", f"打开网页小窗界面失败：{exc}", "error")
                except Exception:  # noqa: BLE001
                    pass
            return

        # Missing QtWebEngine is an expected optional-dependency case, not an
        # error state: show a friendly status message and leave the plugin loaded.
        try:
            available = bool(ui_module.webengine_available())
        except Exception:  # noqa: BLE001
            available = False
        if not available:
            self._dialog = None
            if ctx is not None:
                try:
                    ctx.show_message("摸鱼网页小窗", ENGINE_UNAVAILABLE_MESSAGE, "warning")
                except Exception:  # noqa: BLE001
                    pass
            return

        try:
            dialog = self._dialog
            reused = False
            if dialog is not None:
                try:
                    if not getattr(dialog, "_closed", False):
                        dialog.apply_theme()
                        dialog.show()
                        dialog.raise_()
                        dialog.activateWindow()
                        reused = True
                    else:
                        self._dialog = None
                except RuntimeError:
                    self._dialog = None
            if not reused:
                dialog = ui_module.WebReaderDialog(self, parent=host)
                self._dialog = dialog
                dialog.show()
                dialog.raise_()
                dialog.activateWindow()
        except Exception as exc:  # noqa: BLE001 - never let the entry crash the host
            logger.exception("cannot open web reader dialog")
            self._dialog = None
            if ctx is not None:
                try:
                    message = str(exc)
                    if isinstance(exc, getattr(ui_module, "WebEngineUnavailableError", ())):
                        ctx.show_message("摸鱼网页小窗", ENGINE_UNAVAILABLE_MESSAGE, "warning")
                    else:
                        ctx.show_message("摸鱼网页小窗", f"打开网页小窗失败：{message}", "error")
                except Exception:  # noqa: BLE001
                    pass
            return
        if ctx is not None:
            try:
                ctx.show_message("摸鱼网页小窗", READY_MESSAGE, "info")
            except Exception:  # noqa: BLE001
                logger.exception("cannot show web reader ready message")

    def _on_theme_changed(self, _theme: str = "") -> None:
        dialog = self._dialog
        if dialog is None or getattr(dialog, "_closed", False):
            return
        try:
            dialog.apply_theme()
        except RuntimeError:
            self._dialog = None
        except Exception:  # noqa: BLE001 - a reskin must not break reading
            logger.exception("cannot apply theme to web reader dialog")

    def _on_dialog_closed(self, dialog: Any) -> None:
        if self._dialog is dialog:
            self._dialog = None

    def _close_dialog(self) -> None:
        dialog = self._dialog
        self._dialog = None
        if dialog is None:
            return
        shutdown = getattr(dialog, "shutdown", None)
        if callable(shutdown):
            try:
                shutdown()
            except Exception:  # noqa: BLE001 - disable/unload must never raise
                logger.exception("cannot shut down web reader dialog")
        try:
            dialog.close()
        except RuntimeError:
            pass
        except Exception:  # noqa: BLE001
            logger.exception("cannot close web reader dialog")

    # -- status -------------------------------------------------------------

    def get_status(self) -> dict:
        base = super().get_status()
        cfg = self._config
        base.update(
            {
                "active": bool(self._active),
                "dialog_open": self._dialog is not None
                and not bool(getattr(self._dialog, "_closed", False)),
                "bookmarks": len(cfg.get("bookmarks", [])),
                "last_url": cfg.get("last_url", ""),
                "opacity": cfg.get("opacity", 0.95),
                "always_on_top": bool(cfg.get("always_on_top", True)),
                "compact_mode": bool(cfg.get("compact_mode", False)),
                "mode": "embedded_official_browser_shell",
            }
        )
        return base


def create_plugin() -> WebReaderPlugin:
    """Factory named by plugin.json's ``plugin:create_plugin`` entry."""
    return WebReaderPlugin()


__all__ = [
    "PLUGIN_ID",
    "ENTRY_ID",
    "ENTRY_LABEL",
    "ENTRY_TOOLTIP",
    "READY_MESSAGE",
    "UI_UNAVAILABLE_MESSAGE",
    "ENGINE_UNAVAILABLE_MESSAGE",
    "PLUGIN_REQUIRES_WEBENGINE",
    "WebReaderPlugin",
    "create_plugin",
]
