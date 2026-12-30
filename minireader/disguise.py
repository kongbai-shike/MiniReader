"""工作伪装视图的纯文本内核（零 Qt，可在无窗口环境直接单测）。

把当前章节正文渲染成两种在工位上乍一看完全合理的文本：

* ``log``  - 服务运行日志（时间戳 + 对齐的级别列 + 模块标签 + 正文）；
* ``code`` - Python 源码（行号 + 模块骨架 + 函数体内的 ``#`` 注释行）。

设计约束：
* **不丢正文**。段落只压平首尾缩进与内部连续空白，不做字数截断；只有单章
  段落数超过 ``max_lines`` 这种极端情况才截断尾部段落。
* **确定性**。同一种子（调用方传章节号）得到完全相同的输出，重绘、切主题、
  改字号重排时不会每刷新一次时间戳就乱跳，看起来像时间静止的假日志。
* **永不抛异常**。非字符串输入、坏 ``seed`` / ``width`` 全部安全降级。
"""

from __future__ import annotations

from datetime import datetime, timedelta
import unicodedata

DISGUISE_OFF = "off"
DISGUISE_LOG = "log"
DISGUISE_CODE = "code"
DISGUISE_KINDS = (DISGUISE_OFF, DISGUISE_LOG, DISGUISE_CODE)

DISGUISE_LABELS = {
    DISGUISE_OFF: "关闭",
    DISGUISE_LOG: "服务日志",
    DISGUISE_CODE: "代码注释",
}

# OS 窗口标题（window_title()）与标题栏中间 label 用的短标题。
DISGUISE_WINDOW_TITLES = {
    DISGUISE_LOG: "server.log - 运行日志",
    DISGUISE_CODE: "pipeline.py - Visual Studio Code",
}
DISGUISE_TITLE_LABELS = {
    DISGUISE_LOG: "server.log",
    DISGUISE_CODE: "pipeline.py",
}
DISGUISE_STATUS_TEXT = {
    DISGUISE_LOG: "tail -f · server.log",
    DISGUISE_CODE: "Python 3 · UTF-8 · CRLF",
}

_BASE_TIME = datetime(2026, 12, 25, 9, 30, 0)
_LOG_LEVELS = ("INFO", "INFO", "INFO", "DEBUG", "INFO", "TRACE", "INFO", "WARN")
_LOG_TAGS = ("api-01", "worker-02", "cache-01", "sync-03", "io-02", "index-01")

# 代码骨架行；正文注释穿插在 run_pipeline() 的循环体里。
_CODE_HEADER = (
    "from __future__ import annotations",
    "",
    "import logging",
    "from dataclasses import dataclass",
    "from typing import Any, Iterable",
    "",
    "logger = logging.getLogger(__name__)",
    "",
    "",
    "@dataclass(slots=True)",
    "class PipelineConfig:",
    "    batch_size: int = 32",
    "    timeout_ms: int = 1500",
    "    retry_limit: int = 3",
    "",
    "",
    "def run_pipeline(items: Iterable[dict[str, Any]], config: PipelineConfig) -> int:",
    '    """Process queued records and return the number of completed items."""',
    "    total = 0",
    "    for index, item in enumerate(items):",
    "        # ---- record payload ------------------------------------------------",
)
_CODE_FOOTER = (
    "        total += 1",
    "",
    "    logger.info(\"pipeline finished: %s items\", total)",
    "    return total",
)


def next_disguise_kind(kind: str) -> str:
    """Cycle ``off -> log -> code -> off``; unknown values restart at ``off``."""
    try:
        index = DISGUISE_KINDS.index(kind)
    except (ValueError, TypeError):
        return DISGUISE_OFF
    return DISGUISE_KINDS[(index + 1) % len(DISGUISE_KINDS)]


def display_width(text: str) -> int:
    """Terminal-style column width: CJK wide/fullwidth = 2, other printable = 1."""
    try:
        value = str(text or "")
    except Exception:  # noqa: BLE001
        return 0
    total = 0
    for ch in value:
        if not ch.isprintable():
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def _char_width(ch: str) -> int:
    if not ch.isprintable():
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def wrap_display(text: str, width: int) -> list[str]:
    """Wrap ``text`` to ``width`` display columns without losing characters.

    Prefers breaking at spaces and punctuation boundaries so English words are
    not split mid-token when a space is nearby; CJK text can break anywhere.
    Returns ``[]`` for blank input and always returns at least one line for
    non-blank input.
    """
    try:
        columns = int(width)
    except Exception:  # noqa: BLE001
        columns = 40
    columns = max(8, columns)
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return []

    lines: list[str] = []
    remaining = cleaned
    while remaining:
        if display_width(remaining) <= columns:
            lines.append(remaining.strip())
            break
        used = 0
        cut = 0          # hard character cut index
        last_break = -1  # index just after a preferred break point
        for index, ch in enumerate(remaining):
            w = _char_width(ch)
            if used + w > columns:
                break
            used += w
            cut = index + 1
            if ch == " " or unicodedata.category(ch).startswith("P") or w == 2:
                last_break = cut
        if cut <= 0:
            cut = 1  # a single glyph wider than the budget must still make progress
        chosen = cut
        # Only backtrack to a soft break if it does not waste more than 40% of a line.
        if last_break > 0 and last_break < cut and display_width(remaining[:last_break]) >= columns * 0.6:
            chosen = last_break
        line = remaining[:chosen].strip()
        if line:
            lines.append(line)
        remaining = remaining[chosen:].lstrip(" ")
    return lines or [cleaned]


def _paragraphs(text: object) -> list[str]:
    if not isinstance(text, str) or not text:
        return []
    normalised = text.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    for raw in normalised.split("\n"):
        line = " ".join(raw.split())
        if line:
            out.append(line)
    return out


def format_work_disguise(
    text: object,
    kind: str,
    *,
    seed: int = 0,
    width: int = 36,
    max_lines: int = 1200,
) -> str:
    """Render chapter ``text`` as ``kind`` (``off``/``log``/``code``).

    ``width`` is the display-column budget for the *body* of each code comment
    line (the line-number and ``#`` prefixes are added on top). For ``log`` the
    prefix is fixed and long lines wrap naturally in the text widget, just like
    a real terminal tail.
    """
    if kind not in (DISGUISE_LOG, DISGUISE_CODE):
        return text if isinstance(text, str) else str(text or "")

    try:
        seed_int = int(seed)
    except Exception:  # noqa: BLE001
        seed_int = 0
    try:
        limit = max(1, min(int(max_lines), 10000))
    except Exception:  # noqa: BLE001
        limit = 1200

    paragraphs = _paragraphs(text)
    if len(paragraphs) > limit:
        paragraphs = paragraphs[:limit]

    if kind == DISGUISE_LOG:
        return _format_log(paragraphs, seed_int)
    return _format_code(paragraphs, width)


def _format_log(paragraphs: list[str], seed: int) -> str:
    base_ms = ((seed * 17) % 3600) * 1000
    total_ms = base_ms + abs(seed * 29) % 900
    lines: list[str] = []
    items = paragraphs or ["health check ok, awaiting next record batch"]
    for index, body in enumerate(items):
        if index:
            total_ms += 700 + ((index * 53 + seed * 11) % 3800)
        moment = _BASE_TIME + timedelta(milliseconds=total_ms)
        level = _LOG_LEVELS[(index * 5 + seed) % len(_LOG_LEVELS)]
        tag = _LOG_TAGS[(index + seed) % len(_LOG_TAGS)]
        stamp = f"{moment.strftime('%H:%M:%S')}.{total_ms % 1000:03d}"
        lines.append(f"{stamp} [{level:<5}] [{tag}] {body}")
    return "\n".join(lines)


def _format_code(paragraphs: list[str], width: int) -> str:
    body_budget = max(10, width)
    raw_lines: list[str] = list(_CODE_HEADER)
    items = paragraphs or ["No pending records in the current batch; worker idle."]
    for index, para in enumerate(items):
        wrapped = wrap_display(para, body_budget)
        for piece in wrapped:
            raw_lines.append(f"        # {piece}")
        # Blank separator line between paragraphs, like real commented notes.
        raw_lines.append("")
    raw_lines.extend(_CODE_FOOTER)
    return "\n".join(
        f"{number:>4}  {line}" for number, line in enumerate(raw_lines, start=1)
    )
