"""Tests for Legado-inspired TXT TOC rule library, volume skipping and dialog UI."""

from __future__ import annotations

import ast
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from minireader.core.chapters import (
    Chapter,
    first_readable_chapter_index,
    is_volume_heading,
    split_chapters_auto,
    step_readable_chapter_index,
)
from minireader.core.model import Book, Progress
from minireader.core.txt_toc_rules import (
    TxtTocRule,
    TxtTocRuleStore,
    detect_best_txt_rule,
    load_builtin_txt_toc_rules,
    preview_txt_rule,
    score_txt_rule,
)

ROOT = Path(__file__).resolve().parents[1]
REAL_VOL_BOOK = Path(r"c:\Users\pc\Downloads\流窜诸天的恶势力(整合分卷版).txt")


class TxtTocRuleCoreTests(unittest.TestCase):
    def test_module_is_qt_free_and_all_builtin_rules_compile(self) -> None:
        path = ROOT / "minireader" / "core" / "txt_toc_rules.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], {"PySide6", "PyQt5", "PyQt6"})
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], {"PySide6", "PyQt5", "PyQt6"})

        rules = load_builtin_txt_toc_rules()
        self.assertGreaterEqual(len(rules), 15)
        for rule in rules:
            with self.subTest(rule=rule.id):
                re.compile(rule.rule, re.MULTILINE)

    def test_rule_store_import_export_and_crud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TxtTocRuleStore(Path(tmp) / "txt_toc_rules.json")
            payload = json.dumps(
                [
                    {"id": "u1", "name": "自定义星号", "rule": r"^\*\s+\S+", "enable": True},
                    {"id": "bad", "name": "坏正则", "rule": r"[unclosed", "enable": True},
                ],
                ensure_ascii=False,
            )
            imported, skipped = store.import_from_text(payload)
            self.assertEqual((imported, skipped), (1, 1))
            self.assertIsNotNone(store.get_rule("u1"))
            self.assertIsNone(store.get_rule("bad"))

            store.add_or_update(TxtTocRule(id="u2", name="更新规则", rule=r"^#\s+\S+"))
            self.assertIsNotNone(store.get_rule("u2"))
            self.assertTrue(store.delete_rule("u1"))
            self.assertFalse(store.delete_rule("missing"))
            exported = json.loads(store.export_to_text())
            self.assertTrue(any(item["id"] == "u2" for item in exported))

    def test_extended_rules_detect_nonstandard_formats(self) -> None:
        samples = {
            "num_sep": "1、启程之日\n正文内容一。\n2、初遇风波\n正文内容二。\n3、重返故土\n正文内容三。\n",
            "body_prefix": "正文 序幕\n正文内容一。\n正文 变局\n正文内容二。\n正文 落幕\n正文内容三。\n",
            "star": "☆、初章\n正文一。\n☆、二章\n正文二。\n☆、三章\n正文三。\n",
            "vol_short": "卷一 风起\n内容一。\n卷二 云涌\n内容二。\n卷三 雷动\n内容三。\n",
        }
        for label, text in samples.items():
            with self.subTest(sample=label):
                split = split_chapters_auto(text)
                self.assertEqual(len(split.chapters), 3)
                best = detect_best_txt_rule(text)
                self.assertIsNotNone(best)

    def test_scorer_penalises_prose_periods_and_preview_reports_volumes(self) -> None:
        prose = "1、这是一个非常长而且包含句号的正文句子。还有第二句。第三句。\n内容。\n" * 4
        self.assertIsNone(score_txt_rule(prose, r"^\d+、.+"))

        vol_text = "第1卷 光复\n \n第1章 开始\n正文一。\n第2卷 白手\n第2章 继续\n正文二。\n"
        preview = preview_txt_rule(vol_text, "")
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["count"], 4)
        self.assertEqual(preview["volume_count"], 2)
        self.assertTrue(preview["sample_titles"][0]["is_volume"])
        self.assertFalse(preview["sample_titles"][1]["is_volume"])

    def test_volume_tagging_and_skip_parity_between_windowed_and_eager(self) -> None:
        text = (
            "第1卷 光复燕云十六州\n \n"
            "第1章 开端\n　　故事正式开始了。\n"
            "第2卷 白手起家\n"
            "第2章 发展\n　　主角继续前进。\n"
            "第3卷 结尾有正文\n　　这一卷标题下面直接有内容，不能标成空卷。\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "vol.txt"
            path.write_text(text, encoding="utf-8")
            eager = Book.from_bytes(text.encode("utf-8"), str(path))
            lazy = Book.from_path(path, window_min_bytes=0)

        self.assertTrue(lazy.is_windowed)
        self.assertEqual(lazy.chapters, eager.chapters)
        self.assertTrue(is_volume_heading("第1卷 光复燕云十六州"))
        self.assertFalse(is_volume_heading("第1章 开端"))
        self.assertTrue(lazy.is_volume_chapter(0))
        self.assertFalse(lazy.is_volume_chapter(1))
        self.assertTrue(lazy.is_volume_chapter(2))
        self.assertFalse(lazy.is_volume_chapter(3))
        self.assertFalse(lazy.is_volume_chapter(4))  # has body text!

        self.assertEqual(lazy.first_readable_chapter(), 1)
        self.assertEqual(lazy.step_readable_chapter(1, 1), 3)
        self.assertEqual(lazy.step_readable_chapter(3, -1), 1)
        self.assertEqual(lazy.step_readable_chapter(1, -1), 1)
        self.assertEqual(step_readable_chapter_index(lazy.chapters, 4, 1), 4)
        self.assertEqual(first_readable_chapter_index([Chapter("第1卷 A", 0, 5, is_volume=True)]), 0)

    def test_progress_chapter_rule_roundtrip_and_old_dict_compat(self) -> None:
        old = Progress.from_dict({"chapter": 3, "offset": 120})
        self.assertEqual(old.chapter_rule, "")
        saved = Progress(chapter=2, offset=50, chapter_rule="legado_num_sep")
        reloaded = Progress.from_dict(saved.to_dict())
        self.assertEqual(reloaded.chapter_rule, "legado_num_sep")

    @unittest.skipUnless(REAL_VOL_BOOK.is_file(), "real volume TXT not present")
    def test_real_volume_book_skips_all_46_volume_dividers(self) -> None:
        book = Book.from_path(REAL_VOL_BOOK)
        vol_count = sum(1 for i in range(book.chapter_count) if book.is_volume_chapter(i))
        self.assertEqual(vol_count, 46)
        self.assertEqual(book.first_readable_chapter(), 1)
        self.assertIn("第1章", book.chapters[1].title)
        self.assertEqual(book.step_readable_chapter(54, 1), 56)
        self.assertEqual(book.step_readable_chapter(56, -1), 54)


class TocRuleDialogAndPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from minireader.qt import QApplication

        cls._app = QApplication.instance() or QApplication([])

    def test_toc_panel_volume_role_and_rule_button_signal(self) -> None:
        from minireader.qt import Qt
        from minireader.ui.toc_panel import TocPanel

        panel = TocPanel()
        try:
            fired = []
            panel.ruleRequested.connect(lambda: fired.append(True))
            panel.set_chapters(["第1卷 A", "第1章 开端"], volume_flags=[True, False])
            panel.set_rule_button_visible(True)
            panel.rule_button.click()
            self.assertEqual(fired, [True])
            tip = panel.model.data(panel.model.index(0), Qt.ToolTipRole)
            self.assertIn("卷标", tip)
        finally:
            panel.deleteLater()

    def test_toc_rule_dialog_previews_and_applies_custom_rule(self) -> None:
        from minireader.ui.toc_rule_dialog import TocRuleDialog

        sample = "1、甲\n正文一。\n2、乙\n正文二。\n3、丙\n正文三。\n"
        with tempfile.TemporaryDirectory() as tmp:
            store = TxtTocRuleStore(Path(tmp) / "txt_toc_rules.json")
            dlg = TocRuleDialog(sample_text=sample, rule_store=store)
            try:
                self.assertIn("共 3 章", dlg.meta_label.text())
                dlg.pattern_edit.setText(r"^\d+、.+")
                dlg._apply()
                self.assertEqual(dlg.selected_rule, r"custom:^\d+、.+")
            finally:
                dlg.deleteLater()


if __name__ == "__main__":
    unittest.main()
