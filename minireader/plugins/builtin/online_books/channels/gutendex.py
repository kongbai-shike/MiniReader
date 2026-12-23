"""Project Gutenberg（Gutendex）公开书源适配器。

只访问公开的 Gutendex JSON 接口与 Gutenberg 的纯文本格式；不涉及登录、
付费墙或访问控制绕过。
"""

from __future__ import annotations

import re
import time
import urllib.parse
from typing import Any, Mapping

from ..models import OnlineBookMeta, OnlineChapter
from .base import ChannelAdapter, ChannelCapabilities, ChannelError, ChannelHealth, ChannelManifest

DEFAULT_BASE_URL = "https://gutendex.com"

CONFIG_SCHEMA = {
    "base_url": {
        "label": "Gutendex API 地址",
        "default": DEFAULT_BASE_URL,
        "required": True,
        "secret": False,
        "help": "默认使用公开的 https://gutendex.com，可改为自建或镜像地址。",
    }
}

COMPLIANCE_NOTE = "仅使用 Project Gutenberg 公开目录与纯文本，不登录、不绕过任何访问限制。"

_CAPABILITIES = ChannelCapabilities(
    search=True,
    search_by_author=True,
    book_detail=True,
    toc=True,
    chapter_content=True,
    latest_chapter=False,
    cover=True,
    requires_auth=False,
)


def build_manifest() -> ChannelManifest:
    return ChannelManifest(
        id="gutendex",
        name="Project Gutenberg（Gutendex）",
        version="1.0.0",
        provider="Project Gutenberg / Gutendex",
        description="检索并阅读 Project Gutenberg 公共领域公版书的纯文本。",
        capabilities=_CAPABILITIES,
        config_schema=CONFIG_SCHEMA,
        compliance_note=COMPLIANCE_NOTE,
        available=True,
    )


def _invalid(message: str, channel_id: str = "gutendex") -> ChannelError:
    return ChannelError(message, "invalid_response", channel_id)


def _author_names(authors: Any) -> list[str]:
    names: list[str] = []
    if isinstance(authors, str):
        names.append(authors.strip())
    elif isinstance(authors, (list, tuple)):
        for author in authors:
            if isinstance(author, Mapping):
                name = author.get("name")
                if name:
                    names.append(str(name).strip())
            elif author:
                names.append(str(author).strip())
    return [name for name in names if name]


def _formats(item: Mapping[str, Any]) -> dict[str, str]:
    raw = item.get("formats")
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): str(v) for k, v in raw.items() if v not in (None, "")}


def _cover_url(formats: Mapping[str, str]) -> str:
    image_keys = [k for k in formats if k.lower().strip().startswith("image/")]
    if not image_keys:
        return ""

    def rank(key: str) -> tuple[int, str]:
        lower = key.lower()
        if "jpeg" in lower or "jpg" in lower:
            return (0, lower)
        if "png" in lower:
            return (1, lower)
        return (2, lower)

    return formats[sorted(image_keys, key=rank)[0]]


def _meta_from_item(item: Any, channel_id: str = "gutendex") -> OnlineBookMeta:
    if not isinstance(item, Mapping):
        raise _invalid("Gutendex 返回的书籍数据格式不正确", channel_id)
    if item.get("id") in (None, ""):
        raise _invalid("Gutendex 返回的书籍数据缺少 id", channel_id)
    title = str(item.get("title") or "").strip() or "未命名"
    authors = item.get("authors")
    author_text = ", ".join(_author_names(authors))
    if not author_text and item.get("author"):
        author_text = str(item.get("author")).strip()
    subjects = item.get("bookshelves") or item.get("subjects") or []
    category = ""
    if isinstance(subjects, (list, tuple)):
        category = ", ".join(str(s) for s in subjects[:2] if s)
    summaries = item.get("summaries")
    intro = ""
    if isinstance(summaries, (list, tuple)) and summaries:
        intro = str(summaries[0] or "").strip()
    elif isinstance(item.get("intro"), str):
        intro = item["intro"].strip()
    formats = _formats(item)
    status = "公有领域" if item.get("copyright") is False else ""
    return OnlineBookMeta(
        channel_id=channel_id,
        remote_id=str(item["id"]),
        title=title,
        author=author_text,
        cover_url=_cover_url(formats),
        category=category,
        status=status,
        intro=intro,
        latest_chapter="",
        total_chapters=0,
    )


def _split_gutenberg_lines(text: str) -> list[str]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start = 0
    end = len(lines)
    for index, line in enumerate(lines):
        upper = line.upper()
        if "START OF THE PROJECT GUTENBERG EBOOK" in upper or "START OF THIS PROJECT GUTENBERG EBOOK" in upper:
            start = index + 1
            break
    for index in range(len(lines) - 1, start - 1, -1):
        upper = lines[index].upper()
        if "END OF THE PROJECT GUTENBERG EBOOK" in upper or "END OF THIS PROJECT GUTENBERG EBOOK" in upper:
            end = index
            break
    return lines[start:end]


_HEADING_RE = re.compile(
    r"^\s*(?:"
    r"(?:chapter|chap\.)\s+(?:[IVXLCDM]+|\d+|[A-Za-z]+(?:-[A-Za-z]+)?)(?:\s*[.:\-\u2013\u2014]\s*[^.]{0,100})?"
    r"|第\s*[一二三四五六七八九十百千零〇两\d]+\s*[章回节](?:\s+[^.]{0,60})?"
    r")\s*$",
    re.I,
)
_TOC_DOT_LINE_RE = re.compile(r"(?:\.{4,}|…{2,}|\s{3,})\s*\d+\s*$")
PLAIN_CHAPTER_CHARS = 4000


def _is_heading(line: str, next_lines: list[str] | None = None) -> bool:
    stripped = line.strip()
    if not stripped or len(stripped) > 120:
        return False
    if not _HEADING_RE.match(stripped):
        return False
    # 目录项「Chapter 1 ........ 12」不是正文标题。
    if _TOC_DOT_LINE_RE.search(stripped):
        return False
    if next_lines is not None:
        for follower in next_lines[:2]:
            follower = follower.strip()
            if follower and _TOC_DOT_LINE_RE.search(follower):
                # 只有当下方紧跟的是普通目录行（含章节名和页码）时才忽略；
                # 单独的页码行在旧式目录里也常见。
                if not _HEADING_RE.match(follower):
                    return False
    return True


def _split_fixed_chunks(text: str, limit: int = PLAIN_CHAPTER_CHARS) -> list[str]:
    """无章节标题时按自然段/固定上限分段，保证任何长纯文本都能分章阅读。"""
    limit = max(500, int(limit))
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", text) if p.strip()]
    pieces: list[str] = []
    for paragraph in paragraphs:
        if len(paragraph) <= limit:
            pieces.append(paragraph)
            continue
        remaining = paragraph
        while len(remaining) > limit:
            window = remaining[:limit]
            cut = limit
            for sep in ("\n", "。", "！", "？", ". ", "! ", "? ", "；", "; ", "，", ", ", " "):
                pos = window.rfind(sep)
                if pos >= limit // 2:
                    cut = pos + len(sep)
                    break
            head = remaining[:cut].strip()
            if head:
                pieces.append(head)
            remaining = remaining[cut:].strip()
        if remaining:
            pieces.append(remaining)
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if not current:
            current = piece
        elif len(current) + 2 + len(piece) <= limit:
            current = current + "\n\n" + piece
        else:
            chunks.append(current)
            current = piece
    if current:
        chunks.append(current)
    return chunks


def split_plain_text(
    text: str,
    *,
    channel_id: str = "gutendex",
) -> tuple[list[OnlineChapter], dict[str, str]]:
    """把 Gutenberg 纯文本按章节标题切分为统一的 OnlineChapter 列表与正文。"""
    lines = _split_gutenberg_lines(text or "")
    body_lines = [line.rstrip() for line in lines]
    headings: list[tuple[int, str]] = []
    for index, line in enumerate(body_lines):
        follower = body_lines[index + 1 : index + 3]
        if _is_heading(line, follower) and not _TOC_DOT_LINE_RE.search(line):
            headings.append((index, " ".join(line.strip().split())))

    chapters: list[OnlineChapter] = []
    bodies: dict[str, str] = {}
    # 防止极端文本被「每一行都是标题」的目录骗成很多空章。
    if len(headings) > 500:
        headings = headings[:500]

    def add_chapter(title: str, start: int, stop: int) -> None:
        chunk = "\n".join(body_lines[start:stop]).strip()
        if not chunk:
            return
        cid = str(len(chapters))
        chapter = OnlineChapter(chapter_id=cid, title=title, index=len(chapters), is_vip=False)
        chapters.append(chapter)
        bodies[cid] = chunk

    if not headings:
        plain = "\n".join(body_lines).strip()
        if not plain:
            raise ChannelError("该书籍的纯文本内容为空", "empty_content", channel_id)
        pieces = _split_fixed_chunks(plain, PLAIN_CHAPTER_CHARS)
        for pos, chunk in enumerate(pieces):
            cid = str(len(chapters))
            title = "全文" if len(pieces) == 1 else f"第 {pos + 1} 节"
            chapters.append(OnlineChapter(chapter_id=cid, title=title, index=len(chapters), is_vip=False))
            bodies[cid] = chunk
        return chapters, bodies

    first_index, first_title = headings[0]
    preface = "\n".join(body_lines[:first_index]).strip()
    if preface:
        add_chapter("前言", 0, first_index)
    for pos, (line_index, title) in enumerate(headings):
        stop = headings[pos + 1][0] if pos + 1 < len(headings) else len(body_lines)
        add_chapter(title, line_index + 1, stop)
    if not chapters:
        raise ChannelError("该书籍的纯文本内容为空", "empty_content", channel_id)
    return chapters, bodies


class GutendexAdapter(ChannelAdapter):
    """Gutendex 公开接口适配器。"""

    def __init__(self, manifest: ChannelManifest | None = None, http_client: Any = None) -> None:
        super().__init__(manifest or build_manifest(), http_client)
        self._chapter_cache: dict[str, tuple[list[OnlineChapter], dict[str, str]]] = {}

    # ---- 配置 ---------------------------------------------------------
    def initialise(self, config: Mapping[str, Any] | None = None) -> None:
        super().initialise(config)
        base = str(self._config.get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
        parts = urllib.parse.urlsplit(base)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            raise ChannelError("Gutendex API 地址必须是合法的 http/https URL", "invalid_config", self.id)
        self._config["base_url"] = base

    # ---- 内部辅助 -----------------------------------------------------
    def _base(self) -> str:
        return str(self._config.get("base_url") or DEFAULT_BASE_URL).rstrip("/")

    def _require_config(self) -> None:
        if not self._config:
            raise ChannelError("Gutendex 尚未配置，请先启用或保存渠道配置", "channel_unconfigured", self.id)

    def _fetch_book(self, remote_id: str) -> Mapping[str, Any]:
        rid = self._check_remote_id(remote_id)
        url = f"{self._base()}/books/{urllib.parse.quote(rid, safe='')}"
        data = self._http_json(url)
        if isinstance(data, Mapping) and isinstance(data.get("book"), Mapping):
            data = data["book"]
        if not isinstance(data, Mapping):
            raise _invalid("Gutendex 书籍详情响应格式不正确", self.id)
        return data

    def _text_url(self, item: Mapping[str, Any]) -> str:
        formats = _formats(item)
        plain = [(k, v) for k, v in formats.items() if k.lower().split(";")[0].strip() == "text/plain"]
        if not plain:
            raise ChannelError("该书籍没有可用的纯文本格式", "unsupported_format", self.id)

        def rank(pair: tuple[str, str]) -> tuple[int, str]:
            key = pair[0].lower()
            if "utf-8" in key or "utf8" in key:
                return (0, key)
            if "charset=" not in key:
                return (1, key)
            return (2, key)

        return sorted(plain, key=rank)[0][1]

    # ---- 能力实现 -----------------------------------------------------
    def _do_search(self, query: str, *, by: str = "title", page: int = 1) -> list[OnlineBookMeta]:
        self._require_config()
        search = f"author:{query}" if by == "author" else query
        data = self._http_json(f"{self._base()}/books", params={"page": page, "search": search})
        if not isinstance(data, Mapping):
            raise _invalid("Gutendex 搜索结果格式不正确", self.id)
        results = data.get("results")
        if not isinstance(results, list):
            raise _invalid("Gutendex 搜索结果缺少 results 列表", self.id)
        return [_meta_from_item(item, self.id) for item in results]

    def _do_get_book_detail(self, remote_id: str) -> OnlineBookMeta:
        self._require_config()
        return _meta_from_item(self._fetch_book(remote_id), self.id)

    def _do_get_chapters(self, remote_id: str) -> list[OnlineChapter]:
        self._require_config()
        item = self._fetch_book(remote_id)
        text_url = self._text_url(item)
        text = self._http_text(text_url)
        chapters, bodies = split_plain_text(text, channel_id=self.id)
        if isinstance(item.get("title"), str) and len(chapters) == 1 and chapters[0].title == "全文":
            # 没有章节标题时保留统一标题「全文」，不依赖额外请求。
            pass
        self._chapter_cache[str(remote_id)] = (list(chapters), dict(bodies))
        return chapters

    def _do_get_chapter_content(self, remote_id: str, chapter_id: str) -> str:
        self._require_config()
        chapters = self._do_get_chapters(remote_id)
        _cached_chapters, bodies = self._chapter_cache[str(remote_id)]
        cid = str(chapter_id)
        if cid in bodies:
            return bodies[cid]
        # 允许按 0 起始或 1 起始的序号访问，尽量兼容调用方。
        try:
            numeric = int(cid)
        except (TypeError, ValueError):
            numeric = None
        if numeric is not None:
            candidates = []
            if 0 <= numeric < len(chapters):
                candidates.append(chapters[numeric].chapter_id)
            if 1 <= numeric <= len(chapters):
                candidates.append(chapters[numeric - 1].chapter_id)
            for candidate in candidates:
                if candidate in bodies:
                    return bodies[candidate]
        raise ChannelError(f"未找到章节：{chapter_id}", "chapter_not_found", self.id)

    def _do_get_latest_chapter(self, remote_id: str) -> Any:
        raise ChannelError("Gutendex 不提供最新章节接口", "not_supported", self.id)

    def health_check(self) -> ChannelHealth:
        self._check_available()
        if not self._config:
            return ChannelHealth(False, "unconfigured", "Gutendex 尚未配置", 0)
        return ChannelHealth(True, "ok", "", 0)


__all__ = ["GutendexAdapter", "build_manifest", "split_plain_text", "CONFIG_SCHEMA"]
