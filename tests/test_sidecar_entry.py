"""Tests for the dual-mode online_books sidecar_entry.py (protocol v1)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from minireader.modules.installer import ModuleInstaller
from minireader.plugins.builtin.online_books.models import OnlineBookMeta, OnlineChapter
from minireader.plugins.builtin.online_books.sidecar_entry import (
    OnlineBooksSidecarServer,
    launch_standalone,
)
from tools.build_module import build_online_books_zip

ROOT = Path(__file__).resolve().parents[1]
_HEAVY = ("bs4", "lxml", "py_mini_racer", "zhconv", "PySide6", "PyQt5")


class _FakeChannelManager:
    def list_channels(self):
        return [{"id": "demo", "name": "Demo", "enabled": True}]


class _FakeLegadoStore:
    def query_sources(self, limit=None):
        return [{"source_id": "lg_1", "name": "Test Source"}]


class _FakePlugin:
    def __init__(self) -> None:
        self.loaded = False
        self.enabled = False
        self.unloaded = False
        self.channel_manager = _FakeChannelManager()
        self.legado_store = _FakeLegadoStore()

    def on_load(self, ctx) -> None:
        self.loaded = True
        self.ctx = ctx

    def on_enable(self) -> None:
        self.enabled = True

    def on_unload(self) -> None:
        self.unloaded = True

    def search_books(self, query, **kwargs):
        return [OnlineBookMeta(channel_id="demo", remote_id="b1", title=f"Book:{query}")]

    def fetch_chapters(self, channel_id, remote_id, **kwargs):
        return [OnlineChapter(chapter_id="c1", title="Chapter 1", index=0)]

    def fetch_chapter_content(self, channel_id, remote_id, chapter_id, **kwargs):
        return f"Content of {channel_id}/{remote_id}/{chapter_id}"


class SidecarEntryTests(unittest.TestCase):
    def test_hello_handshake_stays_lazy_with_no_heavy_imports(self) -> None:
        probe = textwrap.dedent(
            """
            import io, json, sys, tempfile
            from minireader.plugins.builtin.online_books import sidecar_entry

            server = sidecar_entry.OnlineBooksSidecarServer(
                data_dir=tempfile.mkdtemp(prefix="mr-sidecar-lazy-")
            )
            stdin = io.StringIO(
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "module.hello", "params": {}}) + "\\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "module.shutdown"}) + "\\n"
            )
            stdout = io.StringIO()
            rc = server.serve_streams(stdin, stdout)
            msgs = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
            heavy = [name for name in %r if name in sys.modules]
            print(json.dumps({"rc": rc, "msgs": msgs, "heavy": heavy, "plugin_init": server._plugin is not None}))
            """
            % (_HEAVY,)
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout.splitlines()[-1])
        self.assertEqual(data["rc"], 0)
        self.assertEqual(data["heavy"], [])
        self.assertFalse(data["plugin_init"])
        self.assertEqual(data["msgs"][0]["result"]["id"], "online_books")
        self.assertEqual(data["msgs"][0]["result"]["protocol_version"], 1)
        self.assertEqual(data["msgs"][1]["method"], "host.ready")
        self.assertEqual(data["msgs"][2]["result"], {"ok": True})

    def test_stdio_business_rpcs_source_list_search_toc_and_fetch_chapter(self) -> None:
        fake = _FakePlugin()
        with tempfile.TemporaryDirectory() as tmp:
            server = OnlineBooksSidecarServer(data_dir=tmp, plugin_factory=lambda: fake)
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "module.hello", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "module.source_list"},
                {"jsonrpc": "2.0", "id": 3, "method": "module.search", "params": {"query": "星辰"}},
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "module.toc",
                    "params": {"channel_id": "demo", "remote_id": "b1"},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "module.fetch_chapter",
                    "params": {"channel_id": "demo", "remote_id": "b1", "chapter_id": "c1"},
                },
                {"jsonrpc": "2.0", "id": 6, "method": "module.shutdown"},
            ]
            stdin = io.StringIO("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in requests))
            stdout = io.StringIO()
            rc = server.serve_streams(stdin, stdout)
        self.assertEqual(rc, 0)
        self.assertTrue(fake.loaded and fake.enabled and fake.unloaded)
        msgs = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        by_id = {m["id"]: m for m in msgs if "id" in m}
        self.assertEqual(by_id[2]["result"]["channels"][0]["id"], "demo")
        self.assertEqual(by_id[2]["result"]["legado_sources"][0]["source_id"], "lg_1")
        self.assertEqual(by_id[3]["result"]["books"][0]["title"], "Book:星辰")
        self.assertEqual(by_id[4]["result"]["chapters"][0]["title"], "Chapter 1")
        self.assertEqual(by_id[5]["result"]["content"], "Content of demo/b1/c1")
        self.assertEqual(by_id[6]["result"], {"ok": True})

    def test_standalone_launch_starts_and_cleans_up(self) -> None:
        events: list[str] = []
        fake = _FakePlugin()

        class FakeDialog:
            def __init__(self, plugin) -> None:
                self.plugin = plugin
                events.append("dialog_init")

            def show(self) -> None:
                events.append("dialog_show")

            def shutdown(self) -> None:
                events.append("dialog_shutdown")

        with tempfile.TemporaryDirectory() as tmp:
            rc = launch_standalone(
                data_dir=tmp,
                plugin_factory=lambda: fake,
                app_factory=lambda: "FAKE_APP",
                dialog_cls=FakeDialog,
                exec_fn=lambda app: (events.append(f"exec:{app}"), 0)[1],
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            events,
            ["dialog_init", "dialog_show", "exec:FAKE_APP", "dialog_shutdown"],
        )
        self.assertTrue(fake.loaded and fake.enabled and fake.unloaded)

    def test_packaged_zip_contains_real_sidecar_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zip_path, entry = build_online_books_zip(out_dir=root / "out")
            installer = ModuleInstaller(modules_dir=root / "mods", app_version="1.0.1")
            manifest = installer.install_from_zip(zip_path, entry["sha256"])
            self.assertEqual(manifest.entry, "sidecar_entry.py")
            installed_entry = root / "mods" / "online_books" / "sidecar_entry.py"
            self.assertIn("module.fetch_chapter", installed_entry.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
