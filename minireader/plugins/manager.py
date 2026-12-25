"""Plugin discovery, lifecycle and failure isolation.

Public surface
--------------

``PluginRecord``
    One row per plugin: manifest, source ("builtin" | "user"), directory, runtime
    status, last error, instance and the runtime ``enabled`` flag.

``PluginManager``
    Scans the builtin and user plugin directories, imports a plugin's entry
    module from its own directory, and drives the lifecycle::

        manager.discover()          # scan + validate manifests -> list[PluginRecord]
        manager.enable_all_saved()  # discover, then enable what plugins_state.json remembers
        manager.load_plugin(id)     # import + factory + on_load        -> LOADED
        manager.enable_plugin(id)   # (loads if needed) + on_enable     -> ENABLED
        manager.disable_plugin(id)  # on_disable, entries taken down    -> DISABLED
        manager.unload_plugin(id)   # on_unload, instance/modules drop  -> DISCOVERED

Every method returns the plugin's record.  A missing plugin id is a caller bug
and raises ``KeyError``; anything a plugin itself does wrong (bad import,
raising hook, non-callable entry, ...) never escapes: the exception is caught,
its traceback is stored in ``record.error``, the status becomes ``error`` and
the plugin's registrations are removed.  Other plugins and the host continue.

Dynamic import isolation
------------------------
``record.manifest.entry`` is ``"module:callable"``.  The module file is looked
up beneath the plugin directory only and executed with
``importlib.util.spec_from_file_location`` under a private synthetic package
name (``_minireader_plugin_<id>_<random>``), never as a plain top-level module.
Consequences:

* two plugins may both ship ``plugin.py`` / ``helper.py`` without colliding;
* relative imports inside the plugin package work (``from .helper import x``,
  ``from .sub.mod import y``) because the synthetic package's ``__path__`` is
  the plugin directory;
* absolute imports search the normal ``sys.path`` only - a plugin directory is
  never added to it, so one plugin cannot accidentally import another's files;
* unload / error removes every module under the synthetic namespace from
  ``sys.modules`` so a later load executes the files afresh.

For bundled plugins whose canonical ``minireader.plugins.builtin.<id>``
package is not already loaded, the manager also registers that public alias
for the synthetic modules.  Lazy UI imports using the canonical absolute
path therefore reuse the same classes/modules instead of executing the
package a second time.  The alias is removed together with the runtime.

Entry / theme registrations
---------------------------
The manager keeps the declarations a plugin makes through ``PluginContext``.
While the plugin is ENABLED they are "published" to the host via the injected
``register_entry_cb(spec)`` / ``unregister_entry_cb(spec)`` callbacks and
``notify_theme_changed``; disabling unpublishes entries and stops theme
callbacks but remembers the declarations so enabling again restores them;
unloading forgets them.  ``get_entries()`` lets a polling host read the active
entries without callbacks.

Pure Python, no Qt imports.
"""

from __future__ import annotations

import functools
import importlib
import importlib.machinery
import importlib.util
import logging
import shutil
import sys
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import __version__ as _MINIREADER_VERSION
from ..app_paths import is_frozen, resource_path, user_data_dir
from .base import (
    PluginContext,
    PluginEntrySpec,
    STATUS_DISABLED,
    STATUS_DISCOVERED,
    STATUS_ENABLED,
    STATUS_ERROR,
    STATUS_LOADED,
)
from .manifest import (
    PluginManifest,
    PluginManifestError,
    is_compatible,
    load_manifest,
)
from .storage import (
    PluginStateStore,
    load_plugin_config,
    plugin_data_dir,
    save_plugin_config,
)

logger = logging.getLogger(__name__)

#: Default builtin plugin root: ``minireader/plugins/builtin/``.  It may not
#: exist (no builtin plugins shipped yet) - discovery just finds nothing.
DEFAULT_BUILTIN_DIR = Path(__file__).resolve().parent / "builtin"


def default_builtin_dir() -> Path:
    """Where bundled plugins live for this run (source checkout or frozen build)."""
    if is_frozen():
        return Path(resource_path("minireader/plugins/builtin"))
    return DEFAULT_BUILTIN_DIR


@dataclass
class PluginRecord:
    """One discovered plugin and its runtime state.

    ``manifest`` is the validated manifest, ``source`` is ``"builtin"`` or
    ``"user"``, ``path`` is the plugin directory.  ``status`` is one of the
    ``STATUS_*`` strings from :mod:`minireader.plugins.base`.

    ``enabled`` is the *runtime* flag (True only while status is ENABLED);
    the persisted user preference lives in the state store and is what
    ``enable_all_saved()`` replays on the next launch.  ``error`` is empty on
    success or a ``[stage] traceback`` string after a failure.  ``context`` is
    the :class:`PluginContext` handed to the instance while it is loaded.
    """

    manifest: PluginManifest
    source: str = "builtin"
    path: Path = field(default_factory=Path)
    status: str = STATUS_DISCOVERED
    error: str = ""
    instance: Any | None = None
    enabled: bool = False
    context: PluginContext | None = None

    @property
    def plugin_id(self) -> str:
        """The manifest id (shortcut for ``record.manifest.id``)."""
        return self.manifest.id


class PluginManager:
    """Owns plugin discovery, lifecycle and the host-side registries.

    Parameters
    ----------
    builtin_dir, user_dir:
        Roots scanned by :meth:`discover`; each plugin lives in a direct
        sub-directory containing ``plugin.json``.  Defaults:
        ``minireader/plugins/builtin`` and ``<data root>/plugins``.
    app_version:
        Version checked against ``manifest.min_app_version``; defaults to
        ``minireader.__version__``.
    state_store:
        :class:`PluginStateStore` used for enable/disable persistence.  When
        omitted, one is created at ``<data root>/plugins_state.json``.
    data_root:
        Optional override for the data root.  By default it is the parent
        directory of the state store's file (so injecting a state store in a
        temp dir is enough to keep *all* plugin files there).  Per-plugin
        config/data live in ``<data_root>/plugin_data/<plugin id>/``.
    theme:
        Initial theme name reported when no ``current_theme_cb`` is given.
    open_book_cb(book), show_message_cb(title, message, level),
    current_theme_cb():
        Host capabilities exposed to plugins through :class:`PluginContext`.
        All optional; without them the matching context methods are no-ops /
        default to the ``theme`` above.
    register_entry_cb(spec), unregister_entry_cb(spec):
        Optional host notifications when a plugin entry becomes active /
        inactive.  ``spec`` is a :class:`PluginEntrySpec` (its ``callback`` is
        already exception-isolated and inert unless the plugin is enabled).
        Failures in these callbacks are host errors: they are logged/warned
        about, never blamed on the plugin.

    Attributes
    ----------
    records:
        ``dict[str, PluginRecord]`` keyed by manifest id (discovery order).
    warnings:
        Human-readable messages from the last scan / host-callback failures.
        Conflict and invalid-directory warnings are also logged.
    """

    def __init__(
        self,
        builtin_dir: Path | str | None = None,
        user_dir: Path | str | None = None,
        app_version: str | None = None,
        state_store: PluginStateStore | None = None,
        *,
        data_root: Path | str | None = None,
        theme: str = "dark",
        open_book_cb: Callable[[Any], Any] | None = None,
        register_entry_cb: Callable[[PluginEntrySpec], Any] | None = None,
        unregister_entry_cb: Callable[[PluginEntrySpec], Any] | None = None,
        show_message_cb: Callable[[str, str, str], Any] | None = None,
        current_theme_cb: Callable[[], str] | None = None,
        refresh_book_cb: Callable[[Any], Any] | None = None,
        host_window_cb: Callable[[], Any] | None = None,
    ) -> None:
        #: Discovered plugins, keyed by manifest id.
        self.records: dict[str, PluginRecord] = {}
        #: Scan warnings / non-fatal host-callback failures.
        self.warnings: list[str] = []

        if state_store is None:
            if data_root is not None:
                state_store = PluginStateStore(Path(data_root) / "plugins_state.json")
            else:
                state_store = PluginStateStore()
        self.state_store = state_store
        if data_root is not None:
            self.data_root = Path(data_root)
        else:
            base = getattr(state_store, "base_dir", None)
            self.data_root = Path(base) if base is not None else user_data_dir()
        self.builtin_dir = Path(builtin_dir) if builtin_dir else default_builtin_dir()
        self.user_dir = Path(user_dir) if user_dir else self.data_root / "plugins"
        self.app_version = app_version if app_version is not None else _MINIREADER_VERSION

        self.open_book_cb = open_book_cb
        self.register_entry_cb = register_entry_cb
        self.unregister_entry_cb = unregister_entry_cb
        self.show_message_cb = show_message_cb
        self.current_theme_cb = current_theme_cb
        self.refresh_book_cb = refresh_book_cb
        self.host_window_cb = host_window_cb

        self._theme = theme or "dark"
        # Declared entries per plugin: {plugin_id: {entry_id: host-facing spec}}
        self._entries: dict[str, dict[str, PluginEntrySpec]] = {}
        # Which of those declarations are currently published to the host.
        self._published: dict[str, set[str]] = {}
        # Declared theme subscriptions per plugin (kept across disable/enable).
        self._theme_callbacks: dict[str, list[Callable[..., Any]]] = {}
        # Synthetic module namespace used by each loaded plugin.
        self._namespaces: dict[str, str] = {}
        # Builtin plugins may also be addressed by their canonical package
        # name (for example when their lazily imported UI calls
        # ``import_module("minireader.plugins.builtin.<id>.ui...")``).  When
        # that name was free at load time we alias it to the same modules.
        self._canonical_aliases: dict[str, str] = {}

    # ------------------------------------------------------------------
    # small helpers
    # ------------------------------------------------------------------
    def _warn(self, message: str) -> None:
        self.warnings.append(message)
        logger.warning(message)

    def _host_call(self, callback: Callable[..., Any] | None, *args: Any) -> Any:
        """Invoke a *host-supplied* callback; host failures never crash us."""
        if callback is None:
            return None
        try:
            return callback(*args)
        except Exception as exc:
            self._warn(
                f"host callback {getattr(callback, '__name__', callback)!r} failed: "
                f"{type(exc).__name__}: {exc}"
            )
            return None

    def get_record(self, plugin_id: str) -> PluginRecord | None:
        """The record for *plugin_id*, or ``None`` if it was never discovered."""
        return self.records.get(plugin_id)

    def _require(self, plugin_id: str) -> PluginRecord:
        record = self.records.get(plugin_id)
        if record is None:
            raise KeyError(f"unknown plugin id: {plugin_id!r}")
        return record

    def _mark_error(self, record: PluginRecord, stage: str, tb: str) -> None:
        record.status = STATUS_ERROR
        record.enabled = False
        record.error = f"[{stage}] {tb.strip()}"
        logger.error(
            "plugin %r failed during %s:\n%s", record.manifest.id, stage, tb
        )

    def _mark_error_message(self, record: PluginRecord, stage: str, message: str) -> None:
        record.status = STATUS_ERROR
        record.enabled = False
        record.error = f"[{stage}] {message}"
        logger.error("plugin %r failed during %s: %s", record.manifest.id, stage, message)

    def _persist_enabled(self, plugin_id: str, enabled: bool) -> bool:
        """Best-effort persistence; a failure is a warning, not a lifecycle error."""
        try:
            ok, message = self.state_store.set_enabled(plugin_id, enabled)
        except Exception as exc:  # a custom / duck-typed store may raise
            ok, message = False, f"{type(exc).__name__}: {exc}"
        if not ok:
            self._warn(f"cannot persist enabled state for plugin {plugin_id!r}: {message}")
            return False
        return True

    # ------------------------------------------------------------------
    # module namespace / dynamic import
    # ------------------------------------------------------------------
    @staticmethod
    def _purge_namespace(namespace: str | None) -> None:
        if not namespace:
            return
        prefix = namespace + "."
        for name in [n for n in sys.modules if n == namespace or n.startswith(prefix)]:
            sys.modules.pop(name, None)

    @staticmethod
    def _purge_canonical_alias(canonical: str | None) -> None:
        """Remove aliases installed for a running builtin plugin, if any."""
        if not canonical:
            return
        prefix = canonical + "."
        removed = [
            (name, module)
            for name, module in list(sys.modules.items())
            if name == canonical or name.startswith(prefix)
        ]
        for name, _module in removed:
            sys.modules.pop(name, None)
        if not removed:
            return
        parent_name, _, child = canonical.rpartition(".")
        parent = sys.modules.get(parent_name)
        if parent is not None and getattr(parent, child, None) is removed[0][1]:
            try:
                delattr(parent, child)
            except AttributeError:
                pass

    def _forget(self, record: PluginRecord) -> None:
        """Drop runtime state for a record that disappeared from disk."""
        if record.instance is not None:
            try:
                hook = getattr(record.instance, "on_unload", None)
                if callable(hook):
                    hook()
            except BaseException:
                logger.warning(
                    "plugin %r raised in on_unload after its directory disappeared:\n%s",
                    record.manifest.id,
                    traceback.format_exc(),
                )
        self._discard_runtime(record)

    @staticmethod
    def _clear_bytecode_cache(plugin_dir: Path) -> None:
        """Drop ``__pycache__`` directories inside a plugin before importing it.

        A stale ``.pyc`` (same source size and mtime, e.g. a quick edit or a
        copied plugin directory) would otherwise hide the updated source after
        an unload/reload.  Plugin code is always compiled afresh from its
        current source; failures to clean (read-only dir) are ignored.
        """
        try:
            cache_dirs = [p for p in plugin_dir.rglob("__pycache__") if p.is_dir()]
        except OSError:
            cache_dirs = []
        for cache_dir in cache_dirs:
            try:
                shutil.rmtree(cache_dir)
            except OSError:
                pass

    def _instantiate(self, record: PluginRecord) -> Any:
        """Import ``entry`` from *record.path* only and call the factory.

        Raises on every failure; :meth:`load_plugin` is the catching layer.
        """
        manifest = record.manifest
        plugin_dir = Path(record.path).resolve()
        self._clear_bytecode_cache(plugin_dir)
        module_name, _, attr_path = manifest.entry.partition(":")
        namespace = (
            "_minireader_plugin_"
            + manifest.id.replace("-", "_")
            + "_"
            + uuid.uuid4().hex[:12]
        )
        self._namespaces[manifest.id] = namespace

        # A synthetic package whose __path__ is exactly the plugin directory.
        root_spec = importlib.machinery.ModuleSpec(namespace, loader=None, is_package=True)
        root_spec.submodule_search_locations = [str(plugin_dir)]
        root_module = importlib.util.module_from_spec(root_spec)
        root_module.__path__ = [str(plugin_dir)]
        sys.modules[namespace] = root_module

        # "pkg.mod:create": make the parent packages available first (only from
        # inside the plugin directory, through the synthetic namespace).
        parent_name = module_name.rpartition(".")[0]
        if parent_name:
            importlib.import_module(f"{namespace}.{parent_name}")

        base = plugin_dir.joinpath(*module_name.split("."))
        init_file = base / "__init__.py"
        py_file = base.parent / (base.name + ".py")
        package = False
        if init_file.is_file():
            module_file = init_file
            package = True
        elif py_file.is_file():
            module_file = py_file
        else:
            raise ImportError(
                f"entry module {module_name!r} was not found in plugin directory {plugin_dir}"
            )
        resolved_file = module_file.resolve()
        try:
            resolved_file.relative_to(plugin_dir)
        except ValueError:
            raise ImportError(
                f"entry module {module_name!r} resolves outside the plugin directory {plugin_dir}"
            ) from None

        full_name = f"{namespace}.{module_name}"
        spec = importlib.util.spec_from_file_location(
            full_name,
            str(resolved_file),
            submodule_search_locations=[str(resolved_file.parent)] if package else None,
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot build an import spec for {resolved_file}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(full_name, None)
            raise

        target: Any = module
        for part in attr_path.split("."):
            target = getattr(target, part)
        if not callable(target):
            raise TypeError(f"entry point {manifest.entry!r} is not callable")
        instance = target()
        if instance is None or not callable(getattr(instance, "on_load", None)):
            raise TypeError(
                f"entry point {manifest.entry!r} must return a plugin object with a "
                "callable on_load(ctx) method"
            )
        self._install_canonical_aliases(record, namespace, plugin_dir)
        return instance

    @staticmethod
    def _canonical_package_name(record: PluginRecord, plugin_dir: Path) -> str | None:
        """Canonical import name of a bundled plugin, when this is the real tree."""
        if record.source != "builtin":
            return None
        builtin_root = (Path(__file__).resolve().parent / "builtin").resolve()
        try:
            relative = plugin_dir.resolve().relative_to(builtin_root)
        except ValueError:
            return None
        name = relative.name
        if len(relative.parts) != 1 or name != record.manifest.id or not name.isidentifier():
            return None
        return f"{__package__}.builtin.{name}"

    def _install_canonical_aliases(
        self, record: PluginRecord, namespace: str, plugin_dir: Path
    ) -> None:
        """Let canonical absolute imports reuse this plugin's loaded modules.

        Bundled plugins are still executed under a private synthetic package
        for lifecycle isolation.  Their lazy UI modules, however, import each
        other by the canonical package path.  Without this alias Python would
        execute every model/helper twice (once under each package name) and
        classes such as ``OnlineBookMeta`` would have two incompatible
        identities.  Only an entirely free canonical package is claimed; if
        the host already imported it normally we never overwrite that copy.
        """
        canonical = self._canonical_package_name(record, plugin_dir)
        if canonical is None:
            return
        if any(
            name == canonical or name.startswith(canonical + ".")
            for name in sys.modules
        ):
            return
        prefix = namespace + "."
        for name, module in list(sys.modules.items()):
            if name == namespace or name.startswith(prefix):
                sys.modules[canonical + name[len(namespace):]] = module
        self._canonical_aliases[record.manifest.id] = canonical

    # ------------------------------------------------------------------
    # PluginContext wiring
    # ------------------------------------------------------------------
    def _build_context(self, record: PluginRecord) -> PluginContext:
        pid = record.manifest.id
        return PluginContext(
            pid,
            get_data_dir_fn=lambda: plugin_data_dir(pid, base_dir=self.data_root),
            load_config_fn=lambda: load_plugin_config(pid, base_dir=self.data_root),
            save_config_fn=lambda data: save_plugin_config(pid, data, base_dir=self.data_root),
            register_entry_fn=lambda spec: self._on_register_entry(record, spec),
            unregister_entries_fn=lambda: self._on_unregister_entries(record),
            open_book_fn=lambda book: self._host_call(self.open_book_cb, book),
            show_message_fn=lambda title, message, level="info": self._host_call(
                self.show_message_cb, title, message, level
            ),
            current_theme_fn=self.current_theme,
            on_theme_changed_fn=lambda callback: self._on_theme_subscribe(record, callback),
            refresh_book_fn=self.refresh_book,
            host_window_fn=self.host_window,
        )

    def refresh_book(self, book: Any) -> Any:
        """Forward a plugin's "redraw this book" request to the host callback.

        Host failures are isolated like every other host callback: they are
        warned about and return ``None``; no callback means a harmless no-op.
        """
        return self._host_call(self.refresh_book_cb, book)

    def host_window(self) -> Any:
        """Return the host window object supplied via ``host_window_cb`` or None."""
        return self._host_call(self.host_window_cb)

    def _guard_entry_callback(
        self, record: PluginRecord, callback: Callable[..., Any] | None
    ) -> Callable[..., Any]:
        """Wrap a plugin entry callback: inert when inactive, errors isolated."""
        @functools.wraps(callback)  # type: ignore[arg-type]
        def guarded(*args: Any, **kwargs: Any) -> Any:
            # A stale reference held by the host after disable/unload: do nothing.
            if record.status != STATUS_ENABLED or record.instance is None:
                return None
            try:
                return callback(*args, **kwargs)  # type: ignore[misc]
            except BaseException:
                self._abort_active(record, "entry callback", traceback.format_exc())
                return None

        return guarded

    def _on_register_entry(self, record: PluginRecord, spec: PluginEntrySpec) -> None:
        if record.context is None or record.instance is None:
            raise RuntimeError(f"plugin {record.manifest.id!r} is not loaded")
        pid = record.manifest.id
        guarded = PluginEntrySpec(
            entry_id=spec.entry_id,
            label=spec.label,
            tooltip=spec.tooltip,
            callback=self._guard_entry_callback(record, spec.callback),
            plugin_id=pid,
        )
        bucket = self._entries.setdefault(pid, {})
        published_ids = self._published.setdefault(pid, set())
        if spec.entry_id in published_ids:
            old = bucket.get(spec.entry_id)
            if old is not None:
                self._host_call(self.unregister_entry_cb, old)
            published_ids.discard(spec.entry_id)
        bucket[spec.entry_id] = guarded
        if record.status == STATUS_ENABLED:
            self._host_call(self.register_entry_cb, guarded)
            published_ids.add(spec.entry_id)

    def _on_unregister_entries(self, record: PluginRecord) -> None:
        pid = record.manifest.id
        bucket = self._entries.pop(pid, {})
        published_ids = self._published.pop(pid, set())
        for entry_id in sorted(published_ids):
            spec = bucket.get(entry_id)
            if spec is not None:
                self._host_call(self.unregister_entry_cb, spec)

    def _on_theme_subscribe(
        self, record: PluginRecord, callback: Callable[..., Any]
    ) -> None:
        if record.context is None or record.instance is None:
            raise RuntimeError(f"plugin {record.manifest.id!r} is not loaded")
        bucket = self._theme_callbacks.setdefault(record.manifest.id, [])
        if callback not in bucket:
            bucket.append(callback)

    def _publish_all(self, pid: str) -> None:
        bucket = self._entries.get(pid, {})
        published_ids: set[str] = set()
        for spec in bucket.values():
            self._host_call(self.register_entry_cb, spec)
            published_ids.add(spec.entry_id)
        self._published[pid] = published_ids

    def _unpublish_all(self, pid: str) -> None:
        published_ids = self._published.pop(pid, None) or set()
        bucket = self._entries.get(pid, {})
        for entry_id in sorted(published_ids):
            spec = bucket.get(entry_id)
            if spec is not None:
                self._host_call(self.unregister_entry_cb, spec)

    def _deactivate(self, record: PluginRecord) -> None:
        """Take the plugin's entries off the host, keeping declarations."""
        self._unpublish_all(record.manifest.id)
        record.enabled = False

    def _discard_runtime(self, record: PluginRecord) -> None:
        """Forget everything runtime about a plugin (entries, theme, modules)."""
        pid = record.manifest.id
        self._unpublish_all(pid)
        self._entries.pop(pid, None)
        self._theme_callbacks.pop(pid, None)
        namespace = self._namespaces.pop(pid, None)
        canonical = self._canonical_aliases.pop(pid, None)
        self._purge_namespace(namespace)
        self._purge_canonical_alias(canonical)
        record.instance = None
        record.context = None
        record.enabled = False

    def _abort_active(self, record: PluginRecord, stage: str, tb: str) -> None:
        """Roll back an active plugin after a failure and mark it ``error``.

        ``on_unload`` is attempted best-effort so the plugin can release what
        it acquired; whatever it does, registrations and modules are dropped
        and the original failure is what gets recorded.
        """
        instance = record.instance
        if instance is not None:
            try:
                hook = getattr(instance, "on_unload", None)
                if callable(hook):
                    hook()
            except BaseException:
                logger.warning(
                    "plugin %r raised in on_unload while rolling back:\n%s",
                    record.manifest.id,
                    traceback.format_exc(),
                )
        self._discard_runtime(record)
        self._mark_error(record, stage, tb)

    # ------------------------------------------------------------------
    # discovery
    # ------------------------------------------------------------------
    def discover(self) -> list[PluginRecord]:
        """Scan the builtin then user plugin directory; return all records.

        * Each direct sub-directory containing ``plugin.json`` is one plugin.
        * Builtin plugins are scanned first; if the same ``id`` is also found
          in the user directory (or twice in one directory), the first one in
          scan order wins and a warning is recorded - never an exception.
        * A directory whose manifest is invalid is skipped with a warning.
        * Calling ``discover()`` again is safe: known records keep their
          runtime state (instance/status), new plugins are added, and records
          whose directory vanished are unloaded and removed.
        """
        self.warnings = []
        found: dict[str, tuple[PluginManifest, str, Path]] = {}
        scanned: set[str] = set()

        for root, source in ((self.builtin_dir, "builtin"), (self.user_dir, "user")):
            root = Path(root)
            if source == "user":
                try:
                    root.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    self._warn(f"cannot create user plugin directory {root}: {exc}")
            try:
                marker = str(root.resolve())
            except OSError:
                marker = str(root)
            if marker in scanned:
                continue
            scanned.add(marker)
            if not root.is_dir():
                continue
            try:
                children = sorted(root.iterdir(), key=lambda p: p.name.lower())
            except OSError as exc:
                self._warn(f"cannot scan plugin directory {root}: {exc}")
                continue

            for child in children:
                try:
                    if not child.is_dir() or not (child / "plugin.json").is_file():
                        continue
                    manifest = load_manifest(child)
                except PluginManifestError as exc:
                    self._warn(f"skipping invalid plugin directory {child}: {exc}")
                    continue
                except OSError as exc:
                    self._warn(f"skipping unreadable plugin directory {child}: {exc}")
                    continue
                previous = found.get(manifest.id)
                if previous is not None:
                    self._warn(
                        f"duplicate plugin id {manifest.id!r}: keeping {previous[2]} "
                        f"({previous[1]}), ignoring {child} ({source})"
                    )
                    continue
                found[manifest.id] = (manifest, source, child)

        # A plugin whose directory vanished (or became invalid) is forgotten.
        for pid in list(self.records):
            if pid not in found:
                record = self.records.pop(pid)
                self._forget(record)

        ordered: list[PluginRecord] = []
        for pid, (manifest, source, path) in found.items():
            record = self.records.get(pid)
            if record is None:
                record = PluginRecord(manifest=manifest, source=source, path=path)
                self.records[pid] = record
            elif record.instance is None and record.status in (
                STATUS_DISCOVERED,
                STATUS_DISABLED,
            ):
                # Not loaded: pick up manifest edits from disk.
                record.manifest = manifest
                record.source = source
                record.path = path
                if record.status == STATUS_DISCOVERED:
                    record.error = ""
            ordered.append(record)
        return ordered

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def load_plugin(self, plugin_id: str) -> PluginRecord:
        """Import the plugin and run ``on_load(ctx)``.

        Loads only: the status becomes LOADED (unless it was already loaded or
        enabled, in which case nothing happens).  Compatibility with
        ``app_version``, import, the factory, the returned object and
        ``on_load`` are all guarded; on failure the status is ERROR, the
        traceback is in ``record.error`` and ``load_plugin`` still returns the
        record normally.  A later ``load_plugin`` / ``enable_plugin`` retries
        from scratch.
        """
        record = self._require(plugin_id)
        if record.instance is not None and record.status in (
            STATUS_LOADED,
            STATUS_ENABLED,
            STATUS_DISABLED,
        ):
            return record
        # Remnants of a previous failure (normally already empty).
        if record.instance is not None or record.status == STATUS_ERROR:
            self._discard_runtime(record)
            record.status = STATUS_DISCOVERED
            record.error = ""

        manifest = record.manifest
        if not is_compatible(manifest.min_app_version, self.app_version):
            self._discard_runtime(record)
            self._mark_error_message(
                record,
                "compatibility",
                f"plugin requires MiniReader >= {manifest.min_app_version}, "
                f"current version is {self.app_version}",
            )
            return record

        try:
            instance = self._instantiate(record)
        except BaseException:
            tb = traceback.format_exc()
            self._discard_runtime(record)
            self._mark_error(record, "load", tb)
            return record

        context = self._build_context(record)
        record.instance = instance
        record.context = context
        record.enabled = False
        try:
            hook = getattr(instance, "on_load", None)
            if not callable(hook):
                raise TypeError("plugin instance has no callable on_load(ctx)")
            hook(context)
        except BaseException:
            tb = traceback.format_exc()
            self._discard_runtime(record)
            self._mark_error(record, "on_load", tb)
            return record

        record.status = STATUS_LOADED
        record.error = ""
        return record

    def enable_plugin(self, plugin_id: str) -> PluginRecord:
        """Activate a plugin (loading it first when necessary).

        On success: status ENABLED, ``enabled=True``, entries published, and
        ``enabled: true`` persisted.  If loading or ``on_enable`` fails the
        status becomes ERROR, the instance is rolled back / unloaded, and the
        saved preference is left untouched (so a transient failure is retried
        on the next launch and the user's choice is not silently rewritten).
        """
        record = self._require(plugin_id)
        if record.status == STATUS_ENABLED and record.instance is not None:
            record.enabled = True
            return record
        if record.instance is None:
            self.load_plugin(plugin_id)
            if record.status == STATUS_ERROR:
                return record
        instance = record.instance
        if instance is None:  # pragma: no cover - defensive
            self._mark_error_message(record, "on_enable", "plugin could not be loaded")
            return record
        try:
            hook = getattr(instance, "on_enable", None)
            if callable(hook):
                hook()
        except BaseException:
            self._abort_active(record, "on_enable", traceback.format_exc())
            return record

        record.status = STATUS_ENABLED
        record.enabled = True
        record.error = ""
        self._publish_all(plugin_id)
        self._persist_enabled(plugin_id, True)
        return record

    def disable_plugin(self, plugin_id: str) -> PluginRecord:
        """Switch a plugin off, keeping its instance loaded for later.

        Calls ``on_disable`` when the plugin was active, takes its entries off
        the host and stops theme callbacks (declarations are kept for a later
        enable), sets status DISABLED and persists ``enabled: false``.

        If ``on_disable`` raises, the plugin is rolled back (``on_unload``
        attempted, instance/modules/entries dropped), status is ERROR with the
        traceback in ``record.error``, and the saved state is still false.
        Disabling a plugin that is already in ERROR keeps the error visible
        (for diagnostics) and only persists the preference.
        """
        record = self._require(plugin_id)
        if record.status == STATUS_ERROR:
            self._deactivate(record)
            self._persist_enabled(plugin_id, False)
            return record
        if record.status == STATUS_ENABLED and record.instance is not None:
            try:
                hook = getattr(record.instance, "on_disable", None)
                if callable(hook):
                    hook()
            except BaseException:
                self._abort_active(record, "on_disable", traceback.format_exc())
                self._persist_enabled(plugin_id, False)
                return record
        # LOADED / DISABLED / DISCOVERED: nothing active to call on_disable for.
        self._deactivate(record)
        record.enabled = False
        record.status = STATUS_DISABLED
        self._persist_enabled(plugin_id, False)
        return record

    def unload_plugin(self, plugin_id: str) -> PluginRecord:
        """Unload a plugin: ``on_unload``, drop registrations and modules.

        The record stays discovered with status DISCOVERED and no instance; a
        later load re-imports fresh code.  ``on_unload`` is called for any
        loaded instance (LOADED, ENABLED or DISABLED), never for a plugin that
        was never loaded.  ``enabled: false`` is persisted.  If ``on_unload``
        raises, the plugin is still fully discarded and its status is ERROR
        with the traceback recorded.
        """
        record = self._require(plugin_id)
        tb = ""
        if record.instance is not None and record.status in (
            STATUS_LOADED,
            STATUS_ENABLED,
            STATUS_DISABLED,
        ):
            try:
                hook = getattr(record.instance, "on_unload", None)
                if callable(hook):
                    hook()
            except BaseException:
                tb = traceback.format_exc()
        self._discard_runtime(record)
        record.enabled = False
        if tb:
            self._mark_error(record, "on_unload", tb)
        else:
            record.status = STATUS_DISCOVERED
            record.error = ""
        self._persist_enabled(plugin_id, False)
        return record

    def unload_all(self) -> None:
        """Best-effort ``on_unload`` of every loaded plugin without touching saved state.

        Used when the host window really exits: unlike :meth:`unload_plugin`,
        which persists ``enabled: false`` for the user's explicit unload, this
        keeps ``plugins_state.json`` as-is so plugins the user enabled come
        back on the next launch.  Enabled plugins first get ``on_disable`` so
        they can release resources acquired in ``on_enable``; ``on_unload`` is
        still attempted even if ``on_disable`` raised.  Failures are recorded
        on the plugin (ERROR) and logged, never raised; remaining plugins are
        still unloaded.
        """
        for record in list(self.records.values()):
            if record.instance is None:
                continue
            tb = ""
            stage = "on_unload"
            instance = record.instance
            if record.status == STATUS_ENABLED:
                try:
                    hook = getattr(instance, "on_disable", None)
                    if callable(hook):
                        hook()
                except BaseException:
                    tb = traceback.format_exc()
                    stage = "on_disable"
                    logger.error(
                        "plugin %r raised in on_disable during host shutdown:\n%s",
                        record.manifest.id,
                        tb,
                    )
            if not tb and record.status in (STATUS_LOADED, STATUS_ENABLED, STATUS_DISABLED):
                try:
                    hook = getattr(instance, "on_unload", None)
                    if callable(hook):
                        hook()
                except BaseException:
                    tb = traceback.format_exc()
                    stage = "on_unload"
            elif tb:
                try:
                    hook = getattr(instance, "on_unload", None)
                    if callable(hook):
                        hook()
                except BaseException:
                    logger.warning(
                        "plugin %r also raised in on_unload during host shutdown:\n%s",
                        record.manifest.id,
                        traceback.format_exc(),
                    )
            self._discard_runtime(record)
            record.enabled = False
            if tb:
                self._mark_error(record, stage, tb)
            else:
                record.status = STATUS_DISCOVERED
                record.error = ""

    def enable_all_saved(self) -> list[PluginRecord]:
        """Discover, then enable every plugin the state store remembers as on.

        Returns the records that ended up ENABLED.  A plugin that fails stays
        in ERROR while the others are still attempted; saved ids that are not
        installed are skipped; a state file that cannot be read is a warning
        and enables nothing.
        """
        self.discover()
        try:
            saved = set(self.state_store.enabled_ids())
        except Exception as exc:
            self._warn(
                f"cannot read saved plugin state: {type(exc).__name__}: {exc}"
            )
            return []
        enabled_records: list[PluginRecord] = []
        for pid, record in list(self.records.items()):
            if pid not in saved:
                continue
            try:
                result = self.enable_plugin(pid)
            except Exception:  # pragma: no cover - enable_plugin should not raise
                self._discard_runtime(record)
                self._mark_error(record, "enable", traceback.format_exc())
                continue
            if result.status == STATUS_ENABLED:
                enabled_records.append(result)
        return enabled_records

    # ------------------------------------------------------------------
    # theme / entries convenience
    # ------------------------------------------------------------------
    def current_theme(self) -> str:
        """The theme name reported to plugins (host callback, else cached)."""
        if self.current_theme_cb is not None:
            try:
                value = self.current_theme_cb()
                if isinstance(value, str) and value:
                    return value
            except Exception as exc:
                self._warn(
                    f"current_theme_cb failed: {type(exc).__name__}: {exc}"
                )
        return self._theme

    def notify_theme_changed(self, theme: str | None = None) -> None:
        """Tell enabled plugins about a theme change.

        *theme* is the new theme name; omit it to re-read ``current_theme()``
        (useful when the host exposes ``current_theme_cb``).  Each enabled
        plugin's subscribed callbacks are called as ``callback(theme)``.  A
        callback that raises is isolated: that plugin is rolled back to ERROR
        (with its traceback on the record) and the remaining callbacks and
        plugins still receive the notification.
        """
        if theme is not None:
            self._theme = str(theme)
            value = self._theme
        else:
            value = self.current_theme()
        for pid, record in list(self.records.items()):
            if record.status != STATUS_ENABLED or record.instance is None:
                continue
            for callback in list(self._theme_callbacks.get(pid, ())):
                if record.status != STATUS_ENABLED:
                    break
                try:
                    callback(value)
                except BaseException:
                    self._abort_active(record, "theme callback", traceback.format_exc())
                    break

    def set_theme(self, theme: str) -> None:
        """Update the cached theme name and notify enabled plugins."""
        self._theme = str(theme)
        self.notify_theme_changed(self._theme)

    def get_entries(self, plugin_id: str | None = None) -> list[PluginEntrySpec]:
        """Entries currently published to the host (active plugins only).

        With *plugin_id*, only that plugin's entries.  Handy for a host that
        prefers polling to ``register_entry_cb``; order is registration order.
        """
        def published_for(pid: str) -> list[PluginEntrySpec]:
            bucket = self._entries.get(pid, {})
            published_ids = self._published.get(pid, set())
            return [spec for eid, spec in bucket.items() if eid in published_ids]

        if plugin_id is not None:
            return published_for(plugin_id)
        result: list[PluginEntrySpec] = []
        for pid in self._entries:
            result.extend(published_for(pid))
        return result
