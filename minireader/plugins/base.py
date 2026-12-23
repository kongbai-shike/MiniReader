"""The plugin contract: status constants, UI entry descriptors, context, base.

A plugin is an ordinary Python object (normally a :class:`PluginBase` subclass)
created by the factory named in its manifest ``entry``.  The manager owns the
object and drives this lifecycle::

    load_plugin()    -> factory() -> instance.on_load(ctx)          LOADED
    enable_plugin()  -> instance.on_enable()                        ENABLED
    disable_plugin() -> instance.on_disable()                       DISABLED
    unload_plugin()  -> instance.on_unload()                        DISCOVERED

The plugin never receives the manager, the host window or a Qt object: the only
host surface it is handed is :class:`PluginContext`, whose methods delegate to
callables injected by the manager.  That keeps plugins headless-testable and
makes the host's capabilities a deliberate, documented allow-list.

Pure Python, no Qt imports.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .manifest import is_valid_plugin_id
from .storage import load_plugin_config, plugin_data_dir, save_plugin_config

# ---------------------------------------------------------------------------
# lifecycle status strings (PluginRecord.status uses these exact values)
# ---------------------------------------------------------------------------

#: Manifest found and validated; no code imported yet.
STATUS_DISCOVERED = "discovered"
#: Imported, factory returned the instance, ``on_load`` succeeded; not active.
STATUS_LOADED = "loaded"
#: Active: ``on_enable`` succeeded; entries are published and theme events fire.
STATUS_ENABLED = "enabled"
#: Switched off by the user; the instance stays loaded but inactive.
STATUS_DISABLED = "disabled"
#: A lifecycle step raised.  ``PluginRecord.error`` holds the traceback; the
#: instance is discarded and none of its entries / theme callbacks are active.
STATUS_ERROR = "error"

#: Theme reported by a standalone context when no host callback is injected.
DEFAULT_THEME = "dark"


@dataclass
class PluginEntrySpec:
    """A UI entry a plugin asks the host to show (toolbar button, menu item...).

    ``callback`` is invoked by the host, with whatever arguments the host
    passes, and its return value is passed through.  The manager wraps it so
    that a stale entry (plugin disabled/unloaded) is inert and an exception in
    plugin code is isolated instead of escaping into the UI event loop.

    ``plugin_id`` is filled in by the manager/context so the host can key its
    registry by ``(plugin_id, entry_id)``.
    """

    entry_id: str
    label: str
    tooltip: str = ""
    callback: Callable[..., Any] | None = None
    plugin_id: str = ""


class PluginContext:
    """Controlled host interface handed to a plugin via ``PluginBase.on_load``.

    Every capability is a method; each one delegates to a callable injected by
    the manager (or supplied to this constructor directly in tests):

    ===========================  ===================================================
    method                       host callback it invokes
    ===========================  ===================================================
    ``get_data_dir()``           ``get_data_dir_fn() -> Path``
    ``load_config()``            ``load_config_fn() -> dict``
    ``save_config(data)``        ``save_config_fn(data) -> (ok, message)``
    ``register_entry(...)``      ``register_entry_fn(PluginEntrySpec)``
    ``unregister_entries()``     ``unregister_entries_fn()``
    ``open_book(book)``          ``open_book_fn(book)``
    ``show_message(...)``        ``show_message_fn(title, message, level)``
    ``current_theme()``          ``current_theme_fn() -> str``
    ``on_theme_changed(cb)``     ``on_theme_changed_fn(cb)``
    ``refresh_book(book)``       ``refresh_book_fn(book)``
    ``host_window()``            ``host_window_fn() -> Any | None``
    ===========================  ===================================================

    Without injected callbacks the context still works standalone: data and
    config live under ``user_data_dir()/plugin_data/<id>``, registered entries
    are kept on the context (see :attr:`entries`), and host-only calls
    (``open_book``, ``show_message``) are harmless no-ops.
    """

    def __init__(
        self,
        plugin_id: str,
        *,
        get_data_dir_fn: Callable[[], Path] | None = None,
        load_config_fn: Callable[[], dict] | None = None,
        save_config_fn: Callable[[dict], tuple[bool, str]] | None = None,
        register_entry_fn: Callable[[PluginEntrySpec], None] | None = None,
        unregister_entries_fn: Callable[[], None] | None = None,
        open_book_fn: Callable[[Any], None] | None = None,
        show_message_fn: Callable[[str, str, str], None] | None = None,
        current_theme_fn: Callable[[], str] | None = None,
        on_theme_changed_fn: Callable[[Callable[..., Any]], None] | None = None,
        refresh_book_fn: Callable[[Any], None] | None = None,
        host_window_fn: Callable[[], Any] | None = None,
    ) -> None:
        if not is_valid_plugin_id(plugin_id):
            raise ValueError(
                f"invalid plugin id {plugin_id!r}: must match [a-zA-Z0-9_-]+"
            )
        self.plugin_id = plugin_id
        self._get_data_dir_fn = get_data_dir_fn
        self._load_config_fn = load_config_fn
        self._save_config_fn = save_config_fn
        self._register_entry_fn = register_entry_fn
        self._unregister_entries_fn = unregister_entries_fn
        self._open_book_fn = open_book_fn
        self._show_message_fn = show_message_fn
        self._current_theme_fn = current_theme_fn
        self._on_theme_changed_fn = on_theme_changed_fn
        self._refresh_book_fn = refresh_book_fn
        self._host_window_fn = host_window_fn
        # Standalone-context storage (unused when a host callback is injected).
        self._entries: dict[str, PluginEntrySpec] = {}
        self._theme_callbacks: list[Callable[..., Any]] = []

    # -- own data / configuration ----------------------------------------
    def get_data_dir(self) -> Path:
        """This plugin's private data directory (created if missing).

        ``user_data_dir()/plugin_data/<plugin_id>``.  Plugins may create files
        and sub-directories here; the host never touches its content.
        """
        if self._get_data_dir_fn is not None:
            path = Path(self._get_data_dir_fn())
        else:
            path = plugin_data_dir(self.plugin_id)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def load_config(self) -> dict:
        """This plugin's saved config, or ``{}`` if absent/corrupt."""
        if self._load_config_fn is not None:
            data = self._load_config_fn()
        else:
            data = load_plugin_config(self.plugin_id)
        return data if isinstance(data, dict) else {}

    def save_config(self, data: dict) -> tuple[bool, str]:
        """Atomically save *data* (a dict) as this plugin's config.

        Returns ``(ok, message)``; never raises for bad data or disk errors, so
        a plugin can check the result or just ignore it.  A non-serialisable
        value or a non-dict produces ``(False, reason)``.
        """
        if self._save_config_fn is not None:
            try:
                result = self._save_config_fn(data)
            except Exception as exc:  # a misbehaving injected callback
                return False, f"{type(exc).__name__}: {exc}"
        else:
            result = save_plugin_config(self.plugin_id, data)
        try:
            ok, message = result  # type: ignore[misc]
        except (TypeError, ValueError):
            return False, f"save_config callback returned an invalid result: {result!r}"
        return bool(ok), str(message or "")

    # -- UI entries -------------------------------------------------------
    def register_entry(
        self,
        entry_id: str,
        label: str,
        tooltip: str = "",
        callback: Callable[..., Any] | None = None,
    ) -> None:
        """Register (or replace) a UI entry for this plugin.

        *entry_id* is unique within the plugin; *label* is what the host shows;
        *tooltip* is optional helper text; *callback* is invoked by the host
        when the entry is activated.  Invalid arguments raise ``ValueError`` /
        ``TypeError`` (during ``on_load`` / ``on_enable`` the manager catches
        that and marks the plugin ``error``).

        With a manager, entries registered in ``on_load`` or ``on_enable`` are
        published to the host when the plugin is ENABLED; disabling takes them
        off the host but remembers the declarations so re-enabling brings them
        back.  ``unload`` discards them.
        """
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise ValueError("entry_id must be a non-empty string")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("label must be a non-empty string")
        if tooltip is None:
            tooltip = ""
        if not isinstance(tooltip, str):
            raise TypeError(f"tooltip must be a string, got {type(tooltip).__name__}")
        if not callable(callback):
            raise TypeError("callback must be callable")
        spec = PluginEntrySpec(
            entry_id=entry_id,
            label=label,
            tooltip=tooltip,
            callback=callback,
            plugin_id=self.plugin_id,
        )
        if self._register_entry_fn is not None:
            self._register_entry_fn(spec)
        else:
            self._entries[spec.entry_id] = spec

    def unregister_entries(self) -> None:
        """Remove every UI entry this plugin registered."""
        if self._unregister_entries_fn is not None:
            self._unregister_entries_fn()
        else:
            self._entries.clear()

    @property
    def entries(self) -> list[PluginEntrySpec]:
        """Entries held by a standalone context.

        With a manager this list stays empty (the manager is the registry);
        use ``PluginManager.get_entries(plugin_id)`` there.
        """
        return list(self._entries.values())

    # -- host capabilities ------------------------------------------------
    def open_book(self, book: Any) -> None:
        """Ask the host to open *book* (whatever object the host uses for it).

        Implemented by the host's ``open_book_cb``; a no-op when the host did
        not inject one (e.g. headless tests).
        """
        if self._open_book_fn is not None:
            self._open_book_fn(book)

    def show_message(self, title: str, message: str, level: str = "info") -> None:
        """Ask the host to show a message.  *level* is passed through (the
        conventional values are ``"info"``, ``"warning"``, ``"error"``)."""
        if self._show_message_fn is not None:
            self._show_message_fn(title, message, level)

    def refresh_book(self, book: Any) -> None:
        """Ask the host to redraw *book* if it is still the open one.

        Online/async books call this after a chapter body or table of contents
        arrives.  The host normally checks identity, keeps the reading
        position and refreshes the TOC; a no-op when no host is attached.
        """
        if self._refresh_book_fn is not None:
            self._refresh_book_fn(book)

    def host_window(self) -> Any:
        """Return the host window object when one is attached, else ``None``.

        For UI-only plugins that need to parent dialogs to the reader window
        so they inherit boss-key/stealth hiding.  The plugin package itself
        still imports no Qt binding; the returned object is opaque to the core.
        """
        if self._host_window_fn is None:
            return None
        return self._host_window_fn()

    # -- theme ------------------------------------------------------------
    def current_theme(self) -> str:
        """The host's current theme name (``"dark"`` if none was injected)."""
        if self._current_theme_fn is not None:
            value = self._current_theme_fn()
            if value is not None:
                return str(value)
        return DEFAULT_THEME

    def on_theme_changed(self, callback: Callable[..., Any]) -> None:
        """Subscribe *callback* to theme changes.

        The callback is invoked as ``callback(new_theme)`` with a string such
        as ``"dark"`` or ``"light"``.  The manager keeps subscriptions per
        plugin: they only fire while the plugin is ENABLED, survive a
        disable/enable cycle, and are dropped for good on unload (or error).
        Re-subscribing the same callable is a no-op.
        """
        if not callable(callback):
            raise TypeError("theme callback must be callable")
        if self._on_theme_changed_fn is not None:
            self._on_theme_changed_fn(callback)
        elif callback not in self._theme_callbacks:
            self._theme_callbacks.append(callback)


class PluginBase:
    """Ordinary (non-ABC) base class for MiniReader plugins.

    Subclasses override the hooks they care about.  All hooks are optional
    except ``on_load``, which the manager requires to be callable:

    * ``on_load(ctx)`` - called once after the factory returns the instance;
      save ``ctx`` and do cheap setup.  If you override it, call
      ``super().on_load(ctx)`` so :attr:`context` / :meth:`get_status` keep
      working.
    * ``on_enable()`` - the plugin becomes active.  Register entries/theme
      subscriptions here or in ``on_load``.
    * ``on_disable()`` - the plugin is being switched off.  Release whatever
      ``on_enable`` acquired; the manager removes UI entries and stops theme
      callbacks automatically afterwards.
    * ``on_unload()`` - final cleanup before the instance and its modules are
      dropped.  Also called (best effort) when a failed ``on_enable`` is rolled
      back.
    * ``get_status()`` - a small JSON-friendly dict for the host to display.
      Subclasses may extend/override it; exceptions are the plugin's own
      problem (the manager does not call it during its lifecycle).

    Hooks must not raise; if they do the manager catches it, records the
    traceback on the plugin record, sets the status to ``error`` and discards
    the instance instead of letting the failure reach the host.
    """

    def __init__(self) -> None:
        self._context: PluginContext | None = None

    @property
    def context(self) -> PluginContext | None:
        """The context passed to ``on_load`` (``None`` before loading/unloaded)."""
        return getattr(self, "_context", None)

    def on_load(self, ctx: PluginContext) -> None:
        """Remember the host context.  Override and call ``super()`` as needed."""
        self._context = ctx

    def on_enable(self) -> None:
        """Called when the plugin becomes active.  No-op by default."""

    def on_disable(self) -> None:
        """Called when the plugin is switched off.  No-op by default."""

    def on_unload(self) -> None:
        """Called once before the instance is dropped.  No-op by default."""

    def get_status(self) -> dict:
        """Default status: which plugin this is and whether it holds a context."""
        ctx = self.context
        return {
            "plugin_id": ctx.plugin_id if ctx is not None else "",
            "loaded": ctx is not None,
        }
