"""Streaming chapter index and byte-range reader for large, plain TXT books.

This module deliberately has no dependency on the eager ``decode_txt()`` result:
it never keeps the decoded book in memory.  It scans the file once, builds the
same chapter table as :mod:`minireader.core.chapters`, and retains only raw byte
ranges.  Chapter text is decoded from those ranges on demand.

The optimised path is only allowed for encodings whose line-feed bytes cannot
occur inside a multi-byte character and whose code units can be walked without
losing alignment.  If an invalid byte sequence makes a decoder state cross a
raw line boundary, the caller falls back to the existing eager path rather than
guessing at character offsets.
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass
from typing import Iterable, Iterator

from .chapters import (
    CHAPTER_RULES,
    Chapter,
    ChapterRule,
    DEFAULT_CHAPTER_RE,
    _FIRST_CHARS,
    _MARK_GUARD,
    SHORT_TITLE_LEN,
    clean_title,
    compile_pattern,
    is_ghost_pair,
    is_volume_heading,
)
from .encoding import (
    _BOMS,
    _CANDIDATES,
    _CONFIDENT_SCORE,
    _KNOWN_ENCODINGS,
    _PLAUSIBLE_SCORE,
    _SAMPLE_BYTES,
    _UNREADABLE_RATIO,
    DecodeError,
    _score,
)


class WindowUnavailable(Exception):
    """The safe streaming path cannot represent this file; use the eager path."""


@dataclass(frozen=True)
class WindowEncoding:
    """Detection result without the decoded text."""

    encoding: str
    codec: str
    label: str
    confident: bool
    notes: list[str]


@dataclass(frozen=True, slots=True)
class _RawMark:
    title: str
    start: int
    end: int
    byte_start: int
    blank_before: bool


_READ_SIZE = 1024 * 1024

# Canonical codec name -> line scanner mode.  Everything in this table is safe:
# none of these encodings can place 0x0A inside a multi-byte character, and the
# two UTF-16 codecs are walked at code-unit alignment by their own scanner.
_SAFE_MODES: dict[str, str] = {
    "utf-8": "single",
    "utf-8-sig": "single",
    "gb18030": "single",
    "gbk": "single",
    "big5": "single",
    "shift_jis": "single",
    "euc_kr": "single",
    "iso8859-1": "single",
    "ascii": "single",
    "utf-16-le": "utf16le",
    "utf-16-be": "utf16be",
}


def _safe_codec(name: str) -> str | None:
    try:
        canonical = codecs.lookup(name).name
    except LookupError:
        return None
    return canonical if canonical in _SAFE_MODES else None


def _read_prefix(path: str, size: int, count: int) -> bytes:
    with open(path, "rb") as fh:
        return fh.read(min(size, count))


def _strict_utf8_file(path: str) -> bool:
    """Return whether the whole byte stream is strict UTF-8.

    Incremental decoding also rejects an incomplete character at EOF.
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(_READ_SIZE)
                if not chunk:
                    break
                decoder.decode(chunk)
            decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def detect_window_encoding(
    path: str, size: int, force: str | None = None
) -> WindowEncoding | None:
    """Mirror decode_txt()'s detection without materialising the whole text.

    ``None`` means the stream can still be decoded by the eager path, but it is
    not one of the safely scannable encodings (for example UTF-32).
    """
    if force:
        try:
            canonical = codecs.lookup(force).name
        except LookupError as exc:
            raise DecodeError(f"未知编码: {force}") from exc
        if canonical == "utf-16":
            head = _read_prefix(path, size, 2)
            if head == codecs.BOM_UTF16_LE:
                canonical = "utf-16-le"
            elif head == codecs.BOM_UTF16_BE:
                canonical = "utf-16-be"
            else:
                return None
        if canonical not in _SAFE_MODES:
            return None
        label = _KNOWN_ENCODINGS.get(force, force.upper())
        return WindowEncoding(force, canonical, label, True, ["手动指定编码"])

    header = _read_prefix(path, size, 4)
    for bom, enc, label in _BOMS:
        if header.startswith(bom):
            codec = _safe_codec(enc)
            if codec is None:
                return None
            return WindowEncoding(enc, codec, label, True, ["按 BOM 判定"])

    sniff = _read_prefix(path, size, 65536)
    has_nul = b"\x00" in sniff
    if not has_nul and _strict_utf8_file(path):
        return WindowEncoding(
            "utf-8", "utf-8", "UTF-8", True, ["严格 UTF-8 解码成功"]
        )

    sample = _read_prefix(path, size, _SAMPLE_BYTES)
    candidates = list(_CANDIDATES)
    if has_nul:
        wide: list[tuple[str, str]] = []
        if size % 2 == 0:
            wide += [("utf-16-le", "UTF-16 LE"), ("utf-16-be", "UTF-16 BE")]
        if size % 4 == 0:
            wide += [("utf-32-le", "UTF-32 LE"), ("utf-32-be", "UTF-32 BE")]
        candidates = wide + candidates

    scored: list[tuple[float, str, str]] = []
    for enc, label in candidates:
        try:
            text = sample.decode(enc, errors="replace")
        except (UnicodeDecodeError, LookupError):
            continue
        scored.append((_score(text), enc, label))
    if not scored:
        return None

    scored.sort(key=lambda row: row[0], reverse=True)
    best_score, enc, label = scored[0]
    confident = best_score >= _CONFIDENT_SCORE
    notes: list[str] = []
    if not confident:
        notes.append("置信度偏低，可能是罕见编码")
        if best_score < _PLAUSIBLE_SCORE and len(scored) > 1:
            notes.append(
                "候选差距很小("
                + "、".join(f"{row[1]}={row[0]:.3f}" for row in scored[:3])
                + ")"
            )
    notes.append("按常用字密度判定")
    codec = _safe_codec(enc)
    if codec is None:
        return None
    return WindowEncoding(enc, codec, label, confident, notes)


def _find_aligned(data: bytes, pattern: bytes, start: int) -> int:
    """Find ``pattern`` starting at an even offset (UTF-16 code-unit alignment)."""
    pos = start
    while True:
        found = data.find(pattern, pos)
        if found < 0:
            return -1
        if found % 2 == 0:
            return found
        pos = found + 1


def _iter_raw_spans(path: str, mode: str) -> Iterator[tuple[int, bytes, bool]]:
    """Yield ``(absolute_start, raw_bytes, ended_with_line_feed)``.

    A span includes its terminator.  CRLF is one terminator; a bare CR is also a
    terminator because the normalised text turns it into one ``\\n``.
    """
    if mode == "single":
        nl_pat = b"\n"
        cr_pat = b"\r"
    elif mode == "utf16le":
        nl_pat = b"\n\x00"
        cr_pat = b"\r\x00"
    elif mode == "utf16be":
        nl_pat = b"\x00\n"
        cr_pat = b"\x00\r"
    else:  # pragma: no cover - internal guard
        raise WindowUnavailable("unknown scan mode")

    pending = b""
    read_total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_READ_SIZE)
            if not chunk:
                break
            base = read_total - len(pending)
            data = pending + chunk
            read_total += len(chunk)
            start = 0
            width = 1 if mode == "single" else 2
            while True:
                if mode == "single":
                    i_n = data.find(nl_pat, start)
                    i_r = data.find(cr_pat, start)
                else:
                    i_n = _find_aligned(data, nl_pat, start)
                    i_r = _find_aligned(data, cr_pat, start)
                if i_n < 0 and i_r < 0:
                    break
                if i_r >= 0 and (i_n < 0 or i_r < i_n):
                    idx = i_r
                    if idx + width >= len(data):
                        # The possible LF of a CRLF may be in the next chunk.
                        break
                    if data[idx + width : idx + width + width] == nl_pat:
                        end = idx + width * 2
                    else:
                        end = idx + width
                else:
                    idx = i_n
                    end = idx + width
                yield base + start, data[start:end], True
                start = end
            pending = data[start:]

    if pending:
        yield read_total - len(pending), pending, False


def _normalize_piece(text: str, *, strip_bom: bool) -> str:
    if strip_bom and text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _iter_decoded_lines(
    path: str, codec: str, mode: str
) -> Iterator[tuple[int, str, bool]]:
    """Yield ``(byte_start, line_without_newline, had_newline)``.

    The incremental decoder is intentionally kept across raw line spans: that
    makes its output identical to decoding the entire file in one stream.  A
    boundary that leaves decoder state behind is rejected (fallback), because
    slicing the file there could otherwise disagree with the eager result.
    """
    decoder = codecs.getincrementaldecoder(codec)(errors="replace")
    first_output = True
    for byte_start, raw, terminated in _iter_raw_spans(path, mode):
        try:
            out = decoder.decode(raw, final=False)
        except (UnicodeDecodeError, LookupError) as exc:  # pragma: no cover
            raise WindowUnavailable("decoder rejected the stream") from exc
        try:
            buffered, flags = decoder.getstate()
        except Exception:  # pragma: no cover - all stdlib decoders support this
            buffered, flags = b"", 0
        if buffered or flags:
            raise WindowUnavailable("decoder state crosses a raw line boundary")
        if first_output and out:
            out = _normalize_piece(out, strip_bom=True)
            first_output = False
        else:
            out = _normalize_piece(out, strip_bom=False)
        if terminated:
            if not out.endswith("\n"):
                raise WindowUnavailable("line terminator crossed a decoder boundary")
            yield byte_start, out[:-1], True
        else:
            yield byte_start, out, False


def _merge_raw(raw: list[_RawMark]) -> list[_RawMark]:
    """Streaming equivalent of chapters.merge_ghost_headings()."""
    if len(raw) < 2:
        return raw
    work = list(raw)
    kept: list[_RawMark] = []
    i = 0
    total = len(work)
    while i < total:
        cur = work[i]
        nxt = work[i + 1] if i + 1 < total else None
        if nxt is not None and nxt.blank_before and is_ghost_pair(cur.title, nxt.title):
            work[i + 1] = _RawMark(
                nxt.title, cur.start, nxt.end, cur.byte_start, cur.blank_before
            )
            i += 1
            continue
        kept.append(cur)
        i += 1
    return kept


def _chapters_from_raw(
    marks: list[_RawMark],
    total_chars: int,
    *,
    last_has_body: bool = True,
) -> list[Chapter]:
    if not marks:
        return [Chapter("全文", 0, total_chars)]
    chapters: list[Chapter] = []
    if marks[0].start > 0:
        chapters.append(Chapter("前言", 0, marks[0].start, preface=True))
    count = len(marks)
    for i, mark in enumerate(marks):
        end = marks[i + 1].start if i + 1 < count else total_chars
        title = mark.title or f"章节 {i + 1}"
        body_empty = (
            marks[i + 1].blank_before if i + 1 < count else (not last_has_body)
        )
        is_vol = bool(body_empty and is_volume_heading(title))
        chapters.append(Chapter(title, mark.start, end, is_volume=is_vol))
    return chapters


@dataclass(frozen=True)
class TxtWindowIndex:
    """The small, persistent part of a windowed TXT book."""

    path: str
    size: int
    encoding: str
    codec: str
    label: str
    confident: bool
    notes: list[str]
    total_chars: int
    chapters: list[Chapter]
    rule_id: str | None
    byte_ranges: list[tuple[int, int]]

    @property
    def chapter_count(self) -> int:
        return len(self.chapters)

    def _decode_segment(self, raw: bytes, byte_start: int) -> str:
        text = raw.decode(self.codec, errors="replace")
        return _normalize_piece(text, strip_bom=byte_start == 0)

    def read_chapters(self, indices: Iterable[int]) -> dict[int, str]:
        """Read/decode only the requested chapters, merging adjacent runs."""
        wanted = sorted({i for i in indices if 0 <= i < self.chapter_count})
        if not wanted:
            return {}
        runs: list[list[int]] = []
        for idx in wanted:
            if not runs or idx != runs[-1][-1] + 1:
                runs.append([idx])
            else:
                runs[-1].append(idx)

        out: dict[int, str] = {}
        for run in runs:
            with open(self.path, "rb") as fh:
                for idx in run:
                    byte_start, byte_end = self.byte_ranges[idx]
                    fh.seek(byte_start)
                    raw = fh.read(byte_end - byte_start)
                    if len(raw) != byte_end - byte_start:
                        raise OSError("文件在打开后发生了截断或变化")
                    text = self._decode_segment(raw, byte_start)
                    expected = self.chapters[idx].end - self.chapters[idx].start
                    if len(text) != expected:
                        raise WindowUnavailable(
                            "章节字节边界与字符偏移不一致，拒绝返回错位正文"
                        )
                    out[idx] = text
        return out

    def read_all_text(self) -> str:
        """Reconstruct the full normalised text for the compatibility property.

        This deliberately does not populate any chapter cache.  Callers that only
        read chapters never pay for this allocation.
        """
        with open(self.path, "rb") as fh:
            raw = fh.read()
        return self._decode_segment(raw, 0)


def build_window_index(
    path: str,
    size: int,
    encoding: WindowEncoding,
    *,
    pattern: str | None = None,
    rule_id: str | None = None,
) -> TxtWindowIndex:
    """Scan a TXT file once and build chapter raw-byte ranges."""
    mode = _SAFE_MODES[encoding.codec]
    custom_pattern = str(pattern).strip() if pattern else ""
    if custom_pattern:
        if not custom_pattern.startswith("^"):
            # Unanchored regexes can match mid-line; delegate safely to eager path.
            raise WindowUnavailable("custom pattern is not line-start anchored")
        pool: list[ChapterRule] = [ChapterRule(rule_id or "custom", custom_pattern)]
    else:
        pool = [
            ChapterRule("default", DEFAULT_CHAPTER_RE),
            *CHAPTER_RULES,
        ]
    regexes = [compile_pattern(rule.source) for rule in pool]
    counts = [0] * len(pool)
    shorts = [0] * len(pool)
    capped = [False] * len(pool)
    raws: list[list[_RawMark]] = [[] for _ in pool]
    has_prev = [False] * len(pool)
    gap_dirty = [False] * len(pool)

    total_chars = 0
    replacements = 0
    sample_parts: list[str] = []
    sample_len = 0
    for byte_start, line, has_newline in _iter_decoded_lines(
        path, encoding.codec, mode
    ):
        chars_here = len(line) + (1 if has_newline else 0)
        line_start = total_chars
        total_chars += chars_here
        replacements += line.count("\ufffd")
        if not custom_pattern and sample_len < 512 * 1024:
            piece = line + ("\n" if has_newline else "")
            sample_parts.append(piece)
            sample_len += len(piece)

        matched: list[int] = []
        matched_set: set[int] = set()
        if custom_pattern or (line and line[0] in _FIRST_CHARS):
            for i, rex in enumerate(regexes):
                if capped[i]:
                    continue
                if rex.match(line) is not None:
                    counts[i] += 1
                    if counts[i] >= _MARK_GUARD:
                        capped[i] = True
                    matched.append(i)
        if matched:
            title = clean_title(line)
            short = len(title) <= SHORT_TITLE_LEN
            matched_set.update(matched)
            for i in matched:
                if short:
                    shorts[i] += 1
                blank_before = (not gap_dirty[i]) if has_prev[i] else False
                raws[i].append(
                    _RawMark(
                        title,
                        line_start,
                        line_start + len(line),
                        byte_start,
                        blank_before,
                    )
                )
                has_prev[i] = True
                gap_dirty[i] = False
        if line.strip():
            for i in range(len(pool)):
                # The heading line itself is not a gap after that heading.
                # Only body lines following it dirty the gap before the next
                # heading.  This mirrors text[cur.end:nxt.start].strip() in
                # merge_ghost_headings(); marking every nonblank line here would
                # silently disable ghost-heading merging in the window path.
                if has_prev[i] and not capped[i] and i not in matched_set:
                    gap_dirty[i] = True

    if total_chars:
        share = replacements / total_chars
        if share >= _UNREADABLE_RATIO:
            percent = round(share * 100)
            raise DecodeError(
                f"这个文件不是可读的文本（{percent}% 的内容无法识别），"
                "多半是下载没完成或文件已损坏，请重新下载一份"
            )

    score_out: dict[str, dict] = {}
    for i, rule in enumerate(pool):
        if counts[i] >= 2:
            score_out[rule.id] = {
                "id": rule.id,
                "source": rule.source,
                "count": counts[i],
                "shortRatio": shorts[i] / counts[i],
            }

    default_merged = _merge_raw(raws[0])
    final_marks: list[_RawMark]
    selected_rule_id: str | None
    selected_pool_idx = 0
    if custom_pattern:
        final_marks = default_merged
        selected_rule_id = rule_id or "custom"
    elif len(default_merged) >= 2:
        final_marks = default_merged
        selected_rule_id = None
    else:
        scored = [score_out[rule.id] for rule in pool if rule.id in score_out]
        usable = [s for s in scored if s["shortRatio"] >= 0.5]
        usable.sort(key=lambda s: (-s["count"], -s["shortRatio"]))
        hit = usable[0] if usable else None
        if hit is not None and hit["count"] > len(default_merged):
            selected_pool_idx = next(i for i, rule in enumerate(pool) if rule.id == hit["id"])
            final_marks = _merge_raw(raws[selected_pool_idx])
            selected_rule_id = hit["id"]
        else:
            # Check the extended Legado-inspired rule library on the leading
            # 512 KB sample before giving up on chapter detection.
            from .txt_toc_rules import detect_best_txt_rule

            ext_hit = detect_best_txt_rule("".join(sample_parts))
            if ext_hit is not None and ext_hit["count"] > len(default_merged):
                raise WindowUnavailable("matched extended TXT TOC rule")
            final_marks = default_merged
            selected_rule_id = None

    last_has_body = bool(gap_dirty[selected_pool_idx]) if final_marks else True
    chapters = _chapters_from_raw(
        final_marks, total_chars, last_has_body=last_has_body
    )

    if not final_marks:
        byte_starts = [0]
    elif final_marks[0].start > 0:
        byte_starts = [0] + [mark.byte_start for mark in final_marks]
    else:
        byte_starts = [mark.byte_start for mark in final_marks]
    byte_ranges = [
        (start, byte_starts[i + 1] if i + 1 < len(byte_starts) else size)
        for i, start in enumerate(byte_starts)
    ]
    if len(byte_ranges) != len(chapters):  # pragma: no cover - invariant
        raise WindowUnavailable("chapter and byte-range counts disagree")

    return TxtWindowIndex(
        path=path,
        size=size,
        encoding=encoding.encoding,
        codec=encoding.codec,
        label=encoding.label,
        confident=encoding.confident,
        notes=list(encoding.notes),
        total_chars=total_chars,
        chapters=chapters,
        rule_id=selected_rule_id,
        byte_ranges=byte_ranges,
    )
