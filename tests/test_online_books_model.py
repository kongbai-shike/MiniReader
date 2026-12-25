"""在线电子书内置插件：模型、存储、生命周期与宿主联调测试。

模型/存储/插件生命周期测试不创建 Qt 对象，可在纯无头环境运行；
``OnlineBooksHostIntegrationTests`` 在 offscreen Qt 下验证 MiniWindow 接入。
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PACKAGE = REPO_ROOT / "minireader" / "plugins"
ONLINE_BOOKS_DIR = PLUGIN_PACKAGE / "builtin" / "online_books"


class _TempDirTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="mr-online-books-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)


class _ManualScheduler:
    """同步执行器替身：记录 submit(task, on_done) 直到显式 run_all。"""

    def __init__(self) -> None:
        self.tasks: list[tuple] = []
        self.closed = False

    def submit(self, task, on_done) -> bool:
        if self.closed:
            return False
        self.tasks.append((task, on_done))
        return True

    def shutdown(self, wait: bool = True) -> None:  # noqa: ARG002
        self.closed = True
        self.tasks.clear()

    def run_one(self) -> None:
        task, on_done = self.tasks.pop(0)
        try:
            result = task()
        except BaseException as exc:  # noqa: BLE001 - 模拟执行器上报异常
            on_done(None, exc)
        else:
            on_done(result, None)

    def run_all(self, limit: int = 20) -> None:
        rounds = 0
        while self.tasks and rounds < limit:
            rounds += 1
            self.run_one()


def _meta(**overrides):
    from minireader.plugins.builtin.online_books import OnlineBookMeta

    values = {
        "channel_id": "demo",
        "remote_id": "star-tale",
        "title": "星海试读",
        "author": "测试作者",
    }
    values.update(overrides)
    return OnlineBookMeta(**values)


def _chapters(count: int = 3):
    from minireader.plugins.builtin.online_books import OnlineChapter

    return [
        OnlineChapter(
            chapter_id=f"c{i + 1}",
            title=f"第{i + 1}章 {'启程' if i == 0 else '远航' if i == 1 else '归途'}",
            index=i,
        )
        for i in range(count)
    ]


class OnlineBooksModelTests(_TempDirTest):
    def test_online_book_id_roundtrip_and_validation(self) -> None:
        from minireader.plugins.builtin.online_books import (
            make_online_book_id,
            parse_online_book_id,
        )

        book_id = make_online_book_id("demo", "star-tale")
        self.assertEqual(book_id, "ol:demo:star-tale")
        self.assertEqual(parse_online_book_id(book_id), ("demo", "star-tale"))
        self.assertIsNone(parse_online_book_id("local:not-online"))
        self.assertIsNone(parse_online_book_id("ol:only-channel"))
        self.assertIsNone(parse_online_book_id("ol::remote"))
        self.assertIsNone(parse_online_book_id("ol:channel:"))
        with self.assertRaises(ValueError):
            make_online_book_id("", "remote")
        with self.assertRaises(ValueError):
            make_online_book_id("bad:channel", "remote")
        with self.assertRaises(ValueError):
            make_online_book_id("channel", "")

    def test_metadata_roundtrip_and_invalid_payloads(self) -> None:
        from minireader.plugins.builtin.online_books import OnlineBookMeta

        meta = _meta(
            cover_url="https://example.invalid/cover.jpg",
            category="科幻",
            status="连载中",
            intro="一段星海旅途。",
            latest_chapter="第3章 归途",
            total_chapters=3,
            updated_at="2026-01-01T12:00:00",
        )
        data = meta.to_dict()
        self.assertEqual(data["id"] if "id" in data else meta.id, "ol:demo:star-tale")
        restored = OnlineBookMeta.from_dict(data)
        self.assertEqual(restored, meta)
        self.assertIs(OnlineBookMeta.from_dict(meta), meta)
        # 包装形式（书架条目）也能解析。
        wrapped = OnlineBookMeta.from_dict({"book": data, "added_at": 1.0})
        self.assertEqual(wrapped.id, meta.id)
        self.assertEqual(wrapped.title, meta.title)
        self.assertEqual(restored.updated_at, "2026-01-01T12:00:00")
        self.assertEqual(
            OnlineBookMeta.from_dict(
                {
                    "channel_id": "demo",
                    "remote_id": "star-tale",
                    "title": "星海试读",
                    "update_time": "2026-02-02",
                }
            ).updated_at,
            "2026-02-02",
        )
        for bad in (
            {"remote_id": "x", "title": "缺 channel"},
            {"channel_id": "demo", "title": "缺 remote"},
            {"channel_id": "bad:channel", "remote_id": "x", "title": "非法 channel"},
            {"channel_id": "", "remote_id": "x", "title": "空 channel"},
            {"channel_id": "ol:bad", "remote_id": "x", "title": "带冒号"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    OnlineBookMeta.from_dict(bad)
        with self.assertRaises(TypeError):
            OnlineBookMeta.from_dict(["not", "a", "mapping"])

    def test_chapter_roundtrip(self) -> None:
        from minireader.plugins.builtin.online_books import OnlineChapter

        chapter = OnlineChapter("c1", "第一章", index=0, is_vip=True, updated_at="2026-01-01")
        self.assertEqual(OnlineChapter.from_dict(chapter.to_dict()), chapter)
        self.assertIs(OnlineChapter.from_dict(chapter), chapter)
        alias = OnlineChapter.from_dict({"id": 7, "name": "别名", "is_vip": 1})
        self.assertEqual((alias.chapter_id, alias.title, alias.is_vip), ("7", "别名", True))
        with self.assertRaises(TypeError):
            OnlineChapter.from_dict(123)

    def test_online_book_is_a_public_bookbase_with_lazy_chapters(self) -> None:
        from minireader.core.book_base import BookBase
        from minireader.plugins.builtin.online_books import OnlineBook

        scheduler = _ManualScheduler()
        calls: list[tuple[str, int]] = []
        events: list[tuple[str, int]] = []

        def loader(book, chapter):
            calls.append((book.id, chapter.index))
            return f"正文：{chapter.title}\n" + "星光落在海面上。" * 20

        book = OnlineBook(
            _meta(),
            _chapters(),
            loader=loader,
            scheduler=scheduler,
            on_refresh=lambda b, index: events.append((b.id, index)),
        )
        self.assertIsInstance(book, BookBase)
        self.assertEqual(book.kind, "text")
        self.assertFalse(book.is_local)
        self.assertEqual(book.id, "ol:demo:star-tale")
        self.assertEqual((book.title, book.author), ("星海试读", "测试作者"))
        self.assertEqual(book.chapter_count, 3)
        self.assertEqual([c.title for c in book.chapters], ["第1章 启程", "第2章 远航", "第3章 归途"])
        self.assertEqual(book.chapter(1).chapter_id, "c2")
        self.assertIsNone(book.chapter(9))
        self.assertIn("在线书籍", book.describe())
        self.assertIn("共 3 章", book.describe())
        self.assertIn("在线章节", book.split_summary())
        self.assertIn("星海试读", book.split_summary())

        # 首次访问立即返回占位文本，且只排一次后台任务。
        placeholder = book.chapter_body(0)
        self.assertIn("正在加载章节", placeholder)
        self.assertIn("第1章 启程", placeholder)
        self.assertTrue(book.is_loading(0))
        self.assertEqual(book.pending_indices(), [0])
        self.assertEqual(book.chapter_body(0), placeholder)
        self.assertEqual(len(scheduler.tasks), 1)
        self.assertEqual(calls, [])

        # 完成后写入内存缓存、通知宿主并预取下一章（预取完成不通知）。
        scheduler.run_all()
        self.assertFalse(book.is_loading())
        self.assertEqual(calls, [("ol:demo:star-tale", 0), ("ol:demo:star-tale", 1)])
        self.assertEqual(events, [("ol:demo:star-tale", 0)])
        self.assertTrue(book.chapter_body(0).startswith("正文：第1章 启程"))
        self.assertIsNotNone(book.cached_body(1))
        self.assertIsNone(book.cached_body(2))

        # 翻到已预取的章节直接命中内存缓存。
        chapter_two = book.chapter_body(1)
        self.assertTrue(chapter_two.startswith("正文：第2章 远航"))
        # 缓存命中即时返回，不再触发 on_chapter_loaded（只有后台加载完成才通知）。
        self.assertEqual(events, [("ol:demo:star-tale", 0)])
        self.assertEqual(book.cached_body(1), chapter_two)
        # 越界章节是温和的错误文本，不抛异常。
        self.assertIn("章节不存在", book.chapter_body(99))
        self.assertIn("章节不存在", book.chapter_body("bad"))

    def test_online_book_failure_and_retry(self) -> None:
        from minireader.plugins.builtin.online_books import OnlineBook

        scheduler = _ManualScheduler()
        attempts: list[int] = []
        events: list[int] = []

        def loader(book, chapter):
            attempts.append(chapter.index)
            if len(attempts) == 1:
                raise RuntimeError("模拟网络中断")
            return f"重试成功：{chapter.title}"

        book = OnlineBook(
            _meta(),
            _chapters(2),
            loader=loader,
            scheduler=scheduler,
            on_refresh=lambda b, index: events.append(index),
        )
        self.assertIn("正在加载章节", book.chapter_body(0))
        scheduler.run_all()
        failed = book.chapter_body(0)
        self.assertIn("章节加载失败", failed)
        self.assertIn("RuntimeError", failed)
        self.assertIn("模拟网络中断", failed)
        self.assertIsNone(book.cached_body(0))
        self.assertEqual(events, [0])
        self.assertFalse(book.is_loading())
        # 失败后再次访问仍返回错误，不会自行循环重试。
        self.assertEqual(book.chapter_body(0), failed)
        self.assertEqual(attempts, [0])

        retry_placeholder = book.retry_chapter(0)
        self.assertIn("正在加载章节", retry_placeholder)
        scheduler.run_one()
        self.assertTrue(book.chapter_body(0).startswith("重试成功：第1章 启程"))
        self.assertEqual(events, [0, 0])
        self.assertEqual(attempts, [0, 0])
        self.assertTrue(book.is_loading(1))
        scheduler.run_one()
        self.assertIsNotNone(book.cached_body(1))

    def test_online_book_reads_disk_cache_and_persists_progress(self) -> None:
        from minireader.plugins.builtin.online_books import (
            ChapterCacheStore,
            OnlineBook,
            OnlineShelfStore,
        )
        cache = ChapterCacheStore(self.tmp / "data" / "cache")
        shelf = OnlineShelfStore(self.tmp / "data")
        meta = _meta()
        cache.put_toc(meta.id, _chapters(2))
        self.assertTrue(cache.put_chapter(meta.id, "c1", "磁盘缓存正文：第一章"))
        self.assertTrue(cache.put_chapter(meta.id, "c2", "磁盘缓存正文：第二章"))
        scheduler = _ManualScheduler()

        def loader(book, chapter):  # noqa: ARG001
            raise AssertionError("命中磁盘缓存时不应调用 loader")

        book = OnlineBook(meta, _chapters(2), loader=loader, scheduler=scheduler, cache=cache, store=shelf)
        # 无内存缓存时回退磁盘缓存，且完全命中时不触发 loader / 后台任务。
        self.assertEqual(book.chapter_body(0), "磁盘缓存正文：第一章")
        self.assertEqual(book.cached_body(0), "磁盘缓存正文：第一章")
        self.assertEqual(book.chapter_body(1), "磁盘缓存正文：第二章")
        self.assertEqual(book.cached_body(1), "磁盘缓存正文：第二章")
        self.assertEqual(scheduler.tasks, [])

        # 进度与历史写插件自己的 shelf.json，不经过宿主存储。
        self.assertTrue(book.save_progress({"chapter": 1, "offset": 42}))
        self.assertFalse(book.save_progress("bad-position"))
        stored = shelf.get_progress(book.id)
        self.assertIsNotNone(stored)
        self.assertEqual((stored.chapter, stored.offset), (1, 42))
        self.assertGreater(stored.updated_at, 0)
        history = shelf.list_history_entries()
        self.assertEqual(len(history), 1)
        self.assertEqual((history[0].id, history[0].chapter, history[0].offset), (book.id, 1, 42))
        self.assertEqual(history[0].title, meta.title)
        reopened = OnlineBook(
            meta, _chapters(2), scheduler=scheduler, cache=cache, store=OnlineShelfStore(self.tmp / "data")
        )
        self.assertEqual(reopened.get_progress()["chapter"], 1)
        self.assertEqual(reopened.get_progress()["offset"], 42)
        self.assertTrue((self.tmp / "data" / "shelf.json").exists())

    def test_duck_typed_store_without_timestamp_still_works(self) -> None:
        from minireader.plugins.builtin.online_books import OnlineBook

        class MinimalStore:
            def __init__(self) -> None:
                self.progress = None
                self.history = None

            def save_progress(self, book_id, chapter, offset):
                self.progress = (book_id, chapter, offset)
                return True

            def record_history(self, meta, chapter, offset):
                self.history = (meta.id, chapter, offset)
                return True

        store = MinimalStore()
        scheduler = _ManualScheduler()
        book = OnlineBook(_meta(), _chapters(1), scheduler=scheduler, store=store)
        self.assertTrue(book.save_progress((0, 7)))
        self.assertEqual(store.progress, (book.id, 0, 7))
        self.assertEqual(store.history, (book.id, 0, 7))

    def test_manual_cancel_discards_late_worker_result(self) -> None:
        from minireader.plugins.builtin.online_books import OnlineBook

        scheduler = _ManualScheduler()
        events: list[int] = []
        book = OnlineBook(
            _meta(),
            _chapters(2),
            loader=lambda book, chapter: f"迟到正文 {chapter.index}",
            scheduler=scheduler,
            on_refresh=lambda b, index: events.append(index),
        )
        self.assertIn("正在加载章节", book.chapter_body(0))
        book.cancel_pending()
        self.assertFalse(book.is_loading())
        scheduler.run_all()
        self.assertIsNone(book.cached_body(0))
        self.assertEqual(events, [])
        # 取消后仍可重新发起加载；旧任务即使晚到也不会覆盖。
        self.assertIn("正在加载章节", book.chapter_body(0))
        self.assertEqual(len(scheduler.tasks), 1)
        scheduler.run_all()
        self.assertEqual(book.cached_body(0), "迟到正文 0")
        self.assertEqual(events, [0])
        book.close()
        self.assertIn("已关闭", book.chapter_body(0))


class OnlineBooksStorageTests(_TempDirTest):
    def test_shelf_add_list_remove_and_persistence(self) -> None:
        from minireader.plugins.builtin.online_books import OnlineShelfStore

        root = self.tmp / "data"
        store = OnlineShelfStore(root)
        first, second, third = _meta(remote_id="one", title="一"), _meta(remote_id="two", title="二"), _meta(remote_id="three", title="三")
        self.assertTrue(store.add_to_shelf(first, added_at=100.0))
        self.assertTrue((root / "shelf.json").exists())
        self.assertTrue(store.add_to_shelf(second, added_at=200.0))
        self.assertTrue(store.add_to_shelf(first, added_at=300.0))  # 重复加入：不重复、保留首次时间
        self.assertEqual([m.id for m in store.list_shelf()], [first.id, second.id])
        self.assertEqual(store.list_shelf_entries()[0].added_at, 300.0)
        self.assertTrue(store.is_in_shelf(first.id))
        self.assertFalse(store.is_in_shelf(third.id))
        reopened = OnlineShelfStore(root)
        self.assertEqual([m.title for m in reopened.list_shelf()], ["一", "二"])
        self.assertTrue(reopened.remove_from_shelf(first.id))
        self.assertFalse(reopened.remove_from_shelf(first.id))
        self.assertEqual([m.id for m in reopened.list_shelf()], [second.id])
        data = json.loads((root / "shelf.json").read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(len(data["shelf"]), 1)
        self.assertTrue(OnlineShelfStore(root / "custom.json").add_to_shelf(third))
        self.assertTrue((root / "custom.json").exists())

    def test_history_dedupes_moves_to_front_and_caps_at_200(self) -> None:
        from minireader.plugins.builtin.online_books import OnlineShelfStore
        from minireader.plugins.builtin.online_books.storage import MAX_HISTORY_ITEMS

        store = OnlineShelfStore(self.tmp / "data")
        self.assertEqual(MAX_HISTORY_ITEMS, 200)
        for index in range(205):
            self.assertTrue(
                store.record_history(
                    _meta(remote_id=f"book-{index}", title=f"书 {index}"),
                    chapter=index % 4,
                    offset=index,
                    timestamp=1000.0 + index,
                )
            )
        entries = store.list_history_entries()
        self.assertEqual(len(entries), 200)
        self.assertEqual(entries[0].id, "ol:demo:book-204")
        self.assertEqual(entries[-1].id, "ol:demo:book-5")  # 最早的 5 本被淘汰
        self.assertEqual((entries[0].chapter, entries[0].offset), (0, 204))
        self.assertEqual(entries[0].read_at, 1000.0 + 204)
        # 重新阅读旧书：只保留一条并移到最前。
        self.assertTrue(store.record_history("ol:demo:book-100", chapter=3, offset=77, timestamp=2000.0))
        entries = store.list_history_entries()
        self.assertEqual(len(entries), 200)
        self.assertEqual(entries[0].id, "ol:demo:book-100")
        self.assertEqual((entries[0].chapter, entries[0].offset), (3, 77))
        self.assertEqual(sum(1 for e in entries if e.id == "ol:demo:book-100"), 1)
        self.assertEqual([m.id for m in store.list_history(3)], [e.id for e in entries[:3]])
        self.assertEqual(store.get_history_entry("ol:demo:book-100").chapter, 3)
        self.assertTrue(store.remove_history("ol:demo:book-100"))
        self.assertIsNone(store.get_history_entry("ol:demo:book-100"))
        # 纯字符串形式的未入书架/历史的 ID 也能记录。
        self.assertTrue(store.record_history("ol:demo:plain-id", chapter=1, offset=5, timestamp=2.0))
        self.assertEqual(store.get_history_entry("ol:demo:plain-id").title, "plain-id")

    def test_progress_save_get_clear(self) -> None:
        from minireader.plugins.builtin.online_books import OnlineShelfStore

        store = OnlineShelfStore(self.tmp / "data")
        meta = _meta()
        self.assertIsNone(store.get_progress(meta.id))
        self.assertTrue(store.save_progress(meta.id, 2, 30, timestamp=123.5))
        progress = store.get_progress(meta.id)
        self.assertEqual((progress.chapter, progress.offset, progress.updated_at), (2, 30, 123.5))
        # 重新打开后仍在。
        self.assertEqual(OnlineShelfStore(self.tmp / "data").get_progress(meta.id).offset, 30)
        self.assertTrue(store.clear_progress(meta.id))
        self.assertIsNone(store.get_progress(meta.id))

    def test_corrupt_shelf_and_history_are_tolerated(self) -> None:
        from minireader.plugins.builtin.online_books import OnlineShelfStore

        root = self.tmp / "data"
        root.mkdir(parents=True, exist_ok=True)
        store = OnlineShelfStore(root)
        path = root / "shelf.json"
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(store.list_shelf(), [])
        self.assertEqual(store.list_history(), [])
        self.assertIsNone(store.get_progress("ol:demo:x"))

        path.write_text("[]", encoding="utf-8")
        self.assertEqual(store.list_shelf_entries(), [])
        path.write_text(
            json.dumps(
                {
                    "version": 999,
                    "shelf": ["bad", {"book": {"channel_id": "bad:channel"}}, {"book": _meta().to_dict()}, None],
                    "history": "not-a-list",
                    "progress": ["bad"],
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual([m.id for m in store.list_shelf()], [_meta().id])
        self.assertEqual(store.list_history(), [])
        self.assertIsNone(store.get_progress("ol:demo:star-tale"))
        # 损坏文件不阻止之后正常写入。
        self.assertTrue(store.add_to_shelf(_meta(remote_id="fresh", title="新书")))
        self.assertEqual([m.title for m in OnlineShelfStore(root).list_shelf()], ["星海试读", "新书"])

    def test_chapter_cache_put_get_toc_and_persistence(self) -> None:
        from minireader.plugins.builtin.online_books import ChapterCacheStore, OnlineChapter

        cache = ChapterCacheStore(self.tmp / "data")
        book_id = "ol:demo:star-tale"
        self.assertIsNone(cache.get_chapter(book_id, "c1"))
        self.assertTrue(cache.put_chapter(book_id, "c1", "第一章正文"))
        self.assertEqual(cache.get_chapter(book_id, "c1"), "第一章正文")
        self.assertTrue(cache.put_chapter(book_id, "c2", b"bytes-body"))
        self.assertEqual(cache.get_chapter(book_id, "c2"), "bytes-body")
        self.assertTrue(cache.put_chapter(book_id, "c1", "覆盖后的正文"))
        self.assertEqual(cache.get_chapter(book_id, "c1"), "覆盖后的正文")
        self.assertEqual(cache.entry_count(), 2)
        self.assertGreater(cache.total_size(), 0)
        self.assertEqual(cache.total_bytes(), cache.total_size())

        chapters = _chapters(3)
        self.assertTrue(cache.put_toc(book_id, chapters))
        self.assertEqual(cache.get_toc(book_id), chapters)
        self.assertTrue(cache.put_toc(book_id, [{"id": "a", "name": "A"}, OnlineChapter("b", "B", index=1)]))
        self.assertEqual([c.chapter_id for c in cache.get_toc(book_id)], ["a", "b"])
        reopened = ChapterCacheStore(self.tmp / "data")
        self.assertEqual(reopened.get_chapter(book_id, "c1"), "覆盖后的正文")
        self.assertEqual([c.title for c in reopened.get_toc(book_id)], ["A", "B"])
        self.assertIsNone(reopened.get_chapter(book_id, "missing"))
        self.assertIsNone(reopened.get_toc("ol:demo:no-toc"))

        # 清理单本书不影响其他书。
        self.assertTrue(reopened.put_chapter("ol:demo:other", "x1", "别的书"))
        self.assertTrue(reopened.clear_book(book_id))
        self.assertIsNone(reopened.get_chapter(book_id, "c1"))
        self.assertIsNone(reopened.get_toc(book_id))
        self.assertEqual(reopened.get_chapter("ol:demo:other", "x1"), "别的书")
        self.assertTrue(reopened.clear_all())
        self.assertIsNone(reopened.get_chapter("ol:demo:other", "x1"))

    def test_cache_corrupt_files_are_tolerated(self) -> None:
        from minireader.plugins.builtin.online_books import ChapterCacheStore

        cache = ChapterCacheStore(self.tmp / "data")
        book_id = "ol:demo:star-tale"
        self.assertTrue(cache.put_toc(book_id, _chapters(1)))
        self.assertTrue(cache.put_chapter(book_id, "c1", "正文"))
        toc_files = list(cache.toc_dir.glob("*.json"))
        chapter_files = [p for p in cache.chapters_dir.rglob("*") if p.is_file()]
        self.assertEqual((len(toc_files), len(chapter_files)), (1, 1))
        toc_files[0].write_text("{broken", encoding="utf-8")
        chapter_files[0].write_bytes(b"\xff\xfe\x00\x01")
        self.assertIsNone(cache.get_toc(book_id))
        self.assertIsNone(cache.get_chapter(book_id, "c1"))
        # 损坏数据被当作缓存未命中，重新写入可恢复。
        self.assertTrue(cache.put_chapter(book_id, "c1", "恢复后的正文"))
        self.assertEqual(cache.get_chapter(book_id, "c1"), "恢复后的正文")

    def test_cache_paths_are_hashed_and_stay_inside_cache_dir(self) -> None:
        from minireader.plugins.builtin.online_books import ChapterCacheStore

        cache = ChapterCacheStore(self.tmp / "data")
        hostile = ["../../escape", "..\\..\\escape", "a/b/../../c", "ol:demo:../../恶意", "nul\x00byte", "/abs/path"]
        cache_root = cache.cache_dir.resolve()
        for index, bad in enumerate(hostile):
            self.assertTrue(cache.put_chapter(bad, bad, f"内容-{index}"))
            self.assertEqual(cache.get_chapter(bad, bad), f"内容-{index}")
            self.assertTrue(cache.put_toc(bad, [{"id": bad, "title": "章节"}]))
            self.assertEqual(len(cache.get_toc(bad)), 1)
        self.assertFalse((self.tmp / "escape").exists())
        self.assertFalse((self.tmp / "data" / "escape").exists())
        for file_path in list(cache.chapters_dir.rglob("*")) + list(cache.toc_dir.rglob("*")):
            if file_path.is_file():
                resolved = file_path.resolve()
                self.assertTrue(resolved.is_relative_to(cache_root), resolved)
                self.assertNotIn("..", resolved.parts)
        # 直接给 cache 目录也应落在其中，而不是再套一层 cache。
        direct = ChapterCacheStore(self.tmp / "direct" / "cache")
        self.assertEqual(direct.cache_dir.resolve(), (self.tmp / "direct" / "cache").resolve())
        self.assertTrue(direct.put_chapter("ol:a:b", "1", "x"))
        self.assertTrue((direct.cache_dir / "chapters").is_dir())

    def test_cache_lru_eviction_by_bytes_and_entries(self) -> None:
        from minireader.plugins.builtin.online_books import ChapterCacheStore

        cache = ChapterCacheStore(self.tmp / "data", max_bytes=25)
        self.assertTrue(cache.put_chapter("ol:demo:b", "c1", "a" * 10))
        time.sleep(0.03)
        self.assertTrue(cache.put_chapter("ol:demo:b", "c2", "b" * 10))
        time.sleep(0.03)
        # 访问 c1：刷新 mtime，使其比 c2 新。
        self.assertEqual(cache.get_chapter("ol:demo:b", "c1"), "a" * 10)
        time.sleep(0.03)
        self.assertTrue(cache.put_chapter("ol:demo:b", "c3", "c" * 10))
        self.assertLessEqual(cache.total_size(), 25)
        self.assertEqual(cache.entry_count(), 2)
        self.assertIsNone(cache.get_chapter("ol:demo:b", "c2"))
        self.assertEqual(cache.get_chapter("ol:demo:b", "c1"), "a" * 10)
        self.assertEqual(cache.get_chapter("ol:demo:b", "c3"), "c" * 10)

        capped = ChapterCacheStore(self.tmp / "entries", max_entries=2)
        for index in range(3):
            self.assertTrue(capped.put_chapter("ol:demo:b", f"c{index}", f"正文-{index}"))
            time.sleep(0.03)
        self.assertEqual(capped.entry_count(), 2)
        self.assertIsNone(capped.get_chapter("ol:demo:b", "c0"))
        self.assertIsNotNone(capped.get_chapter("ol:demo:b", "c2"))


class OnlineBooksPluginTests(_TempDirTest):
    def _manager(self, **kwargs):
        from minireader.plugins import PluginManager, PluginStateStore

        self.user_dir = self.tmp / "user_plugins"
        self.user_dir.mkdir(parents=True, exist_ok=True)
        self.data_root = self.tmp / "data"
        self.data_root.mkdir(parents=True, exist_ok=True)
        state_store = PluginStateStore(self.data_root / "plugins_state.json")
        manager = PluginManager(
            builtin_dir=PLUGIN_PACKAGE / "builtin",
            user_dir=self.user_dir,
            data_root=self.data_root,
            state_store=state_store,
            app_version="1.0.1",
            **kwargs,
        )
        self.addCleanup(manager.unload_all)
        return manager, state_store

    def test_discover_manifest_and_entry_registration(self) -> None:
        from minireader.plugins import STATUS_DISCOVERED, STATUS_ENABLED
        from minireader.plugins.builtin.online_books import (
            ENTRY_ID,
            ENTRY_LABEL,
            OnlineBooksPlugin,
        )

        opened, messages, registered, unregistered = [], [], [], []
        host = object()
        manager, state_store = self._manager(
            open_book_cb=opened.append,
            show_message_cb=lambda title, message, level: messages.append((title, message, level)),
            register_entry_cb=registered.append,
            unregister_entry_cb=unregistered.append,
            refresh_book_cb=lambda book: None,
            host_window_cb=lambda: host,
        )
        records = manager.discover()
        record = next(r for r in records if r.manifest.id == "online_books")
        self.assertEqual((record.source, record.status, record.enabled), ("builtin", STATUS_DISCOVERED, False))
        manifest = record.manifest
        self.assertEqual(manifest.name, "在线电子书")
        self.assertEqual(manifest.version, "1.0.0")
        self.assertEqual(manifest.entry, "plugin:create_plugin")
        self.assertEqual(manifest.min_app_version, "1.0.1")
        self.assertEqual(manifest.capabilities, ("book_provider", "online_reading"))
        self.assertEqual(record.path, (PLUGIN_PACKAGE / "builtin" / "online_books").resolve())

        record = manager.enable_plugin("online_books")
        self.assertEqual(record.status, STATUS_ENABLED, record.error)
        self.assertTrue(record.enabled)
        plugin = record.instance
        self.assertEqual(type(plugin).__name__, "OnlineBooksPlugin")
        self.assertIs(plugin.context, record.context)
        self.assertEqual(plugin.context.host_window(), host)
        self.assertEqual(plugin.data_dir, self.data_root / "plugin_data" / "online_books")
        self.assertTrue(plugin.data_dir.is_dir())
        self.assertEqual(plugin.cache.cache_dir, plugin.data_dir / "cache")
        self.assertFalse(plugin.scheduler.closed)
        specs = manager.get_entries("online_books")
        self.assertEqual([(s.entry_id, s.label) for s in specs], [(ENTRY_ID, ENTRY_LABEL)])
        self.assertEqual([s.entry_id for s in registered], [ENTRY_ID])
        self.assertEqual(plugin.entry_tooltip if hasattr(plugin, "entry_tooltip") else specs[0].tooltip, "打开在线书架与搜索")

        # 点击入口：当前阶段弹出就绪占位提示，而不是抛异常或打开空面板。
        specs[0].callback()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0][0], "在线电子书")
        self.assertIn("在线书架", messages[0][1])
        self.assertIn("就绪", messages[0][1])
        self.assertEqual(messages[0][2], "info")
        # 宿主 open_book 回调由受控上下文转发。
        sentinel = object()
        record.context.open_book(sentinel)
        self.assertEqual(opened, [sentinel])
        status = plugin.get_status()
        self.assertTrue(status["active"])
        self.assertEqual(status["pending_loads"], 0)
        saved = json.loads((self.data_root / "plugins_state.json").read_text(encoding="utf-8"))
        self.assertTrue(saved["plugins"]["online_books"]["enabled"])
        self.assertFalse((self.data_root / "settings.json").exists())
        self.assertFalse((self.data_root / "library.json").exists())
        self.assertFalse((self.data_root / "progress.json").exists())

        # 禁用：状态落盘、入口撤回、调度器关闭。
        old_scheduler = plugin.scheduler
        record = manager.disable_plugin("online_books")
        self.assertEqual(record.status, "disabled")
        self.assertFalse(record.enabled)
        self.assertTrue(old_scheduler.closed)
        self.assertEqual(manager.get_entries("online_books"), [])
        self.assertEqual([s.entry_id for s in unregistered], [ENTRY_ID])
        saved = json.loads((self.data_root / "plugins_state.json").read_text(encoding="utf-8"))
        self.assertFalse(saved["plugins"]["online_books"]["enabled"])
        # 再次启用会重建可用的调度器。
        record = manager.enable_plugin("online_books")
        self.assertEqual(record.status, STATUS_ENABLED, record.error)
        self.assertIsNot(record.instance.scheduler, old_scheduler)
        self.assertFalse(record.instance.scheduler.closed)
        self.assertEqual([s.entry_id for s in manager.get_entries("online_books")], [ENTRY_ID])

    def test_real_scheduler_loads_prefetches_and_disable_cancels_callbacks(self) -> None:
        from minireader.plugins.builtin.online_books import OnlineBooksPlugin

        manager, _ = self._manager()
        manager.discover()
        record = manager.enable_plugin("online_books")
        self.assertEqual(record.status, "enabled", record.error)
        plugin = record.instance
        self.assertEqual(type(plugin).__name__, "OnlineBooksPlugin")

        # 1) 正常后台加载 + 自动预取下一章。
        meta = _meta(remote_id="normal")
        calls: list[int] = []
        statuses: list[str] = []

        def fast_loader(book, chapter):
            calls.append(chapter.index)
            return f"后台正文：{chapter.title}"

        book = plugin.create_book(meta, _chapters(3), loader=fast_loader)
        self.assertIs(book.scheduler, plugin.scheduler)
        self.assertIs(book.cache, plugin.cache_store)
        self.assertIs(book.store, plugin.shelf_store)
        book.add_refresh_listener(lambda b, index: statuses.append(f"refresh:{index}"))
        self.assertIn("正在加载章节", book.chapter_body(0))
        self.assertTrue(plugin.scheduler.wait_until_idle(5.0))
        deadline = time.time() + 3
        while time.time() < deadline and book.cached_body(1) is None:
            time.sleep(0.01)
        self.assertEqual(book.cached_body(0), "后台正文：第1章 启程")
        self.assertEqual(book.cached_body(1), "后台正文：第2章 远航")
        self.assertEqual(statuses, ["refresh:0"])
        self.assertTrue(book.save_progress({"chapter": 0, "offset": 12}))
        self.assertTrue((plugin.data_dir / "shelf.json").exists())
        self.assertEqual(len(plugin.cache_store.get_toc(book.id)), 3)
        self.assertIsNotNone(plugin.cache_store.get_chapter(book.id, "c1"))

        # 2) 禁用发生在后台回调到达之前：迟到结果被丢弃、不刷新宿主、不写缓存。
        gate, started, late_done = threading.Event(), threading.Event(), threading.Event()

        def slow_loader(b, chapter):
            started.set()
            try:
                gate.wait(5.0)
                return f"迟到正文：{chapter.title}"
            finally:
                late_done.set()

        other = plugin.create_book(_meta(remote_id="slow"), _chapters(2, ), loader=slow_loader)
        late: list[str] = []
        other.add_refresh_listener(lambda b, index: late.append(b.id))
        self.assertIn("正在加载章节", other.chapter_body(0))
        self.assertTrue(started.wait(3.0))
        record = manager.disable_plugin("online_books")
        self.assertEqual(record.status, "disabled")
        self.assertTrue(plugin.scheduler.closed)
        gate.set()
        self.assertTrue(late_done.wait(3.0))
        time.sleep(0.08)
        self.assertEqual(late, [])
        self.assertIsNone(other.cached_body(0))
        self.assertIsNone(plugin.cache_store.get_chapter(other.id, "c1"))
        # 禁用后已缓存章节仍可阅读（文档：取消待加载，不破坏内存/磁盘缓存）。
        self.assertEqual(book.cached_body(0), "后台正文：第1章 启程")

    def test_plugin_registers_online_chapters_in_toc_cache(self) -> None:
        from minireader.plugins.builtin.online_books import OnlineChapter, OnlineBooksPlugin

        manager, _ = self._manager()
        manager.discover()
        record = manager.enable_plugin("online_books")
        plugin = record.instance
        # 创建书时应把带 chapter_id 的章节目录写入缓存，供离线/重开后的 TOC 复用。
        chapters = [OnlineChapter("c1", "第一章 启程", index=0), OnlineChapter("c2", "第二章 远航", index=1)]
        manual = plugin.create_book(_meta(remote_id="toc-manual"), chapters)
        self.assertEqual(type(plugin).__name__, "OnlineBooksPlugin")
        self.assertEqual(len(plugin.cache_store.get_toc(manual.id)), 2)
        self.assertEqual([c.title for c in plugin.cache_store.get_toc(manual.id)], ["第一章 启程", "第二章 远航"])
        self.assertEqual(plugin.get_status()["shelf_count"], 0)
        # 若在创造时不传目录，可以从缓存目录恢复；这里仅验证缓存是持久化的。
        rebuilt = plugin.create_book(_meta(remote_id="toc-manual"), plugin.cache_store.get_toc(manual.id))
        self.assertEqual(rebuilt.chapter_count, 2)
        self.assertEqual(rebuilt.chapter(1).title, "第二章 远航")

    def test_status_is_stable_when_no_books_loading(self) -> None:
        manager, _ = self._manager()
        manager.discover()
        record = manager.enable_plugin("online_books")
        status = record.instance.get_status()
        self.assertEqual(status["plugin_id"], "online_books")
        self.assertTrue(status["active"])
        self.assertGreaterEqual(status["books"], 0)
        self.assertEqual(status["pending_loads"], 0)


class OnlineBooksPurePythonTests(unittest.TestCase):
    def test_plugin_package_has_no_qt_imports(self) -> None:
        forbidden = {"PySide6", "PyQt5", "PyQt6", "PySide2", "minireader.qt"}
        py_files = sorted(PLUGIN_PACKAGE.rglob("*.py"))
        self.assertTrue(py_files)
        ui_packages = (
            PLUGIN_PACKAGE / "builtin" / "online_books" / "ui",
            PLUGIN_PACKAGE / "builtin" / "web_reader" / "ui",
        )
        for ui_dir in ui_packages:
            self.assertIn(ui_dir / "__init__.py", py_files)
            self.assertTrue(any(path.parent == ui_dir for path in py_files))
        # Only the explicitly on-demand plugin ui/ packages may import host
        # Qt/UI. Every other module under minireader/plugins (including package
        # initializers and core) is still checked recursively.
        non_ui_files = [
            path for path in py_files
            if not any(ui_dir in path.parents for ui_dir in ui_packages)
        ]
        self.assertTrue(non_ui_files)
        for path in non_ui_files:
            relative = path.relative_to(REPO_ROOT)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            module_names: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    module_names.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    module_names.append(node.module)
            for name in module_names:
                root = name.split(".")[0]
                if root in {"PySide6", "PyQt5", "PyQt6", "PySide2"}:
                    self.fail(f"{relative} imports forbidden Qt module {name!r}")
                if name == "minireader.qt" or name.startswith("minireader.qt."):
                    self.fail(f"{relative} imports forbidden Qt module {name!r}")
                if name.startswith("minireader.ui"):
                    self.fail(f"{relative} must not depend on UI layer: {name!r}")
            self.assertNotIn("PyQt", path.read_text(encoding="utf-8"))
        self.assertTrue(forbidden)

    def test_ui_subpackages_stay_lazy_and_initializers_have_no_imports(self) -> None:
        online_books_dir = PLUGIN_PACKAGE / "builtin" / "online_books"
        online_books_ui = online_books_dir / "ui"

        def imported_modules(path: Path) -> list[str]:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            modules: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    modules.append(node.module or "")
                    if node.module is None:
                        modules.extend(alias.name for alias in node.names)
            return modules

        package_imports = imported_modules(online_books_dir / "__init__.py")
        ui_imports = [
            name for name in package_imports
            if name == "ui" or name.endswith(".ui") or ".ui." in name
        ]
        self.assertEqual(ui_imports, [], "online_books top-level init must not eagerly import ui/")

        ui_dir = online_books_ui
        self.assertEqual(imported_modules(ui_dir / "__init__.py"), [])
        for ui_name in ("online_books_dialog.py", "legado_sources_widget.py", "legado_login_dialog.py"):
            self.assertTrue((ui_dir / ui_name).is_file())
            self.assertFalse((online_books_dir / ui_name).exists())
        for old_ui in ("online_books_dialog.py", "legado_sources_widget.py", "legado_login_dialog.py"):
            self.assertFalse((REPO_ROOT / "minireader" / "ui" / old_ui).exists())

    def test_online_books_modules_import_with_qt_blocked(self) -> None:
        code = "\n".join(
            [
                "import sys",
                "import importlib",
                "class Blocker:",
                "    def find_spec(self, fullname, path=None, target=None):",
                "        root = fullname.split('.')[0]",
                "        if root in ('PyQt5', 'PyQt6', 'PySide6', 'PySide2') or fullname == 'minireader.qt' or fullname.startswith('minireader.qt.'):",
                "            raise ImportError('Qt import blocked: ' + fullname)",
                "sys.meta_path.insert(0, Blocker())",
                "for name in (",
                "    'minireader.plugins.builtin.online_books.models',",
                "    'minireader.plugins.builtin.online_books.storage',",
                "    'minireader.plugins.builtin.online_books.plugin',",
                "    'minireader.plugins.builtin.online_books',",
                "    'minireader.plugins',",
                "):",
                "    importlib.import_module(name)",
                "from minireader.plugins.builtin.online_books import OnlineBooksPlugin, OnlineBook, OnlineShelfStore, ChapterCacheStore, ChapterLoadScheduler",
                "assert all(not m.startswith(('PyQt', 'PySide')) and m != 'minireader.qt' for m in sys.modules)",
                "print('pure-python-ok')",
            ]
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("pure-python-ok", completed.stdout)


class OnlineBooksHostIntegrationTests(unittest.TestCase):
    """offscreen Qt：插件书真正接进 MiniWindow 的阅读流程。"""

    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from minireader.qt import QApplication

        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        from minireader.ui import theme

        self._old_appdata = os.environ.get("APPDATA")
        self._old_home = os.environ.get("HOME")
        self._old_theme = theme.CURRENT
        self.tmp = Path(tempfile.mkdtemp(prefix="mr-online-books-host-"))
        os.environ["APPDATA"] = str(self.tmp)
        self.windows: list = []
        self.managers: list = []

    def tearDown(self) -> None:
        from minireader.ui import theme

        for window in self.windows:
            try:
                self._dispose_window(window)
            except RuntimeError:
                pass
        self._app.processEvents()
        for manager in self.managers:
            try:
                manager.unload_all()
            except Exception:
                pass
        theme.apply_theme(self._old_theme)
        for name, value in (("APPDATA", self._old_appdata), ("HOME", self._old_home)):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _dispose_window(self, window) -> None:
        window._quit_on_close = False
        for timer_name in (
            "_geom_timer",
            "_progress_timer",
            "_snap_timer",
            "_leave_hide_timer",
            "_stealth_timer",
        ):
            timer = getattr(window, timer_name, None)
            if timer is not None:
                timer.stop()
        anim = getattr(window, "_opacity_anim", None)
        if anim is not None:
            anim.stop()
        auto = getattr(window, "autoscroller", None)
        if auto is not None and hasattr(auto, "stop"):
            auto.stop()
        menu = getattr(window, "_plugins_menu", None)
        if menu is not None:
            try:
                menu.close()
            except RuntimeError:
                pass
        window.close()
        window.deleteLater()
        self._app.processEvents()

    def test_online_book_opens_reads_navigates_and_persists_in_host(self) -> None:
        from minireader import __version__
        from minireader.plugins import PluginManager, PluginStateStore
        from minireader.plugins.builtin.online_books import OnlineBookMeta, OnlineChapter
        from minireader.storage import Library, ProgressStore, Settings, data_dir
        from minireader.ui.window import MiniWindow

        data_root = data_dir()
        user_dir = data_root / "plugins"
        user_dir.mkdir(parents=True, exist_ok=True)
        state_store = PluginStateStore(data_root / "plugins_state.json")
        ok, message = state_store.set_enabled("online_books", True)
        self.assertTrue(ok, message)
        manager = PluginManager(
            builtin_dir=PLUGIN_PACKAGE / "builtin",
            user_dir=user_dir,
            data_root=data_root,
            state_store=state_store,
            app_version=__version__,
        )
        self.managers.append(manager)
        window = MiniWindow(
            Settings(wheel_animation_ms=0),
            ProgressStore.load(),
            Library.load(),
            plugin_manager=manager,
        )
        window._quit_on_close = False
        window.resize(480, 360)
        window.show()
        self._app.processEvents()
        self.windows.append(window)
        for timer_name in ("_geom_timer", "_progress_timer"):
            timer = getattr(window, timer_name, None)
            if timer is not None:
                timer.stop()

        record = manager.get_record("online_books")
        self.assertEqual(record.status, "enabled", record.error)
        plugin = record.instance
        self.assertIn(("online_books", "online_books_open"), window._plugin_entries)
        self.assertIs(manager.host_window(), window)
        self.assertIs(record.context.host_window(), window)
        menu = window._build_plugins_menu()
        labels = [a.text() for a in menu.actions() if not a.isSeparator()]
        self.assertIn("在线书架 / 搜索", labels)
        self.assertIn("插件管理…", labels)
        # 通过宿主入口回调触发占位提示：状态栏/message 通路正常。
        manager.get_entries("online_books")[0].callback()
        self._app.processEvents()
        self.assertIn("在线书架", window._last_plugin_message)
        self.assertIn("就绪", window._last_plugin_message)

        # 宿主设置/书库/进度文件快照；安装并启用插件本身不得写入这三份文件。
        settings_file = data_root / "settings.json"
        library_file = data_root / "library.json"
        progress_file = data_root / "progress.json"
        before = {
            path.name: path.read_bytes() if path.exists() else None
            for path in (settings_file, library_file, progress_file)
        }

        meta = OnlineBookMeta(channel_id="demo", remote_id="host-flow", title="星海试读", author="测试作者")
        chapters = [
            OnlineChapter("c1", "第一章 启程", 0),
            OnlineChapter("c2", "第二章 远航", 1),
            OnlineChapter("c3", "第三章 归途", 2),
        ]
        started, gate, loader_errors = threading.Event(), threading.Event(), []
        calls: list[int] = []

        def loader(book, chapter):
            try:
                calls.append(chapter.index)
                if chapter.index == 0:
                    started.set()
                    if not gate.wait(5.0):
                        loader_errors.append("gate timeout")
                return f"正文：{chapter.title}\n" + "星光落在海面上。" * 30
            except BaseException as exc:  # noqa: BLE001
                loader_errors.append(repr(exc))
                raise

        book = plugin.create_book(meta, chapters, loader=loader)
        self.assertIs(window.book, None)
        record.context.open_book(book)
        self._app.processEvents()
        self.assertIs(window.book, book)
        self.assertIs(window.reader._book, book)
        self.assertEqual(window.chapter_index, 0)
        # 立刻返回加载占位文本，不阻塞 UI。
        self.assertIn("正在加载章节", window.reader.toPlainText())
        self.assertIn("第一章 启程", window.reader.toPlainText())
        self.assertTrue(started.wait(3.0), "background chapter loader did not start")
        self._app.processEvents()
        self.assertIn("正在加载章节", window.reader.toPlainText())
        # 目录已同步到 TocPanel。
        self.assertEqual(window.toc_panel.model.source_count(), 3)
        self.assertIn("第二章", window.toc_panel.model.title_at(1))
        self.assertEqual(window.chapter_label.text(), "第 1/3 章")

        gate.set()
        expected = "正文：第一章 启程"
        deadline = time.time() + 5.0
        while time.time() < deadline:
            self._app.processEvents()
            if expected in window.reader.toPlainText():
                break
            time.sleep(0.01)
        self._app.processEvents()
        self.assertIn(expected, window.reader.toPlainText())
        self.assertEqual(loader_errors, [])
        self.assertFalse(book.is_loading(0))
        # 自动预取第二章完成（后台缓存命中，不阻塞界面）。
        deadline = time.time() + 5.0
        while time.time() < deadline and book.cached_body(1) is None:
            self._app.processEvents()
            time.sleep(0.01)
        self.assertIsNotNone(book.cached_body(1))
        self.assertTrue(calls[:2] == [0, 1])

        # 翻到下一章：直接使用预取缓存并刷新界面。
        window.next_button.click()
        self._app.processEvents()
        self.assertEqual(window.chapter_index, 1)
        self.assertIn("正文：第二章 远航", window.reader.toPlainText())
        self.assertEqual(window.chapter_label.text(), "第 2/3 章")
        self.assertTrue(window.prev_button.isEnabled())
        window.persist_progress()
        self._app.processEvents()
        saved = plugin.shelf_store.get_progress(book.id)
        self.assertIsNotNone(saved)
        self.assertEqual(saved.chapter, 1)
        history = plugin.shelf_store.list_history_entries()
        self.assertEqual(history[0].id, book.id)
        self.assertEqual(history[0].chapter, 1)
        self.assertTrue((plugin.data_dir / "shelf.json").exists())
        self.assertTrue(any(plugin.cache_store.get_chapter(book.id, "c1") is not None for _ in [0]))
        self.assertGreaterEqual(len(plugin.cache_store.get_toc(book.id)), 3)

        # 宿主的三份文件保持原样，不出现在线书 id / 在线进度。
        self.assertEqual(
            {path.name: path.read_bytes() if path.exists() else None for path in (settings_file, library_file, progress_file)},
            before,
        )
        for path in (settings_file, library_file, progress_file):
            if path.exists():
                self.assertNotIn(book.id, path.read_text(encoding="utf-8"))
                self.assertNotIn("主机试读", path.read_text(encoding="utf-8"))
        self.assertNotEqual(window.settings.last_book, book.id)

        # 禁用插件：宿主顶栏入口消失，但界面保持稳定、已缓存章节仍能读。
        record = manager.disable_plugin("online_books")
        self.assertEqual(record.status, "disabled")
        self.assertNotIn(("online_books", "online_books_open"), window._plugin_entries)
        labels = [a.text() for a in window._build_plugins_menu().actions() if not a.isSeparator()]
        self.assertNotIn("在线书架 / 搜索", labels)
        self.assertIs(window.book, book)


if __name__ == "__main__":
    unittest.main()
