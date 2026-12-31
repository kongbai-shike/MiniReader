#!/usr/bin/env python3
"""Packaging script skeleton for the standalone ``online_books`` sidecar module.

Pure stdlib (no Qt, no PyInstaller).  Produces a protocol-v1 ``.zip`` package
containing ``module.json``, the ``online_books`` package tree (filtered of
caches and runtime user-data files), and an optional ``sidecar_entry.py``
bootstrap stub, then prints the matching ``modules-index.json`` entry with
exact SHA-256 and byte size.

Usage example:
    python tools/build_module.py --out dist-modules --emit-entry-stub
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE_DIR = ROOT / "minireader" / "plugins" / "builtin" / "online_books"
DEFAULT_OUT_DIR = ROOT / "dist-modules"
DEFAULT_RELEASE_BASE = (
    "https://github.com/kongbai-shike/MiniReader/releases/latest/download"
)

EXCLUDED_DIR_NAMES = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        "cache",
        "user_channels",
    }
)
EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".pyd")
EXCLUDED_FILE_NAMES = frozenset(
    {
        ".DS_Store",
        "Thumbs.db",
        # Never ship personal runtime state, sessions, cookies or cached sources.
        "legado_sources.json",
        "legado_sessions.json",
        "shelf.json",
        "channels_state.json",
    }
)

ENTRY_STUB_NAME = "sidecar_entry.py"
ENTRY_STUB_TEMPLATE = '''"""Dual-mode entry skeleton for the online_books sidecar module (protocol v1).

Run standalone:  python sidecar_entry.py
Run with host:   python -u sidecar_entry.py --host-ipc stdio
"""

from __future__ import annotations

import argparse
import json
import sys


def _send(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\\n")
    sys.stdout.flush()


def _serve_stdio() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        msg_id = msg.get("id")
        method = msg.get("method")
        if method == "module.hello" and msg_id is not None:
            _send({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocol_version": 1,
                    "id": "__MODULE_ID__",
                    "version": "__VERSION__",
                },
            })
            _send({"jsonrpc": "2.0", "method": "host.ready", "params": {}})
        elif method == "module.shutdown" and msg_id is not None:
            _send({"jsonrpc": "2.0", "id": msg_id, "result": {"ok": True}})
            return 0
        elif msg_id is not None:
            _send({
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not implemented in skeleton: {method}"},
            })
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="MiniReader online_books sidecar module")
    parser.add_argument("--host-ipc", choices=("stdio",), default=None)
    args = parser.parse_args()
    if args.host_ipc == "stdio":
        return _serve_stdio()
    # Standalone UI bootstrap is wired in the full Task 15b-2 cutover.
    print("online_books standalone skeleton (use --host-ipc stdio for host IPC)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _load_plugin_meta(source_dir: Path) -> dict[str, Any]:
    plugin_json = source_dir / "plugin.json"
    if not plugin_json.is_file():
        raise FileNotFoundError(f"Missing plugin manifest: {plugin_json}")
    return json.loads(plugin_json.read_text(encoding="utf-8-sig"))


def build_module_manifest(
    plugin_meta: dict[str, Any],
    *,
    version: str | None = None,
    entry: str = ENTRY_STUB_NAME,
    min_app_version: str | None = None,
) -> dict[str, Any]:
    """Generate a protocol-v1 ``module.json`` payload from ``plugin.json``."""
    module_id = str(plugin_meta.get("id") or "online_books")
    resolved_version = str(version or plugin_meta.get("version") or "1.0.0")
    resolved_min_app = str(
        min_app_version or plugin_meta.get("min_app_version") or "1.0.1"
    )
    caps = list(plugin_meta.get("capabilities") or ["book_provider", "online_reading"])
    for extra in ("legado_sources", "rich_content"):
        if extra not in caps:
            caps.append(extra)
    return {
        "schema_version": 1,
        "id": module_id,
        "name": str(plugin_meta.get("name") or "在线电子书"),
        "version": resolved_version,
        "min_app_version": resolved_min_app,
        "protocol_version": 1,
        "kind": "sidecar",
        "entry": entry,
        "host_args": ["--host-ipc", "stdio"],
        "standalone_args": [],
        "capabilities": caps,
        "description": str(plugin_meta.get("description") or ""),
        "author": str(plugin_meta.get("author") or "MiniReader"),
    }


def _should_skip(rel_path: Path) -> bool:
    parts = rel_path.parts
    if any(part in EXCLUDED_DIR_NAMES or part.endswith(".egg-info") for part in parts[:-1]):
        return True
    name = rel_path.name
    if name in EXCLUDED_FILE_NAMES:
        return True
    if name.endswith(EXCLUDED_SUFFIXES):
        return True
    return False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_online_books_zip(
    *,
    source_dir: Path = DEFAULT_SOURCE_DIR,
    out_dir: Path = DEFAULT_OUT_DIR,
    version: str | None = None,
    include_tests: bool = False,
    emit_entry_stub: bool = False,
    release_base_url: str = DEFAULT_RELEASE_BASE,
) -> tuple[Path, dict[str, Any]]:
    """Build ``<id>-<version>.zip`` and return ``(zip_path, index_entry)``."""
    plugin_meta = _load_plugin_meta(source_dir)
    manifest = build_module_manifest(plugin_meta, version=version)
    module_id = manifest["id"]
    resolved_version = manifest["version"]

    out_dir.mkdir(parents=True, exist_ok=True)
    zip_name = f"{module_id}-{resolved_version}.zip"
    zip_path = out_dir / zip_name

    package_prefix = Path("online_books")
    has_real_entry = (source_dir / ENTRY_STUB_NAME).is_file()

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "module.json",
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        )
        for item in sorted(source_dir.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(source_dir)
            if _should_skip(rel):
                continue
            arcname = (package_prefix / rel).as_posix()
            zf.write(item, arcname=arcname)
        if has_real_entry:
            zf.write(source_dir / ENTRY_STUB_NAME, arcname=ENTRY_STUB_NAME)
        elif emit_entry_stub:
            stub = (
                ENTRY_STUB_TEMPLATE
                .replace("__MODULE_ID__", module_id)
                .replace("__VERSION__", resolved_version)
            )
            zf.writestr(ENTRY_STUB_NAME, stub)
        if include_tests:
            tests_dir = ROOT / "tests"
            for test_file in sorted(tests_dir.iterdir()):
                if not test_file.is_file():
                    continue
                if test_file.name.startswith(("test_legado", "test_online", "legado_task10")):
                    zf.write(test_file, arcname=f"tests/{test_file.name}")

    size_bytes = zip_path.stat().st_size
    sha256_hex = _sha256_file(zip_path)
    base = release_base_url.rstrip("/")
    index_entry: dict[str, Any] = {
        "id": module_id,
        "name": manifest["name"],
        "version": resolved_version,
        "description": manifest["description"],
        "min_app_version": manifest["min_app_version"],
        "protocol_version": 1,
        "download_url": f"{base}/{zip_name}",
        "sha256": sha256_hex,
        "size_bytes": size_bytes,
        "capabilities": manifest["capabilities"],
        "homepage": "https://github.com/kongbai-shike/MiniReader",
    }
    return zip_path, index_entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the online_books sidecar module zip (protocol v1 skeleton)."
    )
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE_DIR)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--version", default=None, help="Override plugin.json version")
    parser.add_argument(
        "--include-tests",
        action="store_true",
        help="Include online_books/legado test modules inside tests/",
    )
    parser.add_argument(
        "--emit-entry-stub",
        action="store_true",
        help="Write a minimal protocol-v1 sidecar_entry.py handshake stub if missing",
    )
    parser.add_argument("--release-base-url", default=DEFAULT_RELEASE_BASE)
    args = parser.parse_args(argv)

    zip_path, index_entry = build_online_books_zip(
        source_dir=args.source,
        out_dir=args.out,
        version=args.version,
        include_tests=args.include_tests,
        emit_entry_stub=args.emit_entry_stub,
        release_base_url=args.release_base_url,
    )
    print(f"Built: {zip_path} ({index_entry['size_bytes']} bytes)")
    print(json.dumps({"schema_version": 1, "modules": [index_entry]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
