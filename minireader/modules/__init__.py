"""Standalone mini-module runtime, independent from the Qt UI.

Nothing in this package may import Qt (nor ``minireader.qt``): the manifest,
installer and JSON-RPC side-car host are intentionally usable from headless
tests and from a standalone launcher.
"""

from .manifest import (
    DEFAULT_MODULES_INDEX_URL,
    MODULE_MANIFEST_FILE_NAME,
    PROTOCOL_VERSION,
    ModuleIndex,
    ModuleIndexEntry,
    ModuleManifest,
    ModuleManifestError,
    load_module_manifest,
    parse_module_index,
)

__all__ = [
    "DEFAULT_MODULES_INDEX_URL",
    "MODULE_MANIFEST_FILE_NAME",
    "PROTOCOL_VERSION",
    "ModuleIndex",
    "ModuleIndexEntry",
    "ModuleManifest",
    "ModuleManifestError",
    "load_module_manifest",
    "parse_module_index",
]
