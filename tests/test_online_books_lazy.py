"""Headless regression tests for Task 18a's opt-in online-books startup.

These tests use fresh interpreters because the contract is about what must NOT
be imported while the plugin is only being enabled.  The rest of the suite has
already imported bs4/lxml, so checking ``sys.modules`` in-process would prove
nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from minireader.plugins.builtin.online_books.legado_store import LegadoSourceStore

ROOT = Path(__file__).resolve().parents[1]
_HEAVY = ("bs4", "lxml", "py_mini_racer", "zhconv")


def _run_fresh(code: str, timeout: int = 45) -> dict:
    """Run an assertion script in a fresh Python and return its JSON marker."""
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"fresh-interpreter check failed ({proc.returncode})\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise AssertionError(f"no marker printed; stderr:\n{proc.stderr}")
    return json.loads(lines[-1])


class OnlineBooksStartupLazyTests(unittest.TestCase):
    def test_enable_and_unload_do_not_read_sources_or_import_heavy_dependencies(self) -> None:
        result = _run_fresh(
            """
            import json
            import sys
            import tempfile
            from pathlib import Path

            from minireader.plugins import PluginManager, PluginStateStore
            tmp = Path(tempfile.mkdtemp(prefix="mr-lazy-enable-"))
            (tmp / "data").mkdir()
            reads = []
            original_read_text = Path.read_text

            def counted_read_text(self, *args, **kwargs):
                if self.name == "legado_sources.json":
                    reads.append(1)
                return original_read_text(self, *args, **kwargs)

            Path.read_text = counted_read_text
            manager = PluginManager(
                builtin_dir=Path.cwd() / "minireader" / "plugins" / "builtin",
                user_dir=tmp / "user_plugins",
                data_root=tmp / "data",
                state_store=PluginStateStore(tmp / "plugins_state.json"),
                app_version="1.0.1",
            )
            manager.discover()
            record = manager.enable_plugin("online_books")
            assert record.status == "enabled", record.error
            plugin = record.instance
            assert plugin._channel_manager is None
            assert plugin._dialog is None
            status = plugin.get_status()
            assert status["active"] is True
            assert status["channels"] == 0
            assert reads == [], reads

            manager.disable_plugin("online_books")
            assert reads == [], reads
            record = manager.enable_plugin("online_books")
            assert record.status == "enabled", record.error
            assert reads == [], reads
            manager.unload_plugin("online_books")
            assert reads == [], reads
            heavy = [name for name in %r if name in sys.modules]
            assert heavy == [], heavy
            print(json.dumps({"reads": len(reads), "heavy": heavy}))
            """
            % (_HEAVY,)
        )
        self.assertEqual(result, {"reads": 0, "heavy": []})

    def test_first_store_access_initializes_manager_once_and_preserves_config(self) -> None:
        result = _run_fresh(
            """
            import json
            import sys
            import tempfile
            from pathlib import Path

            from minireader.plugins import PluginManager, PluginStateStore
            tmp = Path(tempfile.mkdtemp(prefix="mr-lazy-access-"))
            data_root = tmp / "data"
            data_dir = data_root / "plugin_data" / "online_books"
            data_dir.mkdir(parents=True)
            raw = {
                "bookSourceUrl": "https://lazy.example.test",
                "bookSourceName": "懒加载测试源",
                "searchUrl": "/s?q={{key}}",
                "ruleSearch": {"bookList": "tag.li", "name": "tag.a@text"},
            }
            state = {
                "version": 1,
                "sources": [
                    {
                        "source_id": "lazy-test",
                        "url": "https://lazy.example.test",
                        "name": "懒加载测试源",
                        "group": "测试",
                        "enabled": True,
                        "raw": raw,
                    }
                ],
            }
            (data_dir / "legado_sources.json").write_text(
                json.dumps(state, ensure_ascii=False), encoding="utf-8"
            )
            reads = []
            original_read_text = Path.read_text

            def counted_read_text(self, *args, **kwargs):
                if self.name == "legado_sources.json":
                    reads.append(1)
                return original_read_text(self, *args, **kwargs)

            Path.read_text = counted_read_text
            manager = PluginManager(
                builtin_dir=Path.cwd() / "minireader" / "plugins" / "builtin",
                user_dir=tmp / "user_plugins",
                data_root=data_root,
                state_store=PluginStateStore(tmp / "plugins_state.json"),
                app_version="1.0.1",
            )
            manager.discover()
            record = manager.enable_plugin("online_books")
            assert record.status == "enabled", record.error
            plugin = record.instance
            assert reads == [], reads

            store = plugin.legado_store
            assert reads == [1], reads
            manager2 = plugin.channel_manager
            assert manager2 is plugin._channel_manager
            assert plugin.channels is manager2
            assert manager2.legado_store is store
            assert plugin.search_books is not None
            listed = plugin.list_legado_sources()
            assert [item.source_id for item in listed] == ["lazy-test"], listed
            assert store.stats()["total"] == 1
            assert reads == [1], reads
            assert plugin.get_status()["channels"] == len(manager2)
            manager.unload_plugin("online_books")
            assert reads == [1], reads
            assert "bs4" not in sys.modules and "lxml" not in sys.modules
            print(json.dumps({"reads": len(reads), "sources": len(listed)}))
            """
        )
        self.assertEqual(result, {"reads": 1, "sources": 1})

    def test_rules_parse_lazily_with_thread_safe_first_access(self) -> None:
        result = _run_fresh(
            """
            import json
            import sys
            import threading

            from minireader.plugins.builtin.online_books import legado_js, legado_rules

            assert not any(name in sys.modules for name in %r)
            assert legado_rules.BeautifulSoup is None
            assert legado_rules._LEGADO_HTML_FORMATTER is None
            assert legado_rules._HTML_DEPS_LOADED is False
            assert legado_js.js_engine_available() is True

            barrier = threading.Barrier(8)
            results = []
            errors = []

            def worker():
                try:
                    barrier.wait(timeout=10)
                    node = legado_rules._parse_html(
                        "<div><p>并发解析</p></div>"
                    )
                    results.append(legado_rules.extract_text(node, "tag.p@text"))
                except Exception as exc:  # surfaced in the parent assertion below
                    errors.append(repr(exc))

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)
            assert not any(thread.is_alive() for thread in threads), "threads did not finish"
            assert errors == [], errors
            assert results == ["并发解析"] * 8, results
            assert legado_rules._HTML_DEPS_LOADED is True
            assert legado_rules.BeautifulSoup is not None
            assert "bs4" in sys.modules
            assert "lxml" in sys.modules
            assert "py_mini_racer" in sys.modules
            print(json.dumps({"parsed": len(results)}))
            """
            % (_HEAVY,)
        )
        self.assertEqual(result, {"parsed": 8})


class OnlineBooksStoreLazyUnitTests(unittest.TestCase):
    def _store_with_source(self, root: Path) -> LegadoSourceStore:
        data_dir = root / "online_books"
        data_dir.mkdir(parents=True, exist_ok=True)
        store = LegadoSourceStore(data_dir)
        payload = {
            "version": 1,
            "sources": [
                {
                    "source_id": "unit",
                    "url": "https://unit.example.test",
                    "name": "单元测试源",
                    "enabled": True,
                    "raw": {
                        "bookSourceUrl": "https://unit.example.test",
                        "bookSourceName": "单元测试源",
                    },
                }
            ],
        }
        store.path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return store

    def test_constructor_is_side_effect_free_and_does_not_cache_absence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = LegadoSourceStore(root / "online_books")
            self.assertFalse(store._loaded)
            self.assertEqual(store._records, {})
            self.assertFalse(store.path.exists())

            # The first real read must notice a file written after construction.
            store.path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "sources": [
                            {
                                "source_id": "late",
                                "url": "https://late.example.test",
                                "raw": {"bookSourceUrl": "https://late.example.test"},
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            self.assertEqual(store.stats()["total"], 1)
            self.assertIsNotNone(store.get_source("late"))

    def test_all_public_reads_share_one_load_and_survive_corrupt_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store_with_source(Path(tmp))
            with mock.patch.object(store, "_load", wraps=store._load) as load:
                self.assertEqual(store.stats()["total"], 1)
                self.assertEqual([r.source_id for r in store.query_sources()], ["unit"])
                self.assertEqual(store.groups(), [])
                self.assertIsNotNone(store.get_source("unit"))
                self.assertEqual(load.call_count, 1)

            corrupt = LegadoSourceStore(Path(tmp) / "corrupt")
            corrupt.path.parent.mkdir(parents=True, exist_ok=True)
            corrupt.path.write_text("{broken json", encoding="utf-8")
            self.assertEqual(corrupt.stats()["total"], 0)
            self.assertEqual(corrupt.query_sources(), [])
            self.assertEqual(corrupt._records, {})


if __name__ == "__main__":
    unittest.main()
