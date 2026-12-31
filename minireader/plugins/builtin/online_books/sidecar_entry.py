"""Dual-mode entry point for the ``online_books`` sidecar module (protocol v1).

This file intentionally imports only Python stdlib at module load time so
``module.hello`` -> ``host.ready`` completes with zero heavy imports (no
``bs4``, ``lxml``, ``py_mini_racer``, ``zhconv``, or any Qt binding).

Modes:
    * Host IPC:   ``python -u sidecar_entry.py --host-ipc stdio [--data-dir PATH]``
    * Standalone: ``python sidecar_entry.py [--data-dir PATH]``
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from importlib import import_module
from pathlib import Path
from typing import Any, Callable, Mapping

MODULE_ID = "online_books"
PROTOCOL_VERSION = 1
_DEFAULT_VERSION = "1.0.0"


def _module_root() -> Path:
    return Path(__file__).resolve().parent


def _read_version() -> str:
    root = _module_root()
    for candidate in (root / "module.json", root / "plugin.json"):
        try:
            if candidate.is_file():
                data = json.loads(candidate.read_text(encoding="utf-8-sig"))
                if isinstance(data, Mapping) and data.get("version"):
                    return str(data["version"])
        except (OSError, ValueError, TypeError):
            continue
    return _DEFAULT_VERSION


def _default_data_dir() -> Path:
    env_dir = os.environ.get("MINIREADER_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "MiniReader" / "plugin_data" / MODULE_ID


def _ensure_repo_on_path() -> None:
    """Support running from either the unpacked zip root or the source tree."""
    here = _module_root()
    # Unpacked zip layout: <module_dir>/sidecar_entry.py + <module_dir>/online_books/
    if (here / MODULE_ID / "plugin.py").is_file() and str(here) not in sys.path:
        sys.path.insert(0, str(here))
    # Repository layout: <repo>/minireader/plugins/builtin/online_books/sidecar_entry.py
    if len(here.parents) >= 4:
        repo_root = here.parents[3]
        if (repo_root / "minireader" / "__init__.py").is_file():
            if str(repo_root) not in sys.path:
                sys.path.insert(0, str(repo_root))


class _StandaloneContext:
    """Minimal stdlib PluginContext used outside the main MiniReader process."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._entries: dict[str, Any] = {}
        self._theme_callbacks: list[Callable[[str], Any]] = []
        self.messages: list[dict[str, str]] = []
        self.refreshed: list[Any] = []

    def get_data_dir(self) -> Path:
        return self._data_dir

    def register_entry(
        self, entry_id: str, label: str, tooltip: str = "", callback: Any = None
    ) -> None:
        self._entries[str(entry_id)] = {
            "entry_id": str(entry_id),
            "label": str(label),
            "tooltip": str(tooltip),
            "callback": callback,
        }

    def unregister_entries(self) -> None:
        self._entries.clear()

    def on_theme_changed(self, callback: Callable[[str], Any]) -> None:
        self._theme_callbacks.append(callback)

    def notify_theme(self, theme: str) -> None:
        for cb in list(self._theme_callbacks):
            cb(theme)

    def show_message(self, title: str, message: str, level: str = "info") -> None:
        self.messages.append({"title": str(title), "message": str(message), "level": str(level)})

    def refresh_book(self, book: Any) -> None:
        self.refreshed.append(book)

    def host_window(self) -> Any:
        return None


def _import_plugin_factory() -> Callable[[], Any]:
    _ensure_repo_on_path()
    try:
        from minireader.plugins.builtin.online_books.plugin import create_plugin

        return create_plugin
    except ImportError:
        from online_books.plugin import create_plugin  # type: ignore[import-not-found]

        return create_plugin


def _serialize_item(item: Any) -> Any:
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    as_dict = getattr(item, "as_dict", None)
    if callable(as_dict):
        return as_dict()
    if isinstance(item, Mapping):
        return dict(item)
    return item


class OnlineBooksSidecarServer:
    """JSON-RPC 2.0 stdio handler with lazy plugin/channel initialization."""

    def __init__(
        self,
        *,
        data_dir: Path | str | None = None,
        plugin_factory: Callable[[], Any] | None = None,
        version: str | None = None,
    ) -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else _default_data_dir()
        self._plugin_factory = plugin_factory
        self.version = str(version or _read_version())
        self._plugin: Any | None = None
        self._ctx: _StandaloneContext | None = None
        self.theme = "light"
        self.stealth_hidden = False

    def _ensure_plugin(self) -> Any:
        if self._plugin is not None:
            return self._plugin
        factory = self._plugin_factory or _import_plugin_factory()
        plugin = factory()
        ctx = _StandaloneContext(self.data_dir)
        plugin.on_load(ctx)
        plugin.on_enable()
        self._ctx = ctx
        self._plugin = plugin
        return plugin

    def _shutdown_plugin(self) -> None:
        plugin = self._plugin
        self._plugin = None
        if plugin is not None:
            try:
                plugin.on_unload()
            except Exception:  # noqa: BLE001
                pass

    def handle_notification(self, method: str, params: Any) -> None:
        data = params if isinstance(params, Mapping) else {}
        if method == "host.theme_changed":
            self.theme = str(data.get("theme") or self.theme)
            if self._ctx is not None:
                self._ctx.notify_theme(self.theme)
        elif method == "host.set_stealth":
            self.stealth_hidden = bool(data.get("hidden", False))

    def handle_request(self, method: str, params: Any) -> tuple[bool, Any]:
        """Return ``(ok, result_or_error_dict)`` for one JSON-RPC request."""
        args = params if isinstance(params, Mapping) else {}
        if method == "module.hello":
            return True, {
                "protocol_version": PROTOCOL_VERSION,
                "id": MODULE_ID,
                "version": self.version,
                "capabilities": [
                    "book_provider",
                    "online_reading",
                    "legado_sources",
                    "rich_content",
                ],
            }
        if method == "module.shutdown":
            self._shutdown_plugin()
            return True, {"ok": True}
        if method == "module.source_list":
            plugin = self._ensure_plugin()
            manager = getattr(plugin, "channel_manager", None)
            channels = (
                [_serialize_item(item) for item in manager.list_channels()]
                if manager is not None and hasattr(manager, "list_channels")
                else []
            )
            legado_store = getattr(plugin, "legado_store", None)
            legado_sources = (
                [
                    _serialize_item(rec)
                    for rec in legado_store.query_sources(limit=None)
                ]
                if legado_store is not None and hasattr(legado_store, "query_sources")
                else []
            )
            return True, {"channels": channels, "legado_sources": legado_sources}
        if method == "module.search":
            query = str(args.get("query") or "")
            plugin = self._ensure_plugin()
            books = plugin.search_books(
                query,
                by=str(args.get("by") or "title"),
                page=int(args.get("page") or 1),
                channel_id=args.get("channel_id"),
                channel_ids=args.get("channel_ids"),
                use_cache=bool(args.get("use_cache", True)),
            )
            return True, {"books": [_serialize_item(item) for item in books]}
        if method == "module.toc":
            channel_id = str(args.get("channel_id") or "")
            remote_id = str(args.get("remote_id") or "")
            if not channel_id or not remote_id:
                return False, {
                    "code": -32602,
                    "message": "module.toc requires channel_id and remote_id",
                }
            plugin = self._ensure_plugin()
            chapters = plugin.fetch_chapters(
                channel_id,
                remote_id,
                use_cache=bool(args.get("use_cache", True)),
            )
            return True, {"chapters": [_serialize_item(item) for item in chapters]}
        if method == "module.fetch_chapter":
            channel_id = str(args.get("channel_id") or "")
            remote_id = str(args.get("remote_id") or "")
            chapter_id = str(args.get("chapter_id") or "")
            if not channel_id or not remote_id or not chapter_id:
                return False, {
                    "code": -32602,
                    "message": "module.fetch_chapter requires channel_id, remote_id and chapter_id",
                }
            plugin = self._ensure_plugin()
            content = plugin.fetch_chapter_content(
                channel_id,
                remote_id,
                chapter_id,
                use_cache=bool(args.get("use_cache", True)),
            )
            return True, {
                "channel_id": channel_id,
                "remote_id": remote_id,
                "chapter_id": chapter_id,
                "content": str(content or ""),
            }
        return False, {
            "code": -32601,
            "message": f"Method not found: {method}",
        }

    def serve_streams(self, stdin: Any, stdout: Any) -> int:
        def _send(payload: Mapping[str, Any]) -> None:
            stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
            stdout.flush()

        for raw_line in stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, Mapping):
                continue
            method = str(msg.get("method") or "")
            if not method:
                continue
            has_id = "id" in msg and msg["id"] is not None
            msg_id = msg.get("id")
            params = msg.get("params")
            if not has_id:
                try:
                    self.handle_notification(method, params)
                except Exception:  # noqa: BLE001
                    pass
                continue
            try:
                ok, payload = self.handle_request(method, params)
            except Exception as exc:  # noqa: BLE001 - isolate runtime failures per RPC
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {"code": -32000, "message": str(exc) or exc.__class__.__name__},
                    }
                )
                continue
            if ok:
                _send({"jsonrpc": "2.0", "id": msg_id, "result": payload})
                if method == "module.hello":
                    _send({"jsonrpc": "2.0", "method": "host.ready", "params": {}})
                elif method == "module.shutdown":
                    return 0
            else:
                _send({"jsonrpc": "2.0", "id": msg_id, "error": payload})
        self._shutdown_plugin()
        return 0


def launch_standalone(
    *,
    data_dir: Path | str | None = None,
    plugin_factory: Callable[[], Any] | None = None,
    app_factory: Callable[[], Any] | None = None,
    dialog_cls: Any = None,
    exec_fn: Callable[[Any], int] | None = None,
    show_dialog: bool = True,
) -> int:
    """Launch ``OnlineBooksDialog`` in standalone mode (no MiniReader host IPC)."""
    _ensure_repo_on_path()
    resolved_dir = Path(data_dir) if data_dir is not None else _default_data_dir()
    factory = plugin_factory or _import_plugin_factory()

    app: Any = None
    if app_factory is None or dialog_cls is None or exec_fn is None:
        try:
            ui_mod = import_module(
                "minireader.plugins.builtin.online_books.ui.standalone"
            )
        except ImportError:
            ui_mod = import_module("online_books.ui.standalone")
        plugin = factory()
        ctx = _StandaloneContext(resolved_dir)
        plugin.on_load(ctx)
        plugin.on_enable()
        try:
            return int(
                ui_mod.run_standalone_qt(
                    plugin,
                    show_dialog=show_dialog,
                    app_factory=app_factory,
                    dialog_cls=dialog_cls,
                    exec_fn=exec_fn,
                )
            )
        finally:
            try:
                plugin.on_unload()
            except Exception:  # noqa: BLE001
                pass

    app = app_factory()
    plugin = factory()
    ctx = _StandaloneContext(resolved_dir)
    plugin.on_load(ctx)
    plugin.on_enable()
    dialog = dialog_cls(plugin)
    if show_dialog and hasattr(dialog, "show"):
        dialog.show()
    try:
        return int(exec_fn(app))
    finally:
        try:
            shutdown = getattr(dialog, "shutdown", None)
            if callable(shutdown):
                shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            plugin.on_unload()
        except Exception:  # noqa: BLE001
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MiniReader online_books sidecar module")
    parser.add_argument("--host-ipc", choices=("stdio",), default=None)
    parser.add_argument("--data-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.host_ipc == "stdio":
        server = OnlineBooksSidecarServer(data_dir=args.data_dir)
        return server.serve_streams(sys.stdin, sys.stdout)
    return launch_standalone(data_dir=args.data_dir)


if __name__ == "__main__":
    raise SystemExit(main())
