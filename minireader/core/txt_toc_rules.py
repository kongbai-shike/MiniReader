"""Legado-inspired local TXT TOC rule library, scorer and preview helpers.

Pure stdlib, zero Qt imports.  The built-in rules are adapted from standard
Chinese/English web-novel heading conventions (including Legado's
``txtTocRule.json`` schema) and verified to compile cleanly under Python's
``re`` engine (no variable-width lookbehinds).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

__all__ = [
    "TxtTocRule",
    "load_builtin_txt_toc_rules",
    "TxtTocRuleStore",
    "score_txt_rule",
    "detect_best_txt_rule",
    "preview_txt_rule",
]

_CN_NUM = r"[0-9０-９〇零一二两三四五六七八九十百千万壹贰叁肆伍陆柒捌玖拾佰仟]+"
_SPECIAL = r"(?:序章|楔子|正文(?!完|结)|终章|后记|尾声|番外|完本感言)"
_H = r"[ \t\u3000]"
_CN_DIGIT_MAP = {
    "零": 0, "〇": 0, "一": 1, "壹": 1, "二": 2, "两": 2, "贰": 2,
    "三": 3, "叁": 3, "四": 4, "肆": 4, "五": 5, "伍": 5, "六": 6,
    "陆": 6, "七": 7, "柒": 7, "八": 8, "捌": 8, "九": 9, "玖": 9,
}
_CN_UNIT_MAP = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000, "万": 10000}
_EXTRACT_NUM_RE = re.compile(
    rf"(?:第{_H}*)?({_CN_NUM}){_H}*(?:[章节回卷集部篇话页])"
)
_EXTRACT_LEAD_NUM_RE = re.compile(rf"^{_H}*({_CN_NUM})(?:[:：,.， 、_—\-]|\s*$)")
_VOL_TITLE_RE = re.compile(
    rf"^{_H}*(?:第{_H}*{_CN_NUM}{_H}*[卷部篇]|卷{_H}*{_CN_NUM})"
)
_MAX_MATCHES = 50_000
_SHORT_LIMIT = 40


@dataclass(frozen=True)
class TxtTocRule:
    """One local TXT chapter-matching rule (Legado ``txtTocRule.json`` compatible)."""

    id: str
    name: str
    rule: str
    example: str = ""
    enabled: bool = True
    serial_number: int = 0
    builtin: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "rule": self.rule,
            "example": self.example,
            "enable": bool(self.enabled),
            "serialNumber": int(self.serial_number),
            "builtin": bool(self.builtin),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, builtin: bool = False) -> "TxtTocRule":
        raw_id = data.get("id")
        rule_id = str(raw_id).strip() if raw_id not in (None, "") else f"u_{uuid.uuid4().hex[:8]}"
        name = str(data.get("name") or rule_id).strip()
        pattern = str(data.get("rule") or "")
        example = str(data.get("example") or "")
        enabled = bool(data.get("enable", data.get("enabled", True)))
        try:
            serial = int(data.get("serialNumber", data.get("serial_number", 0)))
        except (TypeError, ValueError):
            serial = 0
        return cls(
            id=rule_id,
            name=name,
            rule=pattern,
            example=example,
            enabled=enabled,
            serial_number=serial,
            builtin=bool(builtin or data.get("builtin", False)),
        )


_BUILTIN_DEFS: tuple[tuple[str, str, str, str, bool, int], ...] = (
    (
        "legado_toc",
        "目录（标准中文章节）",
        rf"^{_H}{{0,4}}(?:{_SPECIAL}|第{_H}{{0,4}}{_CN_NUM}{_H}{{0,4}}(?:章|节(?!课)|卷|集(?![合和])|部(?![分赛游])|篇(?!张))).{{0,30}}$",
        "第一章 标准的标题",
        True,
        1,
    ),
    (
        "legado_toc_light",
        "目录（含回/话，古典与轻小说）",
        rf"^{_H}{{0,4}}(?:{_SPECIAL}|第{_H}{{0,4}}{_CN_NUM}{_H}{{0,4}}(?:章|节(?!课)|卷|集(?![合和])|部(?![分赛游])|回(?![合来事去])|场(?![和合比电是])|话|篇(?!张))).{{0,30}}$",
        "第一回 话说天下大势",
        True,
        2,
    ),
    (
        "legado_toc_intro",
        "目录（含简介/前言/文案）",
        rf"^{_H}{{0,4}}(?:(?:内容|文章)?简介|文案|前言|{_SPECIAL}|第{_H}{{0,4}}{_CN_NUM}{_H}{{0,4}}(?:章|节(?!课)|卷|集(?![合和])|部(?![分赛游])|回(?![合来事去])|篇(?!张))).{{0,30}}$",
        "简介 老夫诸葛村夫",
        False,
        3,
    ),
    (
        "legado_num_sep",
        "数字 分隔符 标题",
        rf"^{_H}{{0,4}}\d{{1,5}}[:：,.， 、_—\-].{{1,30}}$",
        "1、这个就是标题",
        True,
        4,
    ),
    (
        "legado_cn_num_sep",
        "大写数字 分隔符 标题",
        rf"^{_H}{{0,4}}(?:{_SPECIAL}|[零〇一二两三四五六七八九十百千万壹贰叁肆伍陆柒捌玖拾佰仟]{{1,8}}章?)[ 、_—\-].{{1,30}}$",
        "二十四章 标题",
        True,
        5,
    ),
    (
        "legado_mixed_sep",
        "数字混合 分隔符 标题",
        rf"^{_H}{{0,4}}(?:{_SPECIAL}|[零〇一二两三四五六七八九十百千万壹贰叁肆伍陆柒捌玖拾佰仟]{{1,8}}章?[ 、_—\-]|\d{{1,5}}章?[:：,.， 、_—\-]).{{0,30}}$",
        "二百二十章 标题",
        False,
        6,
    ),
    (
        "legado_body_prefix",
        "正文 标题/序号",
        rf"^{_H}{{0,4}}正文{_H}{{1,4}}.{{0,20}}$",
        "正文 第1章 启程",
        True,
        7,
    ),
    (
        "legado_en_chapter",
        "Chapter / Section / Part",
        rf"^{_H}{{0,4}}(?:[Cc]hapter|[Ss]ection|[Pp]art|ＰＡＲＴ|[Nn][Oo]\.|[Ee]pisode)\s{{0,4}}\d{{1,4}}.{{0,30}}$",
        "Chapter 1 Beginning",
        True,
        8,
    ),
    (
        "legado_bracket_num",
        "特殊符号 序号 标题",
        rf"^{_H}{{0,4}}[【〔〖「『〈［\[](?:第|[Cc]hapter){_CN_NUM}[章节卷回话].{{0,24}}$",
        "【第一章 启程】",
        True,
        9,
    ),
    (
        "legado_symbol_pair",
        "成对符号 标题",
        rf"^{_H}{{0,4}}(?:[\[〈「『〖〔《（【\(][^\n]{{1,30}}[\)】）》〕〗』」〉\]]|{_SPECIAL}){_H}{{0,4}}$",
        "『加个直角引号更专业』",
        False,
        10,
    ),
    (
        "legado_symbol_single",
        "☆/★ 符号标题",
        rf"^{_H}{{0,4}}(?:[☆★✦✧].{{1,30}}|{_SPECIAL}){_H}{{0,4}}$",
        "☆、晋江格式标题",
        True,
        11,
    ),
    (
        "legado_vol_short",
        "卷/章 序号 标题",
        rf"^{_H}{{0,4}}(?:{_SPECIAL}|[卷章]{_CN_NUM}){_H}{{0,4}}.{{0,30}}$",
        "卷五 开源盛世",
        True,
        12,
    ),
    (
        "legado_title_paren_num",
        "标题（序号）",
        rf"^{_H}{{0,4}}[\u4e00-\u9fa5]{{1,20}}{_H}{{0,4}}[(（]{_CN_NUM}[)）]{_H}{{0,4}}$",
        "标题后面有括号(12)",
        True,
        13,
    ),
    (
        "legado_title_num",
        "标题 序号",
        rf"^{_H}{{0,4}}[\u4e00-\u9fa5]{{1,20}}{_H}{{0,4}}{_CN_NUM}{_H}{{0,4}}$",
        "标题后面数字124",
        False,
        14,
    ),
    (
        "legado_pure_num",
        "纯数字标题",
        rf"^{_H}{{0,4}}\d{{1,5}}\.?{_H}{{0,4}}$",
        "12",
        False,
        15,
    ),
    (
        "legado_pure_cn_num",
        "纯大写数字标题",
        rf"^{_H}{{0,4}}[零〇一二两三四五六七八九十百千万壹贰叁肆伍陆柒捌玖拾佰仟]{{1,12}}{_H}{{0,4}}$",
        "一百七十",
        False,
        16,
    ),
    (
        "legado_equals",
        "===标题===",
        rf"^{_H}{{0,4}}={{3,6}}[^=\n]{{1,40}}={{2,6}}{_H}{{0,4}}$",
        "===第一章===",
        False,
        17,
    ),
    (
        "legado_split_read",
        "分节/分页/分段阅读",
        rf"^{_H}{{0,4}}(?:.{{0,15}}分[页节章段]阅读[-_ ]|第{_H}{{0,4}}{_CN_NUM}{_H}{{0,4}}[页节]).{{0,30}}$",
        "分节阅读 1",
        False,
        18,
    ),
    (
        "legado_generic",
        "通用激进规则",
        rf"(?im)^{_H}{{0,4}}(?:[引楔]子|正文(?!完|结)|[引序前]言|[序终]章|扉页|[上中下][部篇卷]|卷首语|后记|尾声|番外|={{2,4}}|第{_H}{{0,4}}{_CN_NUM}{_H}{{0,4}}(?:章|节(?!课)|卷|页[、 {_H}]|集(?![合和])|部(?![分是门落])|篇(?!张))).{{0,40}}$|^{_H}{{0,4}}{_CN_NUM}[、. {_H}].{{1,20}}$",
        "适配非常用格式",
        False,
        19,
    ),
)


def load_builtin_txt_toc_rules() -> list[TxtTocRule]:
    """Return built-in Legado-inspired local TXT TOC rules in priority order."""
    return [
        TxtTocRule(
            id=rid,
            name=name,
            rule=pattern,
            example=example,
            enabled=enabled,
            serial_number=serial,
            builtin=True,
        )
        for rid, name, pattern, example, enabled, serial in _BUILTIN_DEFS
    ]


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class TxtTocRuleStore:
    """User-customisable TXT TOC rule store persisted as Legado-compatible JSON."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def _load_user_rules(self) -> list[TxtTocRule]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            return []
        if not isinstance(raw, list):
            return []
        out: list[TxtTocRule] = []
        for item in raw:
            if isinstance(item, Mapping) and str(item.get("rule") or "").strip():
                out.append(TxtTocRule.from_dict(item, builtin=False))
        return out

    def _save_user_rules(self, rules: Sequence[TxtTocRule]) -> None:
        _atomic_write_json(self.path, [rule.to_dict() for rule in rules])

    def list_rules(self, *, enabled_only: bool = False) -> list[TxtTocRule]:
        builtins = load_builtin_txt_toc_rules()
        user_rules = self._load_user_rules()
        merged = [*builtins, *user_rules]
        if enabled_only:
            merged = [r for r in merged if r.enabled]
        return merged

    def get_rule(self, rule_id: str) -> TxtTocRule | None:
        target = str(rule_id or "")
        for rule in self.list_rules():
            if rule.id == target:
                return rule
        return None

    def add_or_update(self, rule: TxtTocRule) -> None:
        users = [r for r in self._load_user_rules() if r.id != rule.id]
        users.append(
            TxtTocRule(
                id=rule.id,
                name=rule.name,
                rule=rule.rule,
                example=rule.example,
                enabled=rule.enabled,
                serial_number=rule.serial_number,
                builtin=False,
            )
        )
        self._save_user_rules(users)

    def delete_rule(self, rule_id: str) -> bool:
        target = str(rule_id or "")
        users = self._load_user_rules()
        kept = [r for r in users if r.id != target]
        if len(kept) == len(users):
            return False
        self._save_user_rules(kept)
        return True

    def import_from_text(self, json_text: str) -> tuple[int, int]:
        """Import a Legado ``txtTocRule.json`` array. Returns ``(imported, skipped)``."""
        raw = json.loads(json_text)
        if not isinstance(raw, list):
            raise ValueError("规则文件顶层必须是 JSON 数组")
        existing = {r.id: r for r in self._load_user_rules()}
        imported = 0
        skipped = 0
        for item in raw:
            if not isinstance(item, Mapping):
                skipped += 1
                continue
            pattern = str(item.get("rule") or "").strip()
            if not pattern:
                skipped += 1
                continue
            try:
                re.compile(pattern, re.MULTILINE)
            except re.error:
                skipped += 1
                continue
            rec = TxtTocRule.from_dict(item, builtin=False)
            existing[rec.id] = rec
            imported += 1
        self._save_user_rules(list(existing.values()))
        return imported, skipped

    def export_to_text(self) -> str:
        return json.dumps(
            [r.to_dict() for r in self.list_rules()],
            ensure_ascii=False,
            indent=2,
        )


def _cn_to_int(token: str) -> int | None:
    if not token:
        return None
    ascii_digits = token.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if ascii_digits.isdigit():
        return int(ascii_digits)
    total = 0
    section = 0
    num = 0
    for ch in token:
        if ch in _CN_DIGIT_MAP:
            num = _CN_DIGIT_MAP[ch]
        elif ch == "万":
            section = (section + (num or 1)) * 10000
            total += section
            section = 0
            num = 0
        elif ch in _CN_UNIT_MAP:
            section += (num or 1) * _CN_UNIT_MAP[ch]
            num = 0
        else:
            return None
    return total + section + num


def _extract_number(title: str) -> int | None:
    m = _EXTRACT_NUM_RE.search(title)
    if m is None:
        m = _EXTRACT_LEAD_NUM_RE.match(title)
    if m is None:
        return None
    return _cn_to_int(m.group(1))


def _monotonic_ratio(titles: Sequence[str]) -> float:
    nums = [n for t in titles if (n := _extract_number(t)) is not None]
    if len(nums) < 2:
        return 0.5
    good = 0
    pairs = len(nums) - 1
    for prev, cur in zip(nums, nums[1:]):
        if cur == prev + 1 or (prev < cur <= prev + 5) or cur == 1:
            good += 1
    return good / pairs if pairs else 0.5


def score_txt_rule(text: str, rule: TxtTocRule | str) -> dict[str, Any] | None:
    """Score one TXT TOC rule with empty-chapter, prose-period and monotonicity checks."""
    pattern = rule.rule if isinstance(rule, TxtTocRule) else str(rule or "")
    rule_id = rule.id if isinstance(rule, TxtTocRule) else "custom"
    rule_name = rule.name if isinstance(rule, TxtTocRule) else "自定义规则"
    if not pattern.strip():
        return None
    try:
        rex = re.compile(pattern, re.MULTILINE)
    except re.error:
        return None

    hits: list[tuple[int, int, str]] = []
    for idx, match in enumerate(rex.finditer(text)):
        if idx >= _MAX_MATCHES:
            break
        line_start = text.rfind("\n", 0, match.start()) + 1
        line_end = text.find("\n", match.start())
        if line_end == -1:
            line_end = len(text)
        title = re.sub(r"\s+", " ", text[line_start:line_end]).strip()[:80]
        hits.append((line_start, line_end, title))

    count = len(hits)
    if count < 2:
        return None

    titles = [item[2] for item in hits]
    short_ratio = sum(1 for t in titles if len(t) <= _SHORT_LIMIT) / count
    period_hits = sum(1 for t in titles if t.endswith("。") or t.count("。") >= 2)
    period_ratio = period_hits / count
    empty_count = 0
    volume_count = 0
    for i, (_ls, le, title) in enumerate(hits):
        nxt_start = hits[i + 1][0] if i + 1 < count else len(text)
        body_blank = not text[le:nxt_start].strip()
        if body_blank:
            empty_count += 1
            if _VOL_TITLE_RE.match(title) and "章" not in title and "节" not in title:
                volume_count += 1
    non_volume_empty = max(0, empty_count - volume_count)
    empty_ratio = non_volume_empty / count
    mono = _monotonic_ratio(titles)

    if short_ratio < 0.5 or empty_ratio > 0.7 or period_ratio > 0.35:
        return None

    # Composite quality score: prefer short, non-empty, monotonic headings.
    score = (
        short_ratio * 0.35
        + (1.0 - empty_ratio) * 0.25
        + (1.0 - period_ratio) * 0.15
        + mono * 0.25
    )
    return {
        "id": rule_id,
        "name": rule_name,
        "source": pattern,
        "count": count,
        "empty_count": empty_count,
        "volume_count": volume_count,
        "short_ratio": round(short_ratio, 4),
        "empty_ratio": round(empty_ratio, 4),
        "period_ratio": round(period_ratio, 4),
        "monotonic_score": round(mono, 4),
        "score": round(score, 4),
    }


def detect_best_txt_rule(
    text: str,
    rules: Sequence[TxtTocRule] | None = None,
) -> dict[str, Any] | None:
    """Pick the highest-scoring enabled TXT TOC rule for *text*, or ``None``."""
    pool = list(rules) if rules is not None else [r for r in load_builtin_txt_toc_rules() if r.enabled]
    best: dict[str, Any] | None = None
    best_key = (-1.0, -1)
    for rule in pool:
        if not rule.enabled:
            continue
        scored = score_txt_rule(text, rule)
        if scored is None:
            continue
        rank = (scored["score"], min(scored["count"], 10000))
        if rank > best_key:
            best_key = rank
            best = scored
    return best


def preview_txt_rule(
    text: str,
    pattern: str,
    *,
    limit: int = 20,
) -> dict[str, Any]:
    """Return a UI-friendly preview summary for one regex over *text*."""
    from .chapters import split_chapters_auto

    cleaned = str(pattern or "").strip()
    if cleaned:
        try:
            re.compile(cleaned, re.MULTILINE)
        except re.error as exc:
            return {
                "ok": False,
                "error": f"正则表达式无效：{exc}",
                "count": 0,
                "empty_count": 0,
                "volume_count": 0,
                "sample_titles": [],
                "score": 0.0,
            }
    chapters = split_chapters_auto(text, cleaned or None).chapters
    empty_count = 0
    volume_count = 0
    for ch in chapters:
        if ch.is_volume:
            volume_count += 1
        raw = text[ch.start : ch.end]
        lines = raw.split("\n")
        rest = "\n".join(lines[1:]) if lines and lines[0].strip() == ch.title else raw
        if not rest.strip():
            empty_count += 1
    scored = score_txt_rule(text, cleaned) if cleaned else None
    sample = [
        {"title": ch.title, "is_volume": bool(ch.is_volume), "length": ch.length}
        for ch in chapters[: max(1, int(limit))]
    ]
    return {
        "ok": True,
        "error": "",
        "count": len(chapters),
        "empty_count": empty_count,
        "volume_count": volume_count,
        "sample_titles": sample,
        "score": scored["score"] if scored else 0.0,
    }
