"""Installer safety, checksum, rollback and uninstall tests (no network)."""

from __future__ import annotations

import functools
import hashlib
import http.server
import json
import os
import stat
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from minireader.modules.installer import ModuleInstallError, ModuleInstaller
from minireader.modules.manifest import ModuleIndexEntry, ModuleManifestError
from minireader.plugins.storage import plugin_data_dir


def _manifest(module_id="demo-module", version="1.0.0", **updates):
    data = {
        "schema_version": 1,
        "id": module_id,
        "name": "Demo Module",
        "version": version,
        "min_app_version": "1.0.0",
        "protocol_version": 1,
        "kind": "sidecar",
        "entry": "sidecar.py",
        "capabilities": ["bookshelf.remote"],
    }
    data.update(updates)
    return data


def _zip_bytes(files: dict[str, bytes | str], *, wrap: str = "") -> bytes:
    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(f"{wrap}/{name}" if wrap else name, data)
    return buffer.getvalue()


def _package(manifest: dict | None = None, extra: dict | None = None, *, wrap=""):
    module = manifest if manifest is not None else _manifest()
    files = {"module.json": json.dumps(module).encode("utf-8"), "sidecar.py": b"print('ok')\n"}
    files.update(extra or {})
    return _zip_bytes(files, wrap=wrap)


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


class TestModuleInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self._old_appdata = os.environ.get("APPDATA")
        self._tmp = tempfile.TemporaryDirectory(prefix="mr-module-installer-")
        self.root = Path(self._tmp.name)
        self.appdata = self.root / "appdata"
        os.environ["APPDATA"] = str(self.appdata)
        self.modules_dir = self.root / "modules"
        self.installer = ModuleInstaller(self.modules_dir, app_version="1.0.0")

    def tearDown(self) -> None:
        if self._old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._old_appdata
        self._tmp.cleanup()

    def _write_zip(self, name: str, payload: bytes) -> tuple[Path, str]:
        path = self.root / name
        path.write_bytes(payload)
        return path, hashlib.sha256(payload).hexdigest()

    def test_install_flat_and_wrapped_zip_then_list_and_uninstall(self) -> None:
        for payload, module_id, wrap in (
            (_package(_manifest("flat-module")), "flat-module", ""),
            (_package(_manifest("wrapped-module"), wrap="wrapped-module-1.0.0"), "wrapped-module", "wrapped-module-1.0.0"),
        ):
            with self.subTest(module_id=module_id):
                archive, digest = self._write_zip(f"{module_id}.zip", payload)
                manifest = self.installer.install_from_zip(archive, digest)
                self.assertEqual(manifest.id, module_id)
                installed = self.modules_dir / module_id
                self.assertTrue((installed / "module.json").is_file())
                self.assertTrue((installed / "sidecar.py").is_file())
                listed = {row["id"]: row for row in self.installer.list_installed()}
                self.assertFalse(listed[module_id]["error"])
                self.assertEqual(listed[module_id]["manifest"].id, module_id)
                self.assertFalse(any(self.modules_dir.glob(".module-install-*")))

                data_dir = plugin_data_dir(module_id)
                data_dir.mkdir(parents=True, exist_ok=True)
                (data_dir / "tokens.json").write_text('{"x":1}', encoding="utf-8")
                self.assertTrue(self.installer.uninstall(module_id))
                self.assertFalse(installed.exists())
                self.assertTrue((data_dir / "tokens.json").is_file(), "默认卸载必须保留用户数据")
                with self.assertRaisesRegex(ModuleInstallError, "未安装"):
                    self.installer.uninstall(module_id)

        # remove_data=True 才清掉该模块的数据目录。
        archive, digest = self._write_zip("again.zip", _package(_manifest("remove-data")))
        self.installer.install_from_zip(archive, digest)
        data_dir = plugin_data_dir("remove-data")
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "cache").write_text("x", encoding="utf-8")
        self.assertTrue(self.installer.uninstall("remove-data", remove_data=True))
        self.assertFalse(data_dir.exists())

    def test_sha256_is_mandatory_and_checked(self) -> None:
        archive, digest = self._write_zip("pkg.zip", _package())
        for bad in (None, "", "xyz", "0" * 64, digest[:-1]):
            with self.subTest(bad=bad), self.assertRaises(ModuleInstallError):
                self.installer.install_from_zip(archive, bad)
        self.assertFalse((self.modules_dir / "demo-module").exists())
        self.installer.install_from_zip(archive, digest.upper())  # 十六进制大小写均接受

    def test_rejects_bad_archives_and_zip_slip(self) -> None:
        cases = []
        cases.append(("missing-root", _zip_bytes({"sidecar.py": b"x"})))
        cases.append(("traversal", _zip_bytes({"module.json": json.dumps(_manifest()).encode(), "sidecar.py": b"x", "../evil.py": b"owned"})))
        cases.append(("absolute", _zip_bytes({"module.json": json.dumps(_manifest()).encode(), "sidecar.py": b"x", "/evil.py": b"owned"})))
        cases.append(("backslash", _zip_bytes({"module.json": json.dumps(_manifest()).encode(), "sidecar.py": b"x", "..\\evil.py": b"owned"})))
        # duplicate members
        import io

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("module.json", json.dumps(_manifest()))
            zf.writestr("sidecar.py", b"a")
            zf.writestr("sidecar.py", b"b")
        cases.append(("duplicate", buf.getvalue()))
        # symlink member
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("module.json", json.dumps(_manifest()))
            zf.writestr("sidecar.py", b"a")
            info = zipfile.ZipInfo("link")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "/etc/passwd")
        cases.append(("symlink", buf.getvalue()))
        cases.append(("encrypted", _encrypted_zip_marker()))
        for label, payload in cases:
            with self.subTest(label=label):
                archive, digest = self._write_zip(f"bad-{label}.zip", payload)
                with self.assertRaises(ModuleInstallError):
                    self.installer.install_from_zip(archive, digest)
                self.assertFalse((self.modules_dir / "demo-module").exists())
                self.assertFalse((self.root / "evil.py").exists())
                self.assertEqual(list(self.modules_dir.glob(".module-install-*")), [])

    def test_manifest_incompatible_entry_missing_and_not_zip(self) -> None:
        cases = [
            ("incompatible", _package(_manifest(min_app_version="9.0.0")), "需要 MiniReader"),
            ("bad-manifest", _zip_bytes({"module.json": "{}", "sidecar.py": b"x"}), "清单无效"),
            ("missing-entry", _zip_bytes({"module.json": json.dumps(_manifest()), "other.py": b"x"}), "入口文件不存在"),
            ("bad-json", _zip_bytes({"module.json": b"{", "sidecar.py": b"x"}), "清单无效"),
        ]
        for label, payload, pattern in cases:
            with self.subTest(label=label):
                archive, digest = self._write_zip(f"{label}.zip", payload)
                with self.assertRaisesRegex(ModuleInstallError, pattern):
                    self.installer.install_from_zip(archive, digest)
        not_zip, digest = self._write_zip("not.zip", b"not a zip")
        with self.assertRaisesRegex(ModuleInstallError, "ZIP"):
            self.installer.install_from_zip(not_zip, digest)

    def test_upgrade_replaces_and_failed_upgrade_rolls_back(self) -> None:
        archive_v1, digest_v1 = self._write_zip(
            "v1.zip", _package(_manifest(version="1.0.0"), {"marker.txt": "v1"})
        )
        self.installer.install_from_zip(archive_v1, digest_v1)
        target = self.modules_dir / "demo-module"
        archive_v2, digest_v2 = self._write_zip(
            "v2.zip", _package(_manifest(version="2.0.0"), {"marker.txt": "v2"})
        )
        self.assertEqual(self.installer.install_from_zip(archive_v2, digest_v2).version, "2.0.0")
        self.assertEqual((target / "marker.txt").read_text(encoding="utf-8"), "v2")

        bad_archive, bad_digest = self._write_zip(
            "v3bad.zip", _zip_bytes({"module.json": "{}", "sidecar.py": b"x"})
        )
        with self.assertRaises(ModuleInstallError):
            self.installer.install_from_zip(bad_archive, bad_digest)
        self.assertEqual((target / "marker.txt").read_text(encoding="utf-8"), "v2")

        # 模拟旧版本已移到备份后，新树落盘失败的极端窗口：旧版本必须归位。
        archive_v4, digest_v4 = self._write_zip(
            "v4.zip", _package(_manifest(version="4.0.0"), {"marker.txt": "v4"})
        )
        real_replace = os.replace

        def failing_replace(src, dst):
            if Path(src).name == "extract":
                raise OSError("simulated disk full")
            return real_replace(src, dst)

        with mock.patch("minireader.modules.installer.os.replace", side_effect=failing_replace):
            with self.assertRaisesRegex(ModuleInstallError, "失败"):
                self.installer.install_from_zip(archive_v4, digest_v4)
        self.assertEqual((target / "marker.txt").read_text(encoding="utf-8"), "v2")
        self.assertEqual(list(self.modules_dir.glob(".backup-*")), [])
        self.assertEqual(list(self.modules_dir.glob(".module-install-*")), [])

    def test_list_installed_isolates_bad_modules(self) -> None:
        archive, digest = self._write_zip("good.zip", _package(_manifest("good-module")))
        self.installer.install_from_zip(archive, digest)
        (self.modules_dir / "broken").mkdir()
        (self.modules_dir / "broken" / "module.json").write_text("{}", encoding="utf-8")
        (self.modules_dir / "notes.txt").write_text("ignore", encoding="utf-8")
        rows = {row["id"]: row for row in self.installer.list_installed()}
        self.assertIn("good-module", rows)
        self.assertIn("broken", rows)
        self.assertTrue(rows["broken"]["error"])
        self.assertNotIn("notes.txt", rows)

    def test_local_http_requires_opt_in_and_fetches_index_download(self) -> None:
        archive_bytes = _package(_manifest("remote-module"), {"marker.txt": "remote"})
        digest = hashlib.sha256(archive_bytes).hexdigest()
        served = self.root / "served"
        served.mkdir()
        (served / "remote-module.zip").write_bytes(archive_bytes)
        index = {
            "schema_version": 1,
            "updated_at": "2026-12-25T00:00:00Z",
            "modules": [
                {
                    "id": "remote-module",
                    "name": "Remote Module",
                    "version": "1.0.0",
                    "description": "via loopback HTTP test",
                    "min_app_version": "1.0.0",
                    "protocol_version": 1,
                    "download_url": "PLACEHOLDER/remote-module.zip",
                    "sha256": digest,
                    "size_bytes": len(archive_bytes),
                    "capabilities": ["bookshelf.remote"],
                }
            ],
        }
        handler = functools.partial(_QuietHandler, directory=str(served))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            index["modules"][0]["download_url"] = f"{base}/remote-module.zip"
            (served / "modules-index.json").write_text(json.dumps(index), encoding="utf-8")
            with self.assertRaisesRegex(ModuleInstallError, "HTTPS"):
                self.installer.fetch_index(f"{base}/modules-index.json", timeout=2)
            parsed = self.installer.fetch_index(
                f"{base}/modules-index.json", timeout=2, allow_insecure_loopback=True
            )
            entry = parsed.get("remote-module")
            self.assertIsNotNone(entry)
            progress = []
            manifest = self.installer.download_and_install(
                entry, progress_cb=lambda got, total: progress.append((got, total)), timeout=3,
                allow_insecure_loopback=True,
            )
            self.assertEqual(manifest.id, "remote-module")
            self.assertTrue((self.modules_dir / "remote-module" / "marker.txt").is_file())
            self.assertEqual(progress[-1], (len(archive_bytes), len(archive_bytes)))
            # 非回环 HTTP 始终拒绝。
            with self.assertRaisesRegex(ModuleInstallError, "HTTPS"):
                self.installer.fetch_index("http://example.com/modules-index.json", timeout=1, allow_insecure_loopback=True)
            # 索引声明尺寸与实际不一致 → 下载阶段拒绝。
            bad = ModuleIndexEntry(
                id=entry.id, name=entry.name, version=entry.version, description=entry.description,
                min_app_version=entry.min_app_version, protocol_version=entry.protocol_version,
                download_url=entry.download_url, sha256=entry.sha256,
                size_bytes=entry.size_bytes + 1,
            )
            with self.assertRaises(ModuleInstallError):
                self.installer.download_and_install(bad, timeout=3, allow_insecure_loopback=True)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_open_unreachable_and_bad_arguments(self) -> None:
        with self.assertRaisesRegex(ModuleInstallError, "下载超时"):
            self.installer.fetch_index("https://example.invalid/x", timeout=0)
        with self.assertRaisesRegex(ModuleInstallError, "必须提供有效"):
            self.installer.install_from_zip(self.root / "nope.zip", None)
        with self.assertRaisesRegex(ModuleInstallError, "不存在"):
            self.installer.install_from_zip(self.root / "nope.zip", "0" * 64)
        with self.assertRaisesRegex(ModuleInstallError, "ID 不合法"):
            self.installer.uninstall("../escape")


def _encrypted_zip_marker() -> bytes:
    """Build a tiny structurally-valid archive then set the encryption flag bit.

    Python's ``zipfile`` cannot create encrypted members itself; this exercises the
    installer's explicit refusal before any extraction is attempted.
    """
    import struct

    payload = bytearray(_package(_manifest()))
    # Mark both the local and central-directory headers as encrypted.  Python's
    # ZipFile exposes the central-directory flags as ZipInfo.flag_bits.
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        pos = payload.find(signature)
        while pos >= 0:
            flags = struct.unpack_from("<H", payload, pos + offset)[0]
            struct.pack_into("<H", payload, pos + offset, flags | 0x1)
            pos = payload.find(signature, pos + 4)
    return bytes(payload)


if __name__ == "__main__":
    unittest.main()
