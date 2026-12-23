"""Plugin manifests: loading and validating ``plugin.json``.

A plugin is a directory containing a ``plugin.json`` manifest:

    <plugins_root>/<any-directory-name>/
        plugin.json
        plugin.py            # the default ``entry`` target: plugin:create_plugin

The manifest is plain JSON.  Only ``id``, ``name`` and ``version`` are required;
everything else falls back to the defaults below.  Validation is deliberately
strict - a typo in an id or a version should be reported as a broken manifest,
not silently accepted and break later.

This module is pure data handling: no Qt, no I/O besides reading the manifest.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

#: Manifest file name inside a plugin directory.
MANIFEST_FILE_NAME = "plugin.json"

#: Plugin ids double as directory names under ``plugin_data/`` - keep them to
#: an ASCII, separator-free alphabet so no id can ever traverse a path.
PLUGIN_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")

# Official Semantic Versioning 2.0.0 grammar (semver.org).  ``[0-9]`` rather
# than ``\d`` so non-ASCII digits are not accepted as version numbers.
_SEMVER_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)

# entry = "module:callable"; both sides are dotted Python names.  Restricting
# this at the manifest boundary keeps "../evil" or "a:b:c" out of the importer.
_DOTTED_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_ENTRY_PATTERN = re.compile(
    rf"^({_DOTTED_NAME}(?:\.{_DOTTED_NAME})*):({_DOTTED_NAME}(?:\.{_DOTTED_NAME})*)$"
)

#: Fields that must be present and non-empty-ish in every manifest.
REQUIRED_FIELDS: tuple[str, ...] = ("id", "name", "version")

#: String fields copied from JSON as-is.
_TEXT_FIELDS: tuple[str, ...] = (
    "id",
    "name",
    "version",
    "author",
    "description",
    "min_app_version",
    "entry",
)


class PluginManifestError(Exception):
    """``plugin.json`` is missing, is not valid JSON, or has an invalid field.

    The message always names what is wrong (and ``load_manifest`` prefixes the
    manifest path), so it can be shown to a plugin author or written to a log.
    """


def is_valid_plugin_id(value: object) -> bool:
    """True for a non-empty ``str`` made only of ``[a-zA-Z0-9_-]``."""
    return isinstance(value, str) and PLUGIN_ID_PATTERN.fullmatch(value) is not None


def _parse_semver(text: object) -> tuple[int, int, int, str | None] | None:
    """Return ``(major, minor, patch, prerelease)`` or ``None`` if not SemVer 2."""
    if not isinstance(text, str):
        return None
    match = _SEMVER_PATTERN.fullmatch(text)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3)), match.group(4)


def _compare_prerelease(left: str | None, right: str | None) -> int:
    """Compare two pre-release strings; ``None`` (a release) sorts highest."""
    if left is None and right is None:
        return 0
    if left is None:
        return 1
    if right is None:
        return -1
    left_ids = left.split(".")
    right_ids = right.split(".")
    for a, b in zip(left_ids, right_ids):
        if a == b:
            continue
        a_numeric = a.isascii() and a.isdigit()
        b_numeric = b.isascii() and b.isdigit()
        if a_numeric and b_numeric:
            return -1 if int(a) < int(b) else 1
        if a_numeric != b_numeric:
            # Numeric identifiers always have lower precedence than
            # alphanumeric identifiers (SemVer 2.0.0, section 11.4.4).
            return -1 if a_numeric else 1
        return -1 if a < b else 1
    if len(left_ids) == len(right_ids):
        return 0
    # A larger set of pre-release fields has higher precedence when all the
    # preceding identifiers are equal (section 11.4.4).
    return -1 if len(left_ids) < len(right_ids) else 1


def _compare_versions(a: tuple[int, int, int, str | None], b: tuple[int, int, int, str | None]) -> int:
    if a[:3] != b[:3]:
        return -1 if a[:3] < b[:3] else 1
    return _compare_prerelease(a[3], b[3])


def is_compatible(min_app_version: str, app_version: str) -> bool:
    """True when *app_version* is the same as or newer than *min_app_version*.

    Both arguments must be full Semantic Versioning 2.0.0 strings (``X.Y.Z``
    optionally followed by ``-prerelease`` / ``+build``).  Build metadata is
    ignored for precedence.  Anything unparseable compares as not compatible -
    a version guard should never fail open.  Prereleases sort below their
    release (``1.0.0-rc.1 < 1.0.0``).
    """
    required = _parse_semver(min_app_version)
    current = _parse_semver(app_version)
    if required is None or current is None:
        return False
    return _compare_versions(current, required) >= 0


def _validate_text_field(name: str, value: object) -> None:
    if not isinstance(value, str):
        raise PluginManifestError(
            f"field {name!r} must be a string, got {type(value).__name__}"
        )
    if name in ("id", "name", "version", "entry", "min_app_version") and not value.strip():
        raise PluginManifestError(f"field {name!r} must not be empty")


@dataclass
class PluginManifest:
    """The validated contents of a plugin's ``plugin.json``.

    Field constraints (enforced in :meth:`__post_init__`, so they hold for
    direct construction as well as for :func:`load_manifest`):

    * ``id`` - non-empty, only ``[a-zA-Z0-9_-]``;
    * ``name`` - non-empty;
    * ``version`` / ``min_app_version`` - Semantic Versioning 2.0.0 strings;
    * ``entry`` - ``module:callable`` (dotted Python names allowed on both
      sides), resolved relative to the plugin directory by the manager;
    * ``capabilities`` - tuple of strings;
    * ``settings_schema`` - a JSON object (dict; reserved for the host UI).
    """

    id: str
    name: str
    version: str
    author: str = ""
    description: str = ""
    min_app_version: str = "1.0.0"
    entry: str = "plugin:create_plugin"
    capabilities: tuple[str, ...] = ()
    settings_schema: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not is_valid_plugin_id(self.id):
            raise PluginManifestError(
                "field 'id' must be a non-empty string matching [a-zA-Z0-9_-]+; "
                f"got {self.id!r}"
            )
        if not isinstance(self.name, str) or not self.name.strip():
            raise PluginManifestError(
                f"field 'name' must be a non-empty string; got {self.name!r}"
            )

        for name in ("version", "min_app_version", "author", "description", "entry"):
            _validate_text_field(name, getattr(self, name))

        if _parse_semver(self.version) is None:
            raise PluginManifestError(
                f"field 'version' must be a Semantic Versioning string like '1.0.0'; got {self.version!r}"
            )
        if _parse_semver(self.min_app_version) is None:
            raise PluginManifestError(
                "field 'min_app_version' must be a Semantic Versioning string like "
                f"'1.0.0'; got {self.min_app_version!r}"
            )
        if _ENTRY_PATTERN.fullmatch(self.entry) is None:
            raise PluginManifestError(
                "field 'entry' must look like 'module:callable' (dotted Python names, "
                f"no paths); got {self.entry!r}"
            )

        if isinstance(self.capabilities, (list, tuple)):
            self.capabilities = tuple(self.capabilities)
        else:
            raise PluginManifestError(
                "field 'capabilities' must be a list of strings, got "
                f"{type(self.capabilities).__name__}"
            )
        for capability in self.capabilities:
            if not isinstance(capability, str):
                raise PluginManifestError(
                    "field 'capabilities' must contain only strings; got "
                    f"{capability!r}"
                )

        if not isinstance(self.settings_schema, dict):
            raise PluginManifestError(
                "field 'settings_schema' must be a JSON object, got "
                f"{type(self.settings_schema).__name__}"
            )

    @classmethod
    def from_dict(cls, data: object) -> "PluginManifest":
        """Build a manifest from decoded JSON, validating types and values."""
        if not isinstance(data, dict):
            raise PluginManifestError(
                f"plugin manifest must be a JSON object, got {type(data).__name__}"
            )
        missing = [key for key in REQUIRED_FIELDS if key not in data]
        if missing:
            raise PluginManifestError(
                "missing required field(s): " + ", ".join(missing)
            )

        values: dict[str, object] = {}
        for key in _TEXT_FIELDS:
            if key in data:
                value = data[key]
                if not isinstance(value, str):
                    raise PluginManifestError(
                        f"field {key!r} must be a string, got {type(value).__name__}"
                    )
                values[key] = value

        capabilities = data.get("capabilities", ())
        if not isinstance(capabilities, (list, tuple)):
            raise PluginManifestError(
                "field 'capabilities' must be a list of strings, got "
                f"{type(capabilities).__name__}"
            )
        schema = data.get("settings_schema", {})
        if not isinstance(schema, dict):
            raise PluginManifestError(
                "field 'settings_schema' must be a JSON object, got "
                f"{type(schema).__name__}"
            )
        return cls(capabilities=tuple(capabilities), settings_schema=schema, **values)


def load_manifest(plugin_dir: Path | str) -> PluginManifest:
    """Read and validate ``<plugin_dir>/plugin.json``.

    Raises :class:`PluginManifestError` for every failure mode: missing file,
    unreadable file, malformed JSON, a non-object document, missing required
    fields, or any field failing validation.  The message includes the
    manifest path so a bad plugin can be identified in logs.
    """
    directory = Path(plugin_dir)
    manifest_path = directory / MANIFEST_FILE_NAME
    if not manifest_path.is_file():
        raise PluginManifestError(f"{MANIFEST_FILE_NAME} not found: {manifest_path}")
    try:
        text = manifest_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise PluginManifestError(
            f"cannot read {MANIFEST_FILE_NAME} at {manifest_path}: {exc}"
        ) from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise PluginManifestError(
            f"{MANIFEST_FILE_NAME} is not valid JSON ({manifest_path}): {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise PluginManifestError(
            f"{MANIFEST_FILE_NAME} must contain a JSON object ({manifest_path})"
        )
    try:
        return PluginManifest.from_dict(data)
    except PluginManifestError as exc:
        raise PluginManifestError(
            f"invalid {MANIFEST_FILE_NAME} at {manifest_path}: {exc}"
        ) from exc
