"""Tests for tools/build_module.py (online_books protocol-v1 zip skeleton)."""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from minireader.modules.installer import ModuleInstaller
from minireader.modules.manifest import load_module_manifest, parse_module_index
from tools.build_module import build_online_books_zip


class BuildModuleSkeletonTests(unittest.TestCase):
    def test_build_zip_filters_runtime_files_and_installs_under_protocol_v1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_src = root / "src_online"
            (fake_src / "__pycache__").mkdir(parents=True)
            (fake_src / "cache").mkdir()
            (fake_src / "user_channels").mkdir()
            (fake_src / "plugin.json").write_text(
                json.dumps(
                    {
                        "id": "online_books",
                        "name": "在线电子书",
                        "version": "1.2.3",
                        "author": "MiniReader",
                        "description": "desc",
                        "min_app_version": "1.0.1",
                        "capabilities": ["book_provider", "online_reading"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (fake_src / "plugin.py").write_text("# plugin\n", encoding="utf-8")
            (fake_src / "__pycache__" / "plugin.cpython-313.pyc").write_bytes(b"pyc")
            (fake_src / "legado_sources.json").write_text("{}", encoding="utf-8")
            (fake_src / "legado_sessions.json").write_text("{}", encoding="utf-8")
            (fake_src / "shelf.json").write_text("{}", encoding="utf-8")
            (fake_src / "cache" / "secret.txt").write_text("secret", encoding="utf-8")
            (fake_src / "user_channels" / "custom.json").write_text("{}", encoding="utf-8")

            out_dir = root / "out"
            zip_path, entry = build_online_books_zip(
                source_dir=fake_src,
                out_dir=out_dir,
                version="1.2.4",
                emit_entry_stub=True,
                include_tests=False,
            )
            self.assertTrue(zip_path.is_file())
            self.assertEqual(zip_path.name, "online_books-1.2.4.zip")

            with zipfile.ZipFile(zip_path, "r") as zf:
                names = set(zf.namelist())
            self.assertIn("module.json", names)
            self.assertIn("sidecar_entry.py", names)
            self.assertIn("online_books/plugin.py", names)
            for forbidden in (
                "online_books/__pycache__/plugin.cpython-313.pyc",
                "online_books/legado_sources.json",
                "online_books/legado_sessions.json",
                "online_books/shelf.json",
                "online_books/cache/secret.txt",
                "online_books/user_channels/custom.json",
            ):
                self.assertNotIn(forbidden, names)

            index = parse_module_index({"schema_version": 1, "modules": [entry]})
            self.assertEqual(index.get("online_books").version, "1.2.4")

            modules_dir = root / "installed"
            installer = ModuleInstaller(modules_dir=modules_dir, app_version="1.0.1")
            manifest = installer.install_from_zip(zip_path, entry["sha256"])
            self.assertEqual(manifest.id, "online_books")
            self.assertEqual(manifest.version, "1.2.4")
            self.assertEqual(manifest.entry, "sidecar_entry.py")
            reloaded = load_module_manifest(modules_dir / "online_books")
            self.assertEqual(reloaded.protocol_version, 1)

    def test_include_tests_packages_online_books_and_legado_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zip_path, _entry = build_online_books_zip(
                out_dir=Path(tmp) / "out",
                emit_entry_stub=True,
                include_tests=True,
            )
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = set(zf.namelist())
            self.assertIn("online_books/plugin.py", names)
            self.assertIn("online_books/image_cache.py", names)
            self.assertIn("tests/test_legado_js.py", names)
            self.assertIn("tests/test_online_books_lazy.py", names)


if __name__ == "__main__":
    unittest.main()
