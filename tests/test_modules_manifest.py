"""Manifest/index contract for standalone MiniReader modules (protocol v1)."""

from __future__ import annotations

import json
import ast
import sys
import tempfile
import unittest
from pathlib import Path

from minireader.modules.manifest import (
    PROTOCOL_VERSION,
    ModuleIndex,
    ModuleManifestError,
    load_module_manifest,
    parse_module_index,
)


def _manifest(**updates):
    data = {
        "schema_version": 1,
        "id": "demo-module",
        "name": "Demo Module",
        "version": "1.2.3",
        "min_app_version": "1.0.0",
        "protocol_version": 1,
        "kind": "sidecar",
        "entry": "sidecar.py",
        "host_args": ["--host-ipc", "stdio"],
        "standalone_args": [],
        "capabilities": ["bookshelf.remote"],
        "description": "A demo side-car.",
        "author": "MiniReader",
    }
    data.update(updates)
    return data


def _write(directory: Path, payload) -> None:
    (directory / "module.json").write_text(
        payload if isinstance(payload, str) else json.dumps(payload),
        encoding="utf-8",
    )


class TestModuleManifest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="mr-module-manifest-")
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_load_valid_and_roundtrip(self) -> None:
        _write(self.dir, _manifest())
        manifest = load_module_manifest(self.dir)
        self.assertEqual(manifest.id, "demo-module")
        self.assertEqual(manifest.name, "Demo Module")
        self.assertEqual(manifest.version, "1.2.3")
        self.assertEqual(manifest.protocol_version, PROTOCOL_VERSION)
        self.assertEqual(manifest.kind, "sidecar")
        self.assertEqual(manifest.entry, "sidecar.py")
        self.assertEqual(manifest.host_args, ("--host-ipc", "stdio"))
        self.assertEqual(manifest.standalone_args, ())
        self.assertEqual(manifest.capabilities, ("bookshelf.remote",))
        self.assertEqual(manifest.to_dict()["schema_version"], 1)
        self.assertEqual(manifest.to_dict()["host_args"], ["--host-ipc", "stdio"])

    def test_minimal_required_fields_have_defaults(self) -> None:
        _write(
            self.dir,
            {
                "schema_version": 1,
                "id": "minimal",
                "name": "Minimal",
                "version": "1.0.0",
                "min_app_version": "1.0.0",
                "protocol_version": 1,
                "kind": "sidecar",
                "entry": "main.py",
            },
        )
        manifest = load_module_manifest(str(self.dir))
        self.assertEqual(manifest.host_args, ("--host-ipc", "stdio"))
        self.assertEqual(manifest.standalone_args, ())
        self.assertEqual(manifest.capabilities, ())
        self.assertEqual(manifest.description, "")

    def test_missing_file_and_missing_required_fields(self) -> None:
        with self.assertRaisesRegex(ModuleManifestError, "模块清单缺失"):
            load_module_manifest(self.dir)
        data = _manifest()
        del data["protocol_version"]
        _write(self.dir, data)
        with self.assertRaisesRegex(ModuleManifestError, "protocol_version"):
            load_module_manifest(self.dir)

    def test_malformed_json_and_non_object_and_non_finite(self) -> None:
        _write(self.dir, "{not json")
        with self.assertRaisesRegex(ModuleManifestError, "不是合法 JSON"):
            load_module_manifest(self.dir)
        _write(self.dir, "[]")
        with self.assertRaisesRegex(ModuleManifestError, "顶层必须是 JSON 对象"):
            load_module_manifest(self.dir)
        raw = json.dumps(_manifest())
        _write(self.dir, raw.replace('"1.2.3"', "NaN"))
        with self.assertRaisesRegex(ModuleManifestError, "非有限数值"):
            load_module_manifest(self.dir)

    def test_rejects_invalid_fields(self) -> None:
        cases = [
            ({"id": "../escape"}, "id"),
            ({"id": "bad id"}, "id"),
            ({"schema_version": 2}, "schema_version"),
            ({"protocol_version": 2}, "协议版本"),
            ({"protocol_version": True}, "protocol_version"),
            ({"kind": "process"}, "kind"),
            ({"version": "1.0"}, "version"),
            ({"min_app_version": "latest"}, "min_app_version"),
            ({"entry": "../outside.py"}, "entry"),
            ({"entry": "C:/outside.py"}, "entry"),
            ({"entry": "sub\\file.py"}, "entry"),
            ({"entry": "/absolute.py"}, "entry"),
            ({"capabilities": "x"}, "capabilities"),
            ({"capabilities": [""]}, "capabilities"),
            ({"name": "   "}, "name"),
            ({"description": 3}, "description"),
            ({"host_args": [1]}, "host_args"),
        ]
        for updates, pattern in cases:
            with self.subTest(updates=updates):
                _write(self.dir, _manifest(**updates))
                with self.assertRaisesRegex(ModuleManifestError, pattern):
                    load_module_manifest(self.dir)

    def test_single_nested_root_entry_is_valid_relative_entry(self) -> None:
        _write(self.dir, _manifest(id="nested-1", entry="app/main.py"))
        self.assertEqual(load_module_manifest(self.dir).entry, "app/main.py")


class TestModuleIndex(unittest.TestCase):
    def _entry(self, **updates):
        data = {
            "id": "demo-module",
            "name": "Demo Module",
            "version": "1.2.3",
            "description": "Demo",
            "min_app_version": "1.0.0",
            "protocol_version": 1,
            "download_url": "https://example.invalid/demo-module-1.2.3.zip",
            "sha256": "A" * 64,
            "size_bytes": 1234,
            "capabilities": ["bookshelf.remote"],
            "homepage": "https://example.invalid/demo-module",
        }
        data.update(updates)
        return data

    def test_parse_bytes_and_mapping(self) -> None:
        payload = {
            "schema_version": 1,
            "updated_at": "2026-12-25T00:00:00Z",
            "modules": [self._entry()],
        }
        for source in (
            json.dumps(payload).encode("utf-8"),
            b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"),
            payload,
        ):
            with self.subTest(kind=type(source).__name__):
                index = parse_module_index(source)
                self.assertIsInstance(index, ModuleIndex)
                entry = index.get("demo-module")
                self.assertIsNotNone(entry)
                assert entry is not None
                self.assertEqual(entry.sha256, "a" * 64)
                self.assertEqual(entry.size_bytes, 1234)
                self.assertEqual(entry.capabilities, ("bookshelf.remote",))

    def test_rejects_bad_index_and_entry(self) -> None:
        base = {"schema_version": 1, "modules": [self._entry()]}
        cases = [
            ({"schema_version": 2}, "schema_version"),
            ({"modules": "bad"}, "modules 必须是数组"),
            ({"modules": [self._entry(), self._entry()]}, "重复 id"),
            ({"modules": [self._entry(sha256="xyz")]}, "sha256"),
            ({"modules": [self._entry(size_bytes=0)]}, "size_bytes"),
            ({"modules": [self._entry(size_bytes=True)]}, "size_bytes"),
            ({"modules": [self._entry(download_url="relative.zip")]}, "download_url"),
            ({"modules": [self._entry(download_url="")]}, "download_url"),
            ({"modules": [self._entry(protocol_version=9)]}, "协议版本"),
            ({"modules": [self._entry(min_app_version="one")]}, "min_app_version"),
        ]
        for updates, pattern in cases:
            with self.subTest(updates=updates):
                with self.assertRaisesRegex(ModuleManifestError, pattern):
                    parse_module_index({**base, **updates})
        for text, pattern in (
            ("{", "不是合法 JSON"),
            ('{"schema_version": NaN, "modules": []}', "非有限数值"),
            (b"\xff\xfe", "UTF-8"),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(ModuleManifestError, pattern):
                parse_module_index(text)

    def test_missing_required_entry_fields(self) -> None:
        for key in (
            "id", "name", "version", "description", "min_app_version",
            "protocol_version", "download_url", "sha256", "size_bytes",
        ):
            entry = self._entry()
            del entry[key]
            with self.subTest(key=key), self.assertRaisesRegex(ModuleManifestError, key):
                parse_module_index({"schema_version": 1, "modules": [entry]})


class TestModuleCoreIsQtFree(unittest.TestCase):
    def test_modules_package_has_no_qt_or_ui_imports(self) -> None:
        root = Path(__file__).resolve().parents[1] / "minireader" / "modules"
        for path in sorted(root.glob("*.py")):
            with self.subTest(path=path.name):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        names = [node.module or ""]
                    else:
                        continue
                    for name in names:
                        self.assertFalse(
                            name.startswith(("PySide6", "PyQt5", "PyQt6"))
                            or name == "minireader.qt" or name.startswith("minireader.qt.")
                            or name == "minireader.ui" or name.startswith("minireader.ui."),
                            f"{path.name} 不能导入 Qt/UI: {name}",
                        )
        self.assertTrue(all((root / name).is_file() for name in ("manifest.py", "installer.py", "sidecar.py")))


if __name__ == "__main__":
    unittest.main()
