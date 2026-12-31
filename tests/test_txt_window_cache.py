"""Sliding-window TXT support: byte-range index, cache bounds, compatibility.

The lazy path must be indistinguishable from the eager one at the public Book
API.  These tests deliberately compare both paths on the same file rather than
just asserting that a chapter happens to contain a few expected words.
"""
from __future__ import annotations

import ast
import dataclasses
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from minireader.core import model as M
from minireader.core import txt_window as W


def _novel(chapters: int = 40) -> str:
    """A conventional TXT with a numbered heading per chapter."""
    return "".join(
        f"第{i}章 标题{i}\n这是第{i}章的正文。\n"
        for i in range(1, chapters + 1)
    )


def _traditional() -> str:
    body = "這是繁體中文的小說內容，用來檢查 Big5 編碼。\n"
    return "".join(f"第{i}章 開始\n{body}" for i in range(1, 31))


def _japanese() -> str:
    body = "これは日本語の本文です。文字コードの確認をします。\n"
    return "".join(f"第{i}章 テスト\n{body}" for i in range(1, 31))


def _korean() -> str:
    body = "이것은 한국어 본문입니다. 인코딩을 확인합니다.\n"
    return "".join(f"제{i}장 시작\n{body}" for i in range(1, 31))


class TestSlidingWindow(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "novel.txt"

    def _eager(self, *, force=None) -> M.Book:
        """Open the bytes already on disk through the original eager path."""
        return M.Book.from_path(
            self.path, force_encoding=force, window_min_bytes=10**9
        )

    def _lazy(self, *, force=None, threshold: int = 0) -> M.Book:
        return M.Book.from_path(
            self.path, force_encoding=force, window_min_bytes=threshold
        )

    def _assert_same(self, lazy: M.Book, eager: M.Book) -> None:
        self.assertEqual(lazy.chapters, eager.chapters)
        self.assertEqual(lazy.chapter_count, eager.chapter_count)
        self.assertEqual(lazy.rule_id, eager.rule_id)
        self.assertEqual(lazy.encoding, eager.encoding)
        self.assertEqual(lazy.encoding_label, eager.encoding_label)
        self.assertEqual(lazy.confident, eager.confident)
        self.assertEqual(lazy.notes, eager.notes)
        self.assertEqual(lazy.total_chars, len(eager.text))
        for i in range(eager.chapter_count):
            self.assertEqual(lazy.chapter_body(i), eager.chapter_body(i), i)

    def test_field_names_are_stable_and_window_constants_are_intentional(self) -> None:
        self.assertEqual(
            {f.name for f in dataclasses.fields(M.Book)},
            {
                "id", "title", "path", "size", "mtime", "encoding",
                "encoding_label", "confident", "text", "chapters", "rule_id",
                "added_at", "notes", "source", "author",
            },
        )
        self.assertEqual(M.TXT_WINDOW_BACK, 5)
        self.assertEqual(M.TXT_WINDOW_AHEAD, 15)
        self.assertEqual(M.TXT_WINDOW_MAX_CHARS, 8 * 1024 * 1024)
        self.assertEqual(M.TXT_WINDOW_MIN_BYTES, 512 * 1024)

    def test_threshold_keeps_small_books_eager_and_windows_large_books(self) -> None:
        self.path.write_text(_novel(8), encoding="utf-8")
        eager = M.Book.from_path(self.path)
        self.assertFalse(eager.is_windowed)
        self.assertEqual(eager.text, self.path.read_text(encoding="utf-8"))

        self.path.write_text("第1章 开始\n" + "a" * 600_000, encoding="utf-8")
        large = M.Book.from_path(self.path)
        self.assertTrue(large.is_windowed)
        self.assertEqual(large.total_chars, len(large.text))

    def test_reading_window_is_21_chapters_and_evicts_the_previous_window(self) -> None:
        text = _novel(40)
        self.path.write_text(text, encoding="utf-8")
        book = self._lazy()
        eager = self._eager()
        self.assertTrue(book.is_windowed)
        self.assertEqual(book.chapter_count, 40)
        self.assertEqual(book.window_center, None)
        self.assertEqual(book.window_cached_indices, ())
        self.assertEqual(book.chapter_body(14), eager.chapter_body(14))
        self.assertEqual(book.window_center, 14)
        self.assertEqual(book.window_cached_indices, tuple(range(9, 30)))

        # A hit in the current window must not touch the file again.
        with mock.patch.object(
            W.TxtWindowIndex, "read_chapters",
            side_effect=AssertionError("cache hit read the file"),
        ):
            self.assertEqual(book.chapter_body(14), eager.chapter_body(14))
            self.assertEqual(book.chapter_body(14), eager.chapter_body(14))

        self.assertEqual(book.chapter_body(34), eager.chapter_body(34))
        self.assertEqual(book.window_center, 34)
        self.assertEqual(book.window_cached_indices, tuple(range(29, 40)))
        self.assertNotIn(9, book.window_cached_indices)

        # The center chapter is mandatory, nearest chapters are preferred next.
        self.assertEqual(book.chapter_body(0), eager.chapter_body(0))
        self.assertEqual(book.window_center, 0)
        self.assertEqual(book.window_cached_indices, tuple(range(0, 16)))

    def test_cache_eviction_honours_character_budget_around_current_chapter(self) -> None:
        text = _novel(40)
        self.path.write_text(text, encoding="utf-8")
        book = self._lazy()
        eager = self._eager()
        with mock.patch.object(M, "TXT_WINDOW_MAX_CHARS", 70):
            self.assertEqual(book.chapter_body(14), eager.chapter_body(14))
            cached = book.window_cached_indices
            total = sum(
                book.chapters[i].end - book.chapters[i].start for i in cached
            )
            self.assertIn(14, cached)
            self.assertLessEqual(total, 70)
            self.assertGreater(len(cached), 1)
            self.assertTrue(all(9 <= i <= 29 for i in cached))
            # Moving outside the old window still honours the budget while
            # retaining the mandatory current chapter.
            self.assertEqual(book.chapter_body(39), eager.chapter_body(39))
            cached = book.window_cached_indices
            self.assertIn(39, cached)
            self.assertNotIn(14, cached)
            self.assertTrue(all(34 <= i <= 39 for i in cached))
            self.assertLessEqual(sum(
                book.chapters[i].end - book.chapters[i].start for i in cached
            ), 70)

    def test_clear_cache_and_full_text_accessor_do_not_accumulate_windows(self) -> None:
        text = _novel(40)
        self.path.write_text(text, encoding="utf-8")
        book = self._lazy()
        eager = self._eager()
        body = book.chapter_body(14)
        self.assertEqual(body, eager.chapter_body(14))
        self.assertEqual(book.text, eager.text)
        self.assertEqual(book.window_cached_indices, tuple(range(9, 30)))
        self.assertEqual(len(book.text), len(eager.text))
        book.clear_window_cache()
        self.assertEqual(book.window_cached_indices, ())
        self.assertIsNone(book.window_center)
        self.assertEqual(book.chapter_body(14), body)
        book.release_window_cache()
        self.assertEqual(book.window_cached_indices, ())

    def test_describe_does_not_call_the_full_text_loader(self) -> None:
        text = _novel(40)
        self.path.write_text(text, encoding="utf-8")
        book = self._lazy()
        book.chapter_body(14)
        before = book.window_cached_indices
        with mock.patch.object(
            W.TxtWindowIndex, "read_all_text",
            side_effect=AssertionError("full decode requested"),
        ):
            description = book.describe()
        self.assertIn("40 章", description)
        self.assertIn("UTF-8", description)
        self.assertEqual(before, book.window_cached_indices)

    def test_cli_smoke_reports_precomputed_total_chars_not_book_text(self) -> None:
        source = (
            Path(M.__file__).resolve().parent.parent / "__main__.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(source)
        smoke_strings = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.JoinedStr)
            and any(
                isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and "[smoke] 已打开" in value.value
                for value in node.values
            )
        ]
        self.assertTrue(smoke_strings)
        attrs = [
            node.attr for node in ast.walk(smoke_strings[0])
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == "book"
        ]
        self.assertIn("total_chars", attrs)
        self.assertNotIn("text", attrs)

    def test_supported_encodings_with_automatic_detection_match_eager(self) -> None:
        text = _novel(40)
        for encoding in (
            "utf-8", "utf-8-sig", "gb18030", "gbk", "utf-16-le",
            "utf-16-be", "utf-16",
        ):
            with self.subTest(encoding=encoding):
                self.path.write_bytes(text.encode(encoding))
                lazy = self._lazy()
                eager = self._eager()
                self.assertTrue(lazy.is_windowed, lazy.encoding)
                self._assert_same(lazy, eager)

    def test_forced_legacy_encodings_match_eager(self) -> None:
        cases = (
            ("big5", _traditional()),
            ("shift_jis", _japanese()),
            ("euc_kr", _korean()),
        )
        for encoding, text in cases:
            with self.subTest(encoding=encoding):
                self.path.write_bytes(text.encode(encoding))
                lazy = M.Book.from_path(
                    self.path, force_encoding=encoding, window_min_bytes=0
                )
                eager = self._eager(force=encoding)
                self.assertTrue(lazy.is_windowed, encoding)
                self._assert_same(lazy, eager)

    def test_crlf_cr_and_bom_do_not_shift_offsets(self) -> None:
        body = "".join(
            f"第{i}章 混合换行\r\n第一段。\r第二段。\n\r\n"
            for i in range(1, 36)
        )
        for encoding in ("utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                raw = body.encode(encoding)
                self.path.write_bytes(raw)
                lazy = self._lazy()
                eager = self._eager()
                self.assertTrue(lazy.is_windowed)
                self._assert_same(lazy, eager)

    def test_emoji_and_other_astral_characters_are_not_split(self) -> None:
        text = "".join(
            f"第{i}章 表情\n开头😀中间🚀结尾𠀀。\n"
            for i in range(1, 31)
        )
        self.path.write_text(text, encoding="utf-8")
        lazy = self._lazy()
        eager = self._eager()
        self.assertTrue(lazy.is_windowed)
        self._assert_same(lazy, eager)
        self.assertIn("😀", lazy.chapter_body(10))

    def test_text_without_chapter_headings_matches_the_single_full_chapter(self) -> None:
        text = "这是一段没有章节标题的长文本，用来验证全文兜底分章。\n" * 2000
        self.path.write_text(text, encoding="utf-8")
        lazy = self._lazy()
        eager = self._eager()
        self.assertTrue(lazy.is_windowed)
        self.assertEqual(lazy.chapter_count, 1)
        self._assert_same(lazy, eager)
        self.assertEqual(lazy.chapter_body(0), eager.chapter_body(0))

    def test_ghost_headings_merge_the_same_way_as_the_eager_splitter(self) -> None:
        # A title-only line followed immediately by the real title line is one
        # chapter in the existing reader.  The streaming index must not count
        # those as two separate chapters (or leave an orphaned ghost chapter).
        text = (
            "第1章 沈河\n\n　　第1章 沈河\n　　静寂的房间中，正文开始。\n"
            "第2章 同名\n第2章 同名\n正文二。\n"
            "第3章 聂风他爹！\n\n第3章 聂风.他爹！\n正文三。\n"
            "第4章 有正文\n这里不是空白，不能合并。\n\n第4章 有正文\n正文四。\n"
        )
        self.path.write_text(text, encoding="utf-8")
        lazy = self._lazy()
        eager = self._eager()
        self.assertTrue(lazy.is_windowed)
        self._assert_same(lazy, eager)
        self.assertEqual(eager.rule_id, None)
        self.assertEqual(lazy.chapter_count, 5)

    def test_heading_only_volume_chapter_keeps_heading_instead_of_blank_body(self) -> None:
        text = (
            "第1卷 光复燕云十六州\n \n"
            "第1章 开端\n　　这是第一章正文。\n"
            "第2卷 风起\n"
            "第2章 后续\n　　这是第二章正文。\n"
        )
        self.path.write_text(text, encoding="utf-8")
        lazy = self._lazy()
        eager = self._eager()
        self.assertTrue(lazy.is_windowed)
        self.assertEqual(lazy.chapter_body(0), "第1卷 光复燕云十六州")
        self.assertEqual(eager.chapter_body(0), "第1卷 光复燕云十六州")
        self.assertEqual(lazy.chapter_body(2), "第2卷 风起")
        self.assertEqual(eager.chapter_body(2), "第2卷 风起")
        self.assertIn("这是第一章正文", lazy.chapter_body(1))
        self.assertNotIn("第1章 开端", lazy.chapter_body(1))

    def test_large_unreadable_file_is_rejected_through_the_window_path(self) -> None:
        self.path.write_bytes(b"\xff" * (M.TXT_WINDOW_MIN_BYTES + 1024))
        with self.assertRaises(M.BookError) as caught:
            M.Book.from_path(self.path)
        message = str(caught.exception)
        self.assertIn("不是可读的文本", message)
        self.assertIn("重新下载", message)

    def test_small_file_forced_window_still_matches_eager(self) -> None:
        text = "第1章 只有一章\n正文😀。\n第2章 第二章\n正文二。\n"
        self.path.write_text(text, encoding="utf-8")
        lazy = self._lazy()
        eager = self._eager()
        self.assertTrue(lazy.is_windowed)
        self._assert_same(lazy, eager)

    def test_invalid_utf8_uses_replacement_consistently(self) -> None:
        text = _novel(40)
        self.path.write_bytes(text.encode("utf-8"))
        raw = self.path.read_bytes()
        # Corrupt one character inside a body, away from any newline boundary.
        at = raw.index("这是第10章的正文".encode("utf-8")) + 3
        self.path.write_bytes(raw[:at] + b"\xff" + raw[at + 1:])
        lazy = self._lazy(force="utf-8")
        eager = self._eager(force="utf-8")
        self.assertTrue(lazy.is_windowed)
        self._assert_same(lazy, eager)

    def test_unsupported_encoding_family_falls_back_to_existing_eager_path(self) -> None:
        text = _novel(10)
        raw = text.encode("utf-32")
        self.path.write_bytes(raw)
        eager = M.Book.from_bytes(raw, str(self.path))
        lazy = M.Book.from_path(self.path, window_min_bytes=0)
        self.assertFalse(lazy.is_windowed)
        self.assertEqual(lazy.text, eager.text)
        self.assertEqual(lazy.chapters, eager.chapters)

    def test_open_book_keeps_no_file_handle_and_missing_later_is_safe(self) -> None:
        text = _novel(40)
        self.path.write_text(text, encoding="utf-8")
        book = self._lazy()
        eager = self._eager()
        self.assertEqual(book.chapter_body(3), eager.chapter_body(3))
        renamed = self.dir / "renamed.txt"
        os.replace(self.path, renamed)  # fails on Windows if the index leaked a handle
        self.addCleanup(lambda: os.replace(renamed, self.path) if renamed.exists() else None)
        self.assertEqual(book.total_chars, len(text))
        # Chapters already in the window remain readable from cache.
        self.assertEqual(book.chapter_body(3), eager.chapter_body(3))
        # The index stores the opened path; after the move it cannot silently
        # read a different file. The UI must show an empty new chapter, not crash.
        self.assertEqual(book.chapter_body(20), "")

    def test_index_roundtrip_all_chapters_and_whole_text(self) -> None:
        text = _novel(40)
        self.path.write_text(text, encoding="utf-8")
        idx = W.build_window_index(str(self.path), self.path.stat().st_size, W.detect_window_encoding(str(self.path), self.path.stat().st_size))
        self.assertEqual(idx.read_all_text(), text)
        self.assertEqual(idx.read_chapters(list(range(40))), {
            i: text[idx.chapters[i].start:idx.chapters[i].end] for i in range(40)
        })

    def test_oversized_single_chapter_is_never_evicted(self) -> None:
        # A single huge chapter cannot be made smaller by widening the window:
        # keeping the current chapter is mandatory, even if it exceeds the cap.
        text = "第1章 巨章\n" + ("长正文。" * 15000)
        self.path.write_text(text, encoding="utf-8")
        with mock.patch.object(M, "TXT_WINDOW_MAX_CHARS", 512):
            lazy = self._lazy()
            eager = self._eager()
            self.assertTrue(lazy.is_windowed)
            self.assertEqual(lazy.chapter_count, 1)
            self._assert_same(lazy, eager)
            self.assertGreater(len(lazy.chapter_body(0)), 512)
            self.assertEqual(lazy.window_cached_indices, (0,))

    def test_bookmark_and_disguise_readers_keep_the_same_chapter_view(self) -> None:
        # Bookmarks derive their excerpt from chapter_body(offset), while the
        # work-disguise view only overlays existing reader widgets.  Neither
        # flow needs the full book; switching chapters must not change either.
        text = _novel(40)
        self.path.write_text(text, encoding="utf-8")
        lazy = self._lazy()
        eager = self._eager()
        bookmark_offset = 9
        for index in (2, 38, 4):
            lazy_body = lazy.chapter_body(index)
            eager_body = eager.chapter_body(index)
            self.assertEqual(lazy_body, eager_body)
            self.assertEqual(lazy.chapter(index).title, eager.chapter(index).title)
            # This is the exact slice used when a bookmark is created.
            self.assertEqual(lazy_body[bookmark_offset:], eager_body[bookmark_offset:])
            self.assertTrue(lazy_body)
        # Full-text compatibility access does not replace the active window.
        self.assertEqual(lazy.text, eager.text)
        self.assertEqual(lazy.chapter_body(4), eager.chapter_body(4))
        self.assertTrue(lazy.is_windowed)


if __name__ == "__main__":
    unittest.main()
