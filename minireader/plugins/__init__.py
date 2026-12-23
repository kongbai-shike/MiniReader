"""MiniReader plugin system - pure Python core (no Qt imports anywhere here).

Typical host use::

    from minireader.plugins import PluginManager

    manager = PluginManager(open_book_cb=window.open_book,
                            register_entry_cb=ui.add_entry,
                            unregister_entry_cb=ui.remove_entry,
                            current_theme_cb=lambda: settings.theme)
    manager.discover()
    manager.enable_all_saved()      # replays plugins_state.json
    manager.notify_theme_changed(settings.theme)

The pieces:

* :mod:`minireader.plugins.manifest` - ``plugin.json`` parsing/validation and
  SemVer compatibility (``PluginManifest``, ``load_manifest``, ``is_compatible``).
* :mod:`minireader.plugins.base` - ``PluginBase``, ``PluginContext``,
  ``PluginEntrySpec`` and the ``STATUS_*`` constants.
* :mod:`minireader.plugins.storage` - per-plugin data/config and the
  enable/disable state file, all under ``user_data_dir()`` and separate from
  the host's own JSON files.
* :mod:`minireader.plugins.manager` - ``PluginRecord`` and ``PluginManager``:
  discovery, dynamic import isolation, lifecycle, error isolation.

Tests: ``py -3.12 -m unittest tests.test_plugins_core -v`` (headless, no Qt).
"""

from __future__ import annotations

from .base import (
    DEFAULT_THEME,
    PluginBase,
    PluginContext,
    PluginEntrySpec,
    STATUS_DISABLED,
    STATUS_DISCOVERED,
    STATUS_ENABLED,
    STATUS_ERROR,
    STATUS_LOADED,
)
from .manager import DEFAULT_BUILTIN_DIR, PluginManager, PluginRecord
from .manifest import (
    MANIFEST_FILE_NAME,
    PluginManifest,
    PluginManifestError,
    is_compatible,
    is_valid_plugin_id,
    load_manifest,
)
from .storage import (
    CONFIG_FILE_NAME,
    STATE_FILE_NAME,
    PluginStateStore,
    load_plugin_config,
    plugin_config_path,
    plugin_data_dir,
    save_plugin_config,
    user_plugins_dir,
)

__all__ = [
    # manifest
    "MANIFEST_FILE_NAME",
    "PluginManifest",
    "PluginManifestError",
    "is_compatible",
    "is_valid_plugin_id",
    "load_manifest",
    # base
    "DEFAULT_THEME",
    "PluginBase",
    "PluginContext",
    "PluginEntrySpec",
    "STATUS_DISABLED",
    "STATUS_DISCOVERED",
    "STATUS_ENABLED",
    "STATUS_ERROR",
    "STATUS_LOADED",
    # storage
    "CONFIG_FILE_NAME",
    "STATE_FILE_NAME",
    "PluginStateStore",
    "load_plugin_config",
    "plugin_config_path",
    "plugin_data_dir",
    "save_plugin_config",
    "user_plugins_dir",
    # manager
    "DEFAULT_BUILTIN_DIR",
    "PluginManager",
    "PluginRecord",
]
