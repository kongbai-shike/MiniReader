# -*- coding: utf-8 -*-
"""Task 10: Legado bulk management, multithread validation and cleanup."""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from minireader.plugins.builtin.online_books import OnlineBooksPlugin
from minireader.plugins.builtin.online_books.legado_store import (
    LegadoSourceStore,
)
from minireader.qt import QApplication, Qt
from minireader.plugins.builtin.online_books.ui.legado_sources_widget import (
    PAGE_SIZE,
    _LEGADO_ORPHAN_THREADS,
    LegadoSourcesWidget,
)


def _make_source() -> dict:
    from tests.test_legado_sources import make_source

    return make_source()


class _HostContext:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.entries: list[tuple] = []
        self.messages: list[tuple] = []
        self.theme_callbacks: list = []

    def get_data_dir(self) -> Path:
        return self.data_dir

    def register_entry(self, entry_id, label, tooltip, callback) -> None:
        self.entries.append((entry_id, label, tooltip, callback))

    def unregister_entries(self) -> None:
        self.entries.clear()

    def show_message(self, title: str, message: str, level: str = "info") -> None:
        self.messages.append((title, message, level))

    def on_theme_changed(self, callback) -> None:
        self.theme_callbacks.append(callback)

    def open_book(self, _book) -> None:
        return None


def _source(url: str, name: str, group: str = "", **extra) -> dict:
    source = _make_source()
    source.update(bookSourceUrl=url, bookSourceName=name, bookSourceGroup=group)
    source.update(extra)
    return source


def _local_source(base: str, name: str, *, bad: bool = False, enabled: bool = True) -> dict:
    source = _make_source()
    source["bookSourceUrl"] = base + ("/bad-root" if bad else "")
    source["bookSourceName"] = name
    source["bookSourceGroup"] = "本地"
    source["searchUrl"] = (
        "/missing?q={{key}}" if bad else "/s?q={{key}}&page={{page}}"
    )
    source["enabled"] = enabled
    return source


def _local_legado_server():
    """Import lazily: test_legado_extended itself imports test_legado_sources."""
    from tests.test_legado_extended import local_legado_server

    return local_legado_server()


class _PluginCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory(prefix="mr-legado-t10-")
        self.addCleanup(self._cleanup_tmp)
        self.data_dir = Path(self._tmp.name) / "plugin-data"
        self.ctx = _HostContext(self.data_dir)
        self.plugin = OnlineBooksPlugin()
        self.plugin.on_load(self.ctx)
        self.plugin.on_enable()
        self.addCleanup(self._unload_plugin)

    def _cleanup_tmp(self) -> None:
        self._tmp.cleanup()

    def _unload_plugin(self) -> None:
        try:
            self.plugin.on_unload()
        except Exception:
            pass

    @property
    def manager(self):
        manager = self.plugin.channel_manager
        self.assertIsNotNone(manager)
        return manager

    @property
    def store(self) -> LegadoSourceStore:
        return self.manager.legado_store

    @property
    def adapter(self):
        adapter = self.manager.get_adapter("legado")
        self.assertIsNotNone(adapter)
        return adapter

    def import_sources(self, sources: list[dict], *, default_enabled: bool = False):
        return self.plugin.import_legado_text(
            json.dumps(sources, ensure_ascii=False),
            default_enabled=default_enabled,
        )

    def all_ids(self) -> list[str]:
        return [
            r.source_id
            for r in self.plugin.list_legado_sources(offset=0, limit=None)
        ]


class LegadoBulkStoreTests(_PluginCase):
    def test_error_only_and_mark_checked_batch_single_persist(self) -> None:
        self.import_sources(
            [_source("https://a.test", "甲"), _source("https://b.test", "乙")]
        )
        ids = self.all_ids()
        self.assertEqual(len(ids), 2)
        store = self.store
        with mock.patch.object(store, "_persist", wraps=store._persist) as persist:
            changed = store.mark_checked_batch(
                {ids[0]: "搜索超时", ids[1]: "", "lg_missing": "不存在"},
                checked_at=1234.5,
            )
        self.assertEqual(changed, 2)
        self.assertEqual(persist.call_count, 1)
        errors = self.plugin.list_legado_sources(error_only=True, limit=None)
        self.assertEqual([r.source_id for r in errors], [ids[0]])
        self.assertEqual(errors[0].last_error, "搜索超时")
        self.assertEqual(errors[0].last_checked_at, 1234.5)
        self.assertEqual(store.get_source(ids[1]).last_error, "")
        self.assertEqual(store.get_source(ids[1]).last_checked_at, 1234.5)

        # Batch persistence survives a reopen and clearing an error removes it
        # from the error-only view.
        reopened = LegadoSourceStore(self.data_dir)
        try:
            self.assertEqual(reopened.get_source(ids[0]).last_error, "搜索超时")
            self.assertEqual(reopened.get_source(ids[0]).last_checked_at, 1234.5)
        finally:
            reopened.close()
        self.assertTrue(
            store.mark_checked(ids[0], error="", checked_at=2222.0)
        )
        self.assertEqual(
            self.plugin.list_legado_sources(error_only=True, limit=None), []
        )

    def test_batch_enable_reject_missing_reset_error_filters_precedence(self) -> None:
        sources = [_source(f"https://s{i}.test", f"源{i}") for i in range(3)]
        self.import_sources(sources)
        ids = self.all_ids()
        store = self.store
        self.store.mark_checked(ids[0], error="坏书源")
        result = self.plugin.batch_set_legado_enabled(
            [ids[0], ids[1], ids[1], "lg_missing"], True
        )
        self.assertEqual(result["updated"], 2)
        self.assertEqual(result["missing"], ["lg_missing"])
        self.assertEqual(result["rejected"], [])
        # Enabling a previously broken source clears its stale error.
        self.assertEqual(store.get_source(ids[0]).last_error, "")
        self.assertTrue(store.get_source(ids[1]).enabled)
        self.assertFalse(store.get_source(ids[2]).enabled)
        self.assertEqual(
            self.plugin.list_legado_sources(enabled_only=True, limit=None)[0].source_id,
            ids[0],
        )

        # Disabling keeps the error; JS-unsupported records reject enabling.
        store.mark_checked(ids[0], error="再次失败")
        plugin_result = self.plugin.batch_set_legado_enabled([ids[0]], False)
        self.assertEqual(plugin_result["updated"], 1)
        rec0 = store.get_source(ids[0])
        self.assertFalse(rec0.enabled)
        self.assertEqual(rec0.last_error, "再次失败")
        rec2 = store.get_source(ids[2])
        rec2.supports_js = False
        rec2.uses_js = True
        rejected = store.batch_set_enabled([ids[2]], True)
        self.assertEqual(rejected["rejected"], [ids[2]])
        self.assertFalse(store.get_source(ids[2]).enabled)

        # error_only combines with enabled_only and keyword filters.
        store.mark_checked(ids[1], error="也失败")
        errors = self.plugin.list_legado_sources(
            error_only=True, enabled_only=True, keyword="源1", limit=None
        )
        self.assertEqual([r.source_id for r in errors], [ids[1]])
        stats = self.plugin.legado_stats()
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["enabled"], 1)

    def test_reorder_group_export_roundtrip_and_remove_selected(self) -> None:
        names = ["甲", "乙", "丙", "丁", "戊"]
        sources = [
            _source(f"https://r{i}.test", f"{name}源", "旧组")
            for i, name in enumerate(names)
        ]
        self.import_sources(sources)
        ids = self.all_ids()

        self.assertEqual(self.plugin.move_legado_sources_top([ids[3], "x", ids[1]]), 2)
        self.assertEqual(self.all_ids(), [ids[1], ids[3], ids[0], ids[2], ids[4]])
        self.assertEqual(self.plugin.move_legado_sources_bottom([ids[0], ids[4]]), 2)
        self.assertEqual(self.all_ids(), [ids[1], ids[3], ids[2], ids[0], ids[4]])
        self.assertEqual(self.plugin.move_legado_sources_top(["missing"]), 0)
        self.assertEqual(self.plugin.move_legado_sources_bottom(["missing"]), 0)
        self.assertEqual(self.all_ids(), [ids[1], ids[3], ids[2], ids[0], ids[4]])

        self.assertEqual(
            self.plugin.set_legado_sources_group([ids[3], ids[0], "missing"], " 新组 "),
            2,
        )
        self.assertEqual(self.store.get_source(ids[3]).group, "新组")
        self.assertEqual(self.store.get_source(ids[3]).raw["bookSourceGroup"], "新组")
        self.assertEqual(self.store.get_source(ids[0]).group, "新组")
        self.assertEqual(self.store.get_source(ids[1]).group, "旧组")
        self.assertIn("新组", self.plugin.legado_source_groups())

        exported_text = self.plugin.export_legado_sources_json(
            [ids[4], ids[3], ids[4], "missing"]
        )
        exported = json.loads(exported_text)
        self.assertEqual(
            [item["bookSourceName"] for item in exported], ["戊源", "丁源"]
        )
        self.assertEqual(exported[1]["bookSourceGroup"], "新组")
        self.assertIn("戊源", exported_text)
        fresh = LegadoSourceStore(Path(self._tmp.name) / "reimport")
        try:
            summary = fresh.import_from_text(exported_text, default_enabled=False)
            self.assertEqual(summary["added"], 2)
            self.assertEqual(
                [r.name for r in fresh.query_sources(limit=None)], ["戊源", "丁源"]
            )
        finally:
            fresh.close()

        self.assertEqual(
            self.plugin.remove_legado_sources([ids[3], ids[0], ids[3]]), 2
        )
        self.assertEqual(self.all_ids(), [ids[1], ids[2], ids[4]])
        self.assertIsNone(self.plugin.get_legado_source(ids[3]))


class LegadoBatchValidationTests(_PluginCase):
    def test_real_http_batch_mixed_results_atomic_marks_and_progress(self) -> None:
        with _local_legado_server() as (base, _server):
            sources = [
                _local_source(base, "本地好源"),
                _local_source(base, "本地坏源", bad=True),
                _local_source(base, "不支持源"),
            ]
            sources[2]["bookSourceUrl"] = base + "/unsupported-root"
            self.import_sources(sources, default_enabled=True)
            ids = self.all_ids()
            self.assertEqual(len(ids), 3)
            store = self.store
            store.get_source(ids[2]).supports_js = False
            store.get_source(ids[2]).uses_js = True
            before = {sid: store.get_source(sid).last_checked_at for sid in ids}
            events: list[dict] = []

            def progress(payload):
                events.append(dict(payload))
                if len(events) == 1:
                    raise AssertionError("listener bug must be isolated")

            with mock.patch.object(store, "_persist", wraps=store._persist) as persist:
                summary = self.plugin.batch_test_legado_sources(
                    ids + [ids[0], "lg_missing"],
                    keyword="stars",
                    max_workers=3,
                    progress_cb=progress,
                )
            self.assertEqual(persist.call_count, 1)
            self.assertEqual(summary["total"], 4)
            self.assertEqual(summary["completed"], 4)
            self.assertEqual(summary["passed"], 1)
            self.assertEqual(summary["failed"], 2)
            self.assertEqual(summary["unsupported"], 1)
            self.assertFalse(summary["cancelled"])
            self.assertEqual(summary["passed_ids"], [ids[0]])
            self.assertEqual(summary["failed_ids"], [ids[1], "lg_missing"])
            self.assertEqual(summary["unsupported_ids"], [ids[2]])
            self.assertEqual(
                [item["source_id"] for item in summary["results"]],
                [*ids, "lg_missing"],
            )
            self.assertEqual(summary["results"][0]["status"], "ok")
            self.assertEqual(summary["results"][0]["name"], "本地好源")
            self.assertGreater(summary["results"][0]["content_length"], 0)
            self.assertEqual(summary["results"][1]["status"], "error")
            self.assertTrue(summary["results"][1]["error"])
            self.assertEqual(summary["results"][2]["status"], "unsupported")
            self.assertEqual(summary["results"][3]["status"], "error")
            self.assertIn("不存在", summary["results"][3]["error"])
            self.assertEqual(len(events), 4)
            for event in events:
                self.assertTrue(
                    {
                        "completed", "total", "passed", "failed", "unsupported",
                        "source_id", "name", "ok", "status", "error", "elapsed_ms",
                    }.issubset(event)
                )
            self.assertEqual([e["completed"] for e in events], [1, 2, 3, 4])
            self.assertEqual(events[-1]["total"], 4)

            good = store.get_source(ids[0])
            bad = store.get_source(ids[1])
            unsupported = store.get_source(ids[2])
            self.assertEqual(good.last_error, "")
            self.assertTrue(bad.last_error)
            self.assertGreater(good.last_checked_at, before[ids[0]])
            self.assertEqual(bad.last_checked_at, good.last_checked_at)
            self.assertEqual(unsupported.last_checked_at, before[ids[2]])
            self.assertEqual(
                [r.source_id for r in self.plugin.list_legado_sources(error_only=True, limit=None)],
                [ids[1]],
            )

    def test_batch_uses_per_source_check_keyword_and_bounded_workers(self) -> None:
        sources = [
            _source(f"https://k{i}.test", f"源{i}", checkKeyWord=f"关键词{i}")
            for i in range(4)
        ]
        sources[3].pop("checkKeyWord")
        self.import_sources(sources)
        ids = self.all_ids()
        seen: list[tuple[str, str, bool]] = []
        lock = threading.Lock()
        active = 0
        peak = 0
        two_running = threading.Event()

        def fake(sid, keyword, *, persist=True):
            nonlocal active, peak
            with lock:
                self.assertFalse(persist)
                seen.append((sid, keyword, persist))
                active += 1
                peak = max(peak, active)
                if active >= 2:
                    two_running.set()
            two_running.wait(3)
            time.sleep(0.02)
            with lock:
                active -= 1
            if sid == ids[1]:
                raise RuntimeError("模拟失败")
            return {
                "ok": True, "source_id": sid, "name": f"来源{sid}",
                "status": "ok", "error": "", "elapsed_ms": 5,
            }

        progress: list[dict] = []
        with mock.patch.object(self.adapter, "_test_source_impl", side_effect=fake):
            summary = self.adapter.batch_test_sources(
                ids,
                keyword="",
                max_workers=2,
                progress_cb=progress.append,
            )
            again = self.adapter.batch_test_sources(
                [ids[0], ids[2]], keyword="统一词", max_workers=2
            )
        self.assertTrue(two_running.is_set())
        self.assertEqual(peak, 2)
        self.assertEqual(summary["passed"], 3)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["failed_ids"], [ids[1]])
        self.assertIn("模拟失败", summary["results"][1]["error"])
        self.assertEqual(len(progress), 4)
        expected_keywords = {ids[0]: "关键词0", ids[1]: "关键词1", ids[2]: "关键词2", ids[3]: "测试"}
        for sid, keyword, _persist in seen[:4]:
            self.assertEqual(keyword, expected_keywords[sid])
        self.assertEqual([k for _s, k, _p in seen[4:]], ["统一词", "统一词"])
        self.assertEqual(again["passed"], 2)
        # Only the deliberately raising source carries an error; every record
        # was checked once (the side-effect fake above did not persist).
        records = self.store.query_sources(limit=None)
        self.assertEqual(
            {r.source_id: r.last_error for r in records if r.last_error},
            {ids[1]: "模拟失败"},
        )
        self.assertTrue(all(r.last_checked_at for r in records))

    def test_batch_cancel_event_skips_unstarted_and_waits_inflight(self) -> None:
        self.import_sources(
            [_source(f"https://c{i}.test", f"取消源{i}") for i in range(4)]
        )
        ids = self.all_ids()
        cancel = threading.Event()
        entered = threading.Event()
        release = threading.Event()
        started: list[str] = []
        lock = threading.Lock()
        seen_cancel: list[bool] = []

        def fake(sid, _keyword, *, persist=True):
            self.assertFalse(persist)
            with lock:
                started.append(sid)
            entered.set()
            release.wait(3)
            return {
                "ok": True, "source_id": sid, "name": "正在收尾",
                "status": "ok", "error": "", "elapsed_ms": 1,
            }

        outcome: dict = {}

        def run():
            outcome.update(self.plugin.batch_test_legado_sources(
                ids, max_workers=1, cancel_event=cancel,
                progress_cb=lambda p: None,
            ))

        with mock.patch.object(self.adapter, "_test_source_impl", side_effect=fake):
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(3))
            self.assertEqual(started, [ids[0]])
            cancel.set()
            time.sleep(0.05)
            self.assertTrue(worker.is_alive())
            release.set()
            worker.join(timeout=4)
            self.assertFalse(worker.is_alive())
            self.assertEqual(started, [ids[0]])
        self.assertTrue(outcome["cancelled"])
        self.assertEqual(outcome["total"], 4)
        self.assertEqual(outcome["completed"], 1)
        self.assertEqual(outcome["passed"], 1)
        self.assertEqual(len(outcome["results"]), 1)
        self.assertEqual(
            [r for r in self.store.query_sources(limit=None) if r.last_checked_at],
            [self.store.get_source(ids[0])],
        )

        # An event set before submission dispatches no job at all.
        cancel.set()
        with mock.patch.object(self.adapter, "_test_source_impl", side_effect=fake):
            preset = self.adapter.batch_test_sources(ids, max_workers=4, cancel_event=cancel)
        self.assertTrue(preset["cancelled"])
        self.assertEqual(preset["completed"], 0)
        self.assertEqual(preset["cancelled"], True)
        self.assertEqual(preset["results"], [])
        self.assertEqual(started, [ids[0]])
        self.assertEqual(
            self.adapter.batch_test_sources([], max_workers=4)["total"], 0
        )
        self.assertEqual(seen_cancel, [])


class LegadoBulkWidgetTests(_PluginCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        super().setUp()
        self.widget: LegadoSourcesWidget | None = None
        self._import_base_batch(self._base_sources())
        self._make_widget()

    @staticmethod
    def _base_sources() -> list[dict]:
        return [
            _source("https://ui-a.test", "甲源", "一组"),
            _source("https://ui-b.test", "乙源", "一组"),
            _source("https://ui-c.test", "丙源", "二组"),
            _source("https://ui-d.test", "丁源", "二组"),
            _source("https://ui-e.test", "戊源", "三组"),
        ]

    def _import_base_batch(self, sources: list[dict], *, default_enabled=False):
        return self.import_sources(sources, default_enabled=default_enabled)

    def _make_widget(self) -> None:
        self.widget = LegadoSourcesWidget(self.plugin)
        self.widget.resize(1100, 720)
        self.widget.show()
        self._app.processEvents()
        self.widget.reload_sources()
        self._app.processEvents()

    def _pump(self) -> None:
        self._app.processEvents()

    def _wait(self, predicate, *, timeout: float = 8.0, msg: str = "condition") -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._app.processEvents()
            if predicate():
                self._app.processEvents()
                return
            time.sleep(0.01)
        self.fail(f"timed out waiting for {msg}")

    def _row_for(self, sid: str) -> int:
        for row in range(self.widget.source_list.count()):
            item = self.widget.source_list.item(row)
            if str(item.data(Qt.UserRole)) == sid:
                return row
        return -1

    def _check_rows(self, rows: list[int]) -> None:
        for row in rows:
            item = self.widget.source_list.item(row)
            item.setCheckState(Qt.Checked)
        self._pump()

    def _check_names(self, names: list[str]) -> list[str]:
        wanted: list[str] = []
        for row in range(self.widget.source_list.count()):
            item = self.widget.source_list.item(row)
            if any(name in item.text() for name in names):
                item.setCheckState(Qt.Checked)
                wanted.append(str(item.data(Qt.UserRole)))
        self._pump()
        return wanted

    def _checked_rows(self) -> list[str]:
        rows = []
        for row in range(self.widget.source_list.count()):
            item = self.widget.source_list.item(row)
            if item.checkState() == Qt.Checked:
                rows.append(str(item.data(Qt.UserRole)))
        return rows

    def _wait_threads(self, widget=None, timeout: float = 10.0) -> None:
        target = widget or self.widget
        self._wait(
            lambda: not target._threads and not _LEGADO_ORPHAN_THREADS
            and not target._batch_running,
            timeout=timeout,
            msg="Legado worker threads to stop",
        )

    def tearDown(self) -> None:
        try:
            widget = self.widget
            if widget is not None:
                self._wait(
                    lambda: not widget._batch_running and not _LEGADO_ORPHAN_THREADS,
                    timeout=8.0,
                    msg="batch cleanup before tearDown",
                )
                if not widget._closed:
                    widget.shutdown()
                widget.close()
                widget.deleteLater()
            self._app.processEvents()
            deadline = time.monotonic() + 5
            while _LEGADO_ORPHAN_THREADS and time.monotonic() < deadline:
                self._app.processEvents()
                time.sleep(0.01)
            self._app.processEvents()
        finally:
            pass

    @property
    def ids(self) -> list[str]:
        return self.all_ids()

    def test_multiselect_invert_range_cross_page_and_clear(self) -> None:
        widget = self.widget
        ids = self.ids
        self.assertEqual(widget.checked_ids, set())
        self.assertEqual(widget.selection_label.text(), "已选 0 条")
        self.assertFalse(widget.enable_selected_btn.isEnabled())
        self.assertFalse(widget.batch_test_btn.isEnabled())

        # Real itemChanged signal feeds the cross-page set.
        widget.source_list.item(0).setCheckState(Qt.Checked)
        self.assertEqual(widget.checked_ids, {ids[0]})
        self.assertIn("已选 1 条", widget.selection_label.text())
        self.assertTrue(widget.enable_selected_btn.isEnabled())
        widget.source_list.item(1).setCheckState(Qt.Checked)
        widget.source_list.item(1).setCheckState(Qt.Unchecked)
        self.assertEqual(widget.checked_ids, {ids[0]})

        self.assertEqual(widget.select_all_page(), 4)
        self.assertEqual(widget.checked_ids, set(ids))
        self.assertEqual(self._checked_rows(), ids)
        self.assertEqual(widget.selection_label.text(), "已选 5 条")
        widget.clear_selection()
        self.assertEqual(widget.checked_ids, set())
        self.assertEqual(self._checked_rows(), [])
        self.assertEqual(widget.selection_label.text(), "已选 0 条")

        self.assertEqual(widget.invert_page_selection(), 5)
        self.assertEqual(widget.checked_ids, set(ids))
        self.assertEqual(widget.invert_page_selection(), 5)
        self.assertEqual(widget.checked_ids, set())

        selected = widget.select_range(1, 3)
        self.assertEqual(selected, ids[1:4])
        self.assertEqual(widget.checked_ids, set(ids[1:4]))
        self.assertEqual(self._checked_rows(), ids[1:4])
        widget.clear_selection()
        # select_all_filtered walks across all filtered records.
        widget.select_all_filtered()
        self.assertEqual(widget.checked_ids, set(ids))

        # Cross-page persistent checks: add hundreds of records and move page.
        bulk = [
            _source(f"https://bulk-ui-{i:03d}.test", f"分页源{i:03d}", "分页")
            for i in range(PAGE_SIZE + 7)
        ]
        self.import_sources(bulk)
        widget.reload_sources()
        self._pump()
        self.assertEqual(widget.source_list.count(), PAGE_SIZE)
        page_one = list(widget._page_ids())
        self.assertEqual(len(page_one), PAGE_SIZE)
        widget.select_all_page()
        self.assertEqual(widget.checked_ids, set(page_one))
        widget._on_next_page()
        self._pump()
        self.assertEqual(widget.source_list.count(), 7 + 5)  # base + remainder
        self.assertNotEqual(set(widget._page_ids()), set(page_one))
        widget.select_all_page()
        self.assertEqual(widget.checked_ids, set(page_one) | set(widget._page_ids()))
        widget._on_prev_page()
        self._pump()
        self.assertEqual(widget.source_list.count(), PAGE_SIZE)
        self.assertTrue(all(
            widget.source_list.item(row).checkState() == Qt.Checked
            for row in range(widget.source_list.count())
        ))
        widget.clear_selection()
        self.assertEqual(widget.checked_ids, set())

    def test_bulk_enable_disable_reorder_group_delete_and_export(self) -> None:
        widget = self.widget
        ids = self.ids
        self._check_rows([0, 1, 2])
        self.assertEqual(widget.checked_ids, set(ids[:3]))
        widget.enable_selected_btn.click()
        self._pump()
        self.assertIn("已启用所选书源 3 个", widget.status_label.text())
        self.assertTrue(self.store.get_source(ids[0]).enabled)
        self.assertTrue(self.store.get_source(ids[2]).enabled)
        self.assertFalse(self.store.get_source(ids[3]).enabled)
        self.assertEqual(widget.checked_ids, set(ids[:3]))

        widget.source_list.item(0).setCheckState(Qt.Unchecked)
        self._pump()
        self.assertEqual(widget.checked_ids, {ids[1], ids[2]})
        widget.disable_selected_btn.click()
        self._pump()
        self.assertIn("已禁用所选书源 2 个", widget.status_label.text())
        self.assertTrue(self.store.get_source(ids[0]).enabled)
        self.assertFalse(self.store.get_source(ids[1]).enabled)
        self.assertFalse(self.store.get_source(ids[2]).enabled)

        # Put two rows first, then move selected rows to the bottom.
        self.store.move_sources_top([ids[3], ids[4]])
        widget.reload_sources()
        self._pump()
        self.assertEqual(widget._page_ids()[:2], [ids[3], ids[4]])
        self.assertEqual(widget.checked_ids, {ids[1], ids[2]})
        widget.move_top_btn.click()
        self._pump()
        self.assertIn("置顶", widget.status_label.text())
        self.assertEqual(self.all_ids()[:2], [ids[1], ids[2]])
        self.assertEqual(widget._page_ids()[:2], [ids[1], ids[2]])
        widget.move_bottom_btn.click()
        self._pump()
        self.assertIn("置底", widget.status_label.text())
        self.assertEqual(self.all_ids()[-2:], [ids[1], ids[2]])
        self.assertEqual(widget._page_ids()[-2:], [ids[1], ids[2]])

        with mock.patch(
            "minireader.plugins.builtin.online_books.ui.legado_sources_widget.QInputDialog.getText",
            return_value=("新分组", True),
        ) as ask:
            widget.group_selected_btn.click()
            self._pump()
        ask.assert_called_once()
        self.assertIn("新分组", widget.status_label.text())
        self.assertEqual(self.store.get_source(ids[1]).group, "新分组")
        self.assertEqual(self.store.get_source(ids[2]).group, "新分组")
        self.assertEqual(self.store.get_source(ids[0]).group, "一组")

        export_path = Path(self._tmp.name) / "out" / "selected.json"
        with mock.patch(
            "minireader.plugins.builtin.online_books.ui.legado_sources_widget.QFileDialog.getSaveFileName",
            return_value=(str(export_path), "JSON"),
        ) as dialog:
            widget.export_selected_btn.click()
            self._pump()
        dialog.assert_called_once()
        self.assertTrue(export_path.exists())
        payload = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [item["bookSourceName"] for item in payload], ["乙源", "丙源"]
        )
        self.assertEqual(payload[0]["bookSourceGroup"], "新分组")
        check_store = LegadoSourceStore(Path(self._tmp.name) / "export-check")
        try:
            self.assertEqual(
                check_store.import_from_text(
                    export_path.read_text(encoding="utf-8")
                )["added"],
                2,
            )
        finally:
            check_store.close()
        self.assertIn("已导出所选 2 条书源", widget.status_label.text())

        # The popup dialog cancel path writes nothing and reports cancellation.
        with mock.patch(
            "minireader.plugins.builtin.online_books.ui.legado_sources_widget.QFileDialog.getSaveFileName",
            return_value=("", ""),
        ):
            self.assertEqual(widget.export_selected(), "")
        self.assertIn("已取消导出", widget.status_label.text())
        forced = Path(self._tmp.name) / "direct.json"
        self.assertEqual(widget.export_selected(path=forced), str(forced))
        self.assertEqual(len(json.loads(forced.read_text(encoding="utf-8"))), 2)

        # Deleting selected requires two clicks; changing selection resets.
        widget.delete_selected_btn.click()
        self._pump()
        self.assertEqual(widget.delete_selected_btn.text(), "确认删除(2)？")
        self.assertIn("确认删除(2)？", widget.status_label.text())
        self.assertEqual(len(self.all_ids()), 5)
        widget.source_list.item(0).setCheckState(Qt.Checked)
        self._pump()
        self.assertEqual(widget.delete_selected_btn.text(), "删除所选")
        self.assertEqual(len(self.all_ids()), 5)
        widget.delete_selected_btn.click()
        self.assertEqual(widget.delete_selected_btn.text(), "确认删除(3)？")
        widget.delete_selected_btn.click()
        self._pump()
        self.assertIn("已删除所选 3 条", widget.status_label.text())
        self.assertEqual(self.all_ids(), [ids[4], ids[0]])
        self.assertEqual(widget.checked_ids, set())
        self.assertEqual(widget.delete_selected_btn.text(), "删除所选")
        self.assertEqual(widget.source_list.count(), 2)

    def test_error_only_cleanup_and_group_cancel_and_invalid(self) -> None:
        widget = self.widget
        ids = self.ids
        # Enable all then mark the first two as failed.
        self.store.batch_set_enabled(ids, True)
        self.store.mark_checked_batch({ids[0]: "连接失败：0", ids[1]: "超时：1"})
        widget.reload_sources()
        self._pump()
        self.assertEqual(widget.source_list.count(), 5)
        widget.error_only_checkbox.setChecked(True)
        self._pump()
        self.assertEqual(widget.source_list.count(), 2)
        self.assertEqual(set(widget._page_ids()), {ids[0], ids[1]})
        self.assertEqual(widget.stats_label.text().count("已启用：5"), 1)

        # Disabling abnormal sources is a reversible one-click cleanup.
        widget.disable_errors_btn.click()
        self._pump()
        self.assertIn("已禁用全部异常源 2 条", widget.status_label.text())
        self.assertFalse(self.store.get_source(ids[0]).enabled)
        self.assertFalse(self.store.get_source(ids[1]).enabled)
        self.assertTrue(self.store.get_source(ids[2]).enabled)
        self.assertEqual(widget.disable_errors_btn.text(), "禁用全部异常源")
        self.assertEqual(widget.source_list.count(), 2)

        widget.delete_errors_btn.click()
        self.assertEqual(widget.delete_errors_btn.text(), "确认删除异常(2)？")
        self.assertEqual(len(self.all_ids()), 5)
        widget.delete_errors_btn.click()
        self._pump()
        self.assertIn("已删除全部异常源 2 条", widget.status_label.text())
        self.assertEqual(self.all_ids(), ids[2:])
        self.assertEqual(widget.source_list.count(), 0)
        self.assertEqual(widget.delete_errors_btn.text(), "删除全部异常源")
        self.assertEqual(widget.checked_ids, set())

        # No abnormal records -> no confirmation arm.
        widget.delete_errors_btn.click()
        self.assertIn("当前没有异常书源", widget.status_label.text())
        self.assertEqual(widget.delete_errors_btn.text(), "删除全部异常源")
        widget.disable_errors_btn.click()
        self.assertIn("当前没有异常书源", widget.status_label.text())

        widget.error_only_checkbox.setChecked(False)
        self._pump()
        self.assertEqual(widget.source_list.count(), 3)
        # Group cancel keeps original groups and selection.
        self._check_rows([0, 1])
        with mock.patch(
            "minireader.plugins.builtin.online_books.ui.legado_sources_widget.QInputDialog.getText",
            return_value=("不应写入", False),
        ):
            widget.group_selected_btn.click()
            self._pump()
        self.assertIn("已取消批量分组", widget.status_label.text())
        self.assertEqual(self.store.get_source(ids[2]).group, "二组")
        self.assertEqual(self.store.get_source(ids[3]).group, "二组")
        # Action buttons with no selection are safe and guide the user.
        widget.clear_selection()
        self._pump()
        self.assertFalse(widget.batch_test_btn.isEnabled())
        self.assertEqual(widget.start_batch_test(), "")
        self.assertIn("请先勾选要校验的书源", widget.status_label.text())
        self.assertFalse(widget.stop_batch_test())

    def test_real_http_ui_batch_progress_filter_and_cleanup(self) -> None:
        widget = self.widget
        with _local_legado_server() as (base, server):
            sources = [
                _local_source(base, "本地好源"),
                _local_source(base, "本地坏源", bad=True),
            ]
            self.import_sources(sources, default_enabled=True)
            widget.reload_sources()
            self._pump()
            checked = self._check_names(["本地好源", "本地坏源"])
            self.assertEqual(len(checked), 2)
            good_id, bad_id = checked

            original = self.adapter._test_source_impl

            def slowed(sid, keyword, *, persist=True):
                time.sleep(0.08)
                return original(sid, keyword, persist=persist)

            observed: list[str] = []
            with mock.patch.object(self.adapter, "_test_source_impl", side_effect=slowed):
                widget.batch_test_btn.click()
                self._pump()
                self.assertTrue(widget._batch_running)
                self.assertFalse(widget.batch_test_btn.isEnabled())
                self.assertTrue(widget.stop_batch_test_btn.isEnabled())
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline and (
                    widget._batch_running or widget._threads
                ):
                    self._app.processEvents()
                    text = widget.status_label.text()
                    if text and text not in observed:
                        observed.append(text)
                    time.sleep(0.005)
                self._wait(
                    lambda: not widget._batch_running and not widget._threads,
                    timeout=8, msg="UI batch completion",
                )
            texts = "\n".join(observed)
            self.assertIn("正在校验", texts)
            self.assertTrue(any("正常" in text for text in observed))
            self.assertIn("校验完成：完成 2/2", widget.status_label.text())
            self.assertIn("正常 1", widget.status_label.text())
            self.assertIn("异常 1", widget.status_label.text())
            self.assertFalse(widget.stop_batch_test_btn.isEnabled())
            self.assertTrue(widget.batch_test_btn.isEnabled())
            self.assertEqual(widget.enable_selected_btn.isEnabled(), True)
            self.assertTrue(self.store.get_source(good_id).last_error == "")
            self.assertTrue(self.store.get_source(bad_id).last_error)
            self.assertTrue(self.store.get_source(good_id).enabled)
            self.assertTrue(self.store.get_source(bad_id).enabled)
            requests = [path for method, path, *_ in server.requests]
            self.assertTrue(any(path.startswith("/s?") for path in requests))
            self.assertTrue(any(path.startswith("/missing?") for path in requests))
            path = widget._page_ids()
            errors = [path.index(good_id), path.index(bad_id)]
            self.assertEqual(errors, [len(path) - 2, len(path) - 1])

            # Only abnormal sources remain in the error-only view.
            widget.error_only_checkbox.setChecked(True)
            self._pump()
            self.assertEqual(widget._page_ids(), [bad_id])
            # Disable is immediate and reversible; deletion confirms twice.
            widget.disable_errors_btn.click()
            self._pump()
            self.assertFalse(self.store.get_source(bad_id).enabled)
            self.assertTrue(self.store.get_source(good_id).enabled)
            widget.delete_errors_btn.click()
            widget.delete_errors_btn.click()
            self._pump()
            self.assertIsNone(self.store.get_source(bad_id))
            self.assertIsNotNone(self.store.get_source(good_id))
            self.assertEqual(widget.source_list.count(), 0)
            self.assertEqual(widget.stats_label.text().count("已启用：1"), 1)

    def test_shutdown_cancels_running_batch_and_ignores_late_progress(self) -> None:
        widget = self.widget
        ids = self.ids
        self._check_rows([0, 1, 2])
        entered = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def slow(sid, _keyword, *, persist=True):
            self.assertFalse(persist)
            calls.append(sid)
            entered.set()
            release.wait(4)
            return {
                "ok": True, "source_id": sid, "name": "迟到结果",
                "status": "ok", "error": "", "elapsed_ms": 5,
            }

        with mock.patch.object(self.adapter, "_test_source_impl", side_effect=slow):
            token = widget.start_batch_test(ids[:3])
            self.assertTrue(token)
            self.assertTrue(entered.wait(4))
            event = widget._batch_cancel_event
            threads = list(widget._threads.values())
            self.assertIsInstance(event, threading.Event)
            self.assertEqual(len(threads), 1)
            status_before = widget.status_label.text()
            widget.shutdown()
            self.assertTrue(event.is_set())
            self.assertTrue(widget._closed)
            self.assertFalse(widget._batch_running)
            self.assertEqual(widget._threads, {})
            self.assertTrue(widget._tasks == {} and widget._latest == {})
            self.assertIn(threads[0], _LEGADO_ORPHAN_THREADS)
            # A late progress signal from the worker cannot reach the closed widget.
            threads[0].progress.emit(token, {
                "completed": 1, "total": 3, "passed": 2, "failed": 0,
                "source_id": ids[0], "name": "迟到结果",
            })
            self._app.processEvents()
            self.assertEqual(widget.status_label.text(), status_before)
            release.set()
            self._wait(
                lambda: not _LEGADO_ORPHAN_THREADS,
                timeout=6, msg="orphan batch thread after shutdown",
            )
            self._app.processEvents()
            self.assertTrue(calls)
            self.assertEqual(calls[0], ids[0])
            self.assertTrue(set(calls).issubset(set(ids[:3])))
            self.assertEqual(widget.status_label.text(), status_before)
            self.assertEqual(widget.checked_ids, {ids[0], ids[1], ids[2]})
            self.assertFalse(widget.batch_test_btn.isEnabled())
            self.assertFalse(widget.stop_batch_test_btn.isEnabled())
            # Idempotent shutdown and operations after close are harmless.
            widget.shutdown()
            self.assertEqual(widget.start_batch_test(), "")
            self.assertFalse(widget.stop_batch_test())
            self.assertEqual(widget.export_selected(path="ignored.json"), "")
            release.set()

    def test_batch_keyword_input_is_wired_and_explicit_argument_wins(self) -> None:
        widget = self.widget
        field = widget.batch_test_keyword_input
        self.assertEqual(field.objectName(), "LegadoBatchTestKeywordInput")
        self.assertEqual(
            field.placeholderText(),
            "批量关键词（留空用源自带或“测试”，推荐：我）",
        )
        self.assertTrue(field.isClearButtonEnabled())
        with _local_legado_server() as (base, _server):
            self.import_sources([_local_source(base, "关键词本地源")], default_enabled=True)
            widget.reload_sources()
            self._pump()
            checked = self._check_names(["关键词本地源"])
            self.assertEqual(len(checked), 1)
            seen: list[str | None] = []
            original = self.adapter._test_source_impl

            def spy(sid, keyword, *, persist=True):
                seen.append(keyword)
                return original(sid, keyword, persist=persist)

            with mock.patch.object(self.adapter, "_test_source_impl", side_effect=spy):
                field.setText(" 三体 ")
                widget.batch_test_btn.click()
                self._wait(
                    lambda: not widget._batch_running and not widget._threads,
                    timeout=8,
                    msg="keyword batch completion",
                )
                self.assertEqual(seen[-1], "三体")

                field.clear()
                widget.start_batch_test(checked, keyword="显式参数")
                self._wait(
                    lambda: not widget._batch_running and not widget._threads,
                    timeout=8,
                    msg="explicit keyword batch completion",
                )
                self.assertEqual(seen[-1], "显式参数")


if __name__ == "__main__":
    unittest.main()
