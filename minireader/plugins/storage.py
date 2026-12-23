"""Plugin persistence - kept completely apart from the host's own files.

Layout under ``user_data_dir()``::

    plugins_state.json                 # {"version": 1, "plugins": {id: {"enabled": bool}}}
    plugins/<plugin-dir>/plugin.json   # user-installed plugins (read by the manager)
    plugin_data/<plugin-id>/           # per-plugin private data directory
    plugin_data/<plugin-id>/config.json

Nothing here reads or writes the host's ``settings.json``, ``library.json`` or
``progress.json``: plugin state must survive on its own and a corrupt plugin
file must never cost the user their reader settings.  Every write is atomic
(temp file in the same directory + ``os.replace``) and every read tolerates a
missing / corrupt / hand-edited file by falling back to defaults.

Pure Python, no Qt.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from ..app_paths import user_data_dir
from .manifest import is_valid_plugin_id

logger = logging.getLogger(__name__)

#: File name of the plugin enable/disable state, directly under user_data_dir().
STATE_FILE_NAME = "plugins_state.json"

#: Per-plugin configuration file name, inside the plugin's own data directory.
CONFIG_FILE_NAME = "config.json"

#: Version of the plugins_state.json schema written by this module.
STATE_VERSION = 1


def _require_plugin_id(plugin_id: object) -> str:
    """Validate a plugin id before it is ever joined onto a filesystem path."""
    if not is_valid_plugin_id(plugin_id):
        raise ValueError(
            f"invalid plugin id {plugin_id!r}: must be a non-empty string matching "
            "[a-zA-Z0-9_-]+"
        )
    assert isinstance(plugin_id, str)
    return plugin_id


def _root(base_dir: Path | str | None) -> Path:
    """The user data directory (or an explicit override used by tests)."""
    return Path(base_dir) if base_dir is not None else user_data_dir()


def user_plugins_dir(*, base_dir: Path | str | None = None) -> Path:
    """``user_data_dir() / "plugins"`` - where user-installed plugins live.

    Created on demand (like the host's own writable directories).  ``base_dir``
    is an optional override for tests and for callers that already resolved a
    temporary data root; production code calls it with no arguments.
    """
    path = _root(base_dir) / "plugins"
    path.mkdir(parents=True, exist_ok=True)
    return path


def plugin_data_dir(plugin_id: str, *, base_dir: Path | str | None = None) -> Path:
    """Return (creating it if necessary) ``<data>/plugin_data/<plugin_id>``.

    ``plugin_id`` is validated twice: it must match ``[a-zA-Z0-9_-]+`` and the
    resolved candidate path must still have the resolved ``plugin_data`` root
    as its direct parent.  Anything that looks like a path traversal - ``..``,
    a slash, a drive letter, an absolute path - raises :class:`ValueError`
    before any directory is created.
    """
    _require_plugin_id(plugin_id)
    root = _root(base_dir) / "plugin_data"
    candidate = root / plugin_id
    try:
        resolved_root = root.resolve()
        resolved_candidate = candidate.resolve()
    except OSError as exc:  # pragma: no cover - exotic filesystems
        raise ValueError(f"cannot resolve plugin data directory for {plugin_id!r}: {exc}") from exc
    if resolved_candidate.parent != resolved_root:
        raise ValueError(
            f"plugin id {plugin_id!r} escapes the plugin data directory"
        )
    candidate.mkdir(parents=True, exist_ok=True)
    return candidate


def plugin_config_path(plugin_id: str, *, base_dir: Path | str | None = None) -> Path:
    """``<plugin data dir>/config.json`` - the plugin's own settings file."""
    return plugin_data_dir(plugin_id, base_dir=base_dir) / CONFIG_FILE_NAME


def _write_json_atomic(path: Path, payload: Any) -> tuple[bool, str]:
    """Write *payload* as UTF-8 JSON atomically.  Returns ``(ok, message)``.

    Mirrors ``minireader.storage._write_json``: a temp file in the destination
    directory, flushed and fsynced, then swapped in with ``os.replace``.  Any
    failure is reported as ``(False, message)`` rather than raised so a plugin
    saving garbage cannot take the host down.
    """
    tmp_name: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            # allow_nan=False: NaN/Infinity are not valid JSON and would make
            # the file unreadable for other implementations (and for us).
            json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
        return True, ""
    except (OSError, TypeError, ValueError) as exc:
        detail = str(exc) or type(exc).__name__
        return False, detail
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# per-plugin configuration
# ---------------------------------------------------------------------------

def load_plugin_config(
    plugin_id: str, *, base_dir: Path | str | None = None
) -> dict:
    """Read a plugin's ``config.json``.

    Missing, unreadable, corrupt or non-object files all degrade to ``{}`` -
    a plugin always starts with usable defaults.  Corrupt content is logged,
    not repaired: the next :func:`save_plugin_config` overwrites it.
    """
    try:
        _require_plugin_id(plugin_id)
        path = plugin_config_path(plugin_id, base_dir=base_dir)
    except ValueError:
        raise
    except OSError as exc:
        logger.warning("cannot prepare plugin config directory for %r: %s", plugin_id, exc)
        return {}
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("cannot read plugin config %s: %s", path, exc)
        return {}
    if not isinstance(data, dict):
        logger.warning("plugin config %s is not a JSON object; ignoring it", path)
        return {}
    return data


def save_plugin_config(
    plugin_id: str, data: dict, *, base_dir: Path | str | None = None
) -> tuple[bool, str]:
    """Atomically write a plugin's ``config.json``.  Returns ``(ok, message)``.

    ``data`` must be a dict; non-serialisable values (lambdas, open files,
    custom objects) produce ``(False, message)`` instead of an exception.  An
    invalid ``plugin_id`` still raises :class:`ValueError` - that is a
    programming error in the manager, not plugin data.
    """
    _require_plugin_id(plugin_id)
    if not isinstance(data, dict):
        return False, (
            f"plugin config must be a JSON object (dict), got {type(data).__name__}"
        )
    try:
        path = plugin_config_path(plugin_id, base_dir=base_dir)
    except OSError as exc:
        return False, str(exc)
    return _write_json_atomic(path, data)


# ---------------------------------------------------------------------------
# enabled / disabled state
# ---------------------------------------------------------------------------

class PluginStateStore:
    """Read/write the enabled flag of every known plugin.

    ``plugins_state.json`` lives directly under ``user_data_dir()`` and is
    separate from the host's ``settings.json``.  On disk::

        {
          "version": 1,
          "plugins": {"my-plugin": {"enabled": true}, "other": {"enabled": false}}
        }

    * ``PluginStateStore()`` uses ``user_data_dir() / "plugins_state.json"``.
    * ``PluginStateStore(path)`` accepts either the JSON file path or an
      existing directory (then ``<dir>/plugins_state.json`` is used); a
      non-existing path ending in ``.json`` is taken as the file.
    * ``PluginStateStore(base_dir=...)`` always means the directory.

    Reads are re-done from disk every time and tolerate a missing, corrupt or
    hand-edited file (unknown / malformed entries are ignored).  Writes are
    atomic and merge with whatever valid entries were already on disk.  A flat
    ``{"id": {"enabled": true}}`` file (without the ``plugins`` wrapper) is
    also understood, so hand-editing is safe.  Writes normalise to the wrapped
    format above.
    """

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        base_dir: Path | str | None = None,
    ) -> None:
        if path is not None and base_dir is not None:
            raise ValueError("pass either 'path' or 'base_dir', not both")
        if base_dir is not None:
            self.path = Path(base_dir) / STATE_FILE_NAME
        elif path is not None:
            candidate = Path(path)
            if candidate.is_dir():
                self.path = candidate / STATE_FILE_NAME
            elif candidate.suffix.lower() == ".json" or candidate.exists():
                self.path = candidate
            else:
                # A non-existing path without a .json suffix is a data dir.
                self.path = candidate / STATE_FILE_NAME
        else:
            self.path = user_data_dir() / STATE_FILE_NAME
        #: The data directory this store is rooted at.  ``PluginManager`` uses
        #: it as the default place for ``plugin_data/`` and the user plugins.
        self.base_dir = self.path.parent

    # -- reading ----------------------------------------------------------
    def all(self) -> dict[str, bool]:
        """Every recorded plugin id mapped to its saved ``enabled`` flag."""
        return self._read_states()

    def is_enabled(self, plugin_id: str) -> bool:
        """Saved enabled flag; unknown plugins default to ``False``."""
        _require_plugin_id(plugin_id)
        return self._read_states().get(plugin_id, False)

    def enabled_ids(self) -> set[str]:
        """The ids whose saved state is ``enabled: true``."""
        return {pid for pid, enabled in self._read_states().items() if enabled}

    # -- writing ----------------------------------------------------------
    def set_enabled(self, plugin_id: str, enabled: bool) -> tuple[bool, str]:
        """Persist one plugin's flag, preserving the other plugins' entries."""
        _require_plugin_id(plugin_id)
        if not isinstance(enabled, bool):
            raise TypeError(
                f"'enabled' must be a bool, got {type(enabled).__name__}"
            )
        states = self._read_states()
        states[plugin_id] = enabled
        return self._write_states(states)

    # -- internals --------------------------------------------------------
    def _read_states(self) -> dict[str, bool]:
        try:
            with self.path.open("r", encoding="utf-8-sig") as handle:
                raw = json.load(handle)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning("cannot read plugin state file %s: %s", self.path, exc)
            return {}
        if not isinstance(raw, dict):
            logger.warning(
                "plugin state file %s must contain a JSON object; ignoring it", self.path
            )
            return {}

        body: Any = raw.get("plugins") if "plugins" in raw else raw
        if not isinstance(body, dict):
            logger.warning(
                "plugin state file %s has an invalid 'plugins' section; ignoring it",
                self.path,
            )
            return {}

        states: dict[str, bool] = {}
        for plugin_id, entry in body.items():
            if not isinstance(plugin_id, str) or not is_valid_plugin_id(plugin_id):
                continue
            if isinstance(entry, dict):
                enabled = entry.get("enabled")
                if isinstance(enabled, bool):
                    states[plugin_id] = enabled
            elif isinstance(entry, bool):
                # Tolerate the hand-written flat form {"id": true}.
                states[plugin_id] = entry
        return states

    def _write_states(self, states: dict[str, bool]) -> tuple[bool, str]:
        payload = {
            "version": STATE_VERSION,
            "plugins": {
                plugin_id: {"enabled": bool(enabled)}
                for plugin_id, enabled in states.items()
            },
        }
        return _write_json_atomic(self.path, payload)
