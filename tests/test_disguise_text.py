"""工作伪装纯文本内核测试：无 Qt、确定性、不丢正文、任何坏输入都不抛异常。"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

from minireader.disguise import (
    DISGUISE_CODE,
    DISGUISE_KINDS,
    DISGUISE_LOG,
    DISGUISE_OFF,
    display_width,
    format_work_disguise,
    next_disguise_kind,
    wrap_display,
)


def _stamp_ms(line: str) -> int:
    stamp = line.split(" ", 1)[0]
    hms, frac = stamp.split(".")
    h, m, s = (int(part) for part in hms.split(":"))
    return ((h * 3600 + m * 60 + s) * 1000) + int(frac)


class TestDisguisePrimitives(unittest.TestCase):
    def test_module_is_pure_python_without_qt(self) -> None:
        path = Path(__file__).resolve().parent.parent / "minireader" / "disguise.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        self.assertFalse(any("qt" in name.lower() or "ui" == name.split(".")[0] for name in imported), imported)

    def test_cycle_and_unknown_kind(self) -> None:
        self.assertEqual(next_disguise_kind(DISGUISE_OFF), DISGUISE_LOG)
        self.assertEqual(next_disguise_kind(DISGUISE_LOG), DISGUISE_CODE)
        self.assertEqual(next_disguise_kind(DISGUISE_CODE), DISGUISE_OFF)
        self.assertEqual(next_disguise_kind("bogus"), DISGUISE_OFF)
        self.assertEqual(DISGUISE_KINDS, ("off", "log", "code"))

    def test_display_width_counts_cjk_as_two(self) -> None:
        self.assertEqual(display_width("abc"), 3)
        self.assertEqual(display_width("中国"), 4)
        self.assertEqual(display_width("中a"), 3)
        self.assertEqual(display_width("\n\t"), 0)
        self.assertEqual(display_width(None), 0)

    def test_wrap_display_preserves_all_non_space_characters_and_width(self) -> None:
        source = "Spring breeze crosses the river again, 春风又绿江南岸，明月何时照我还。1234567890"
        for width in (8, 12, 24, 60):
            with self.subTest(width=width):
                lines = wrap_display(source, width)
                self.assertTrue(lines)
                joined = "".join(lines).replace(" ", "")
                self.assertEqual(joined, " ".join(source.split()).replace(" ", ""))
                for line in lines:
                    self.assertLessEqual(display_width(line), max(8, width))

    def test_wrap_display_survives_hostile_inputs(self) -> None:
        self.assertEqual(wrap_display("", 20), [])
        self.assertEqual(wrap_display(None, 20), [])
        for width in (None, "abc", -50, 0, object()):
            lines = wrap_display("一二三四五六七八九十", width)
            self.assertTrue(lines)
            self.assertEqual("".join(lines), "一二三四五六七八九十")


class TestFormatWorkDisguise(unittest.TestCase):
    def test_off_and_unknown_return_source_unchanged(self) -> None:
        text = "第一段\n\n第二段"
        self.assertEqual(format_work_disguise(text, DISGUISE_OFF), text)
        self.assertEqual(format_work_disguise(text, "weird"), text)

    def test_log_view_has_aligned_levels_and_strictly_increasing_timestamps(self) -> None:
        body = "张三推开窗户，外面下着小雨。\n\n李四在街角等他，手里拿着一把黑伞。"
        out = format_work_disguise(body, DISGUISE_LOG, seed=7)
        lines = out.splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertRegex(line, r"^\d{2}:\d{2}:\d{2}\.\d{3} \[(INFO |WARN |DEBUG|TRACE)\] \[[a-z]+-\d{2}\] ")
        self.assertIn("张三推开窗户，外面下着小雨。", lines[0])
        self.assertIn("李四在街角等他，手里拿着一把黑伞。", lines[1])
        self.assertLess(_stamp_ms(lines[0]), _stamp_ms(lines[1]))

    def test_log_view_is_deterministic_per_seed(self) -> None:
        body = "甲" * 50 + "\n" + "乙" * 50
        a1 = format_work_disguise(body, DISGUISE_LOG, seed=3)
        a2 = format_work_disguise(body, DISGUISE_LOG, seed=3)
        b = format_work_disguise(body, DISGUISE_LOG, seed=99)
        self.assertEqual(a1, a2)
        self.assertNotEqual(a1, b)

    def test_code_view_wraps_into_comment_lines_without_losing_body(self) -> None:
        body = "这是一个足够长的中文段落用来验证折行之后每一个汉字都不会丢失也不会重复出现顺序也完全正确。"
        out = format_work_disguise(body, DISGUISE_CODE, width=16)
        self.assertTrue(out.startswith("   1  from __future__ import annotations"))
        self.assertIn("def run_pipeline(", out)
        # Only collect the body comments between the banner and the footer code.
        collected: list[str] = []
        in_body = False
        for line in out.splitlines():
            if "record payload" in line:
                in_body = True
                continue
            if in_body and "total += 1" in line:
                break
            if in_body and "        # " in line:
                collected.append(line.split("        # ", 1)[1])
        self.assertEqual("".join(collected).replace(" ", ""), body)

    def test_never_raises_on_bad_inputs_and_respects_max_lines(self) -> None:
        for bad in (None, 123, ["a"], {"x": 1}, object()):
            self.assertIsInstance(format_work_disguise(bad, DISGUISE_LOG), str)
            self.assertIsInstance(format_work_disguise(bad, DISGUISE_CODE), str)
        many = "\n".join(f"段落{i}" for i in range(50))
        out = format_work_disguise(many, DISGUISE_LOG, max_lines=5)
        self.assertEqual(len(out.splitlines()), 5)
        self.assertIn("段落0", out)
        self.assertNotIn("段落5\n", out + "\n")
