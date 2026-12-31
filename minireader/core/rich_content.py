"""Pure-stdlib block parsing and fallback formatting for mixed text/image chapters.

This module lives in ``minireader.core`` (not inside a plugin) so that every
build profile—including ``lite``—can parse ``<img ...>`` lines and fall back
gracefully without importing Qt or ``online_books``.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Sequence, Union

__all__ = [
    "TextBlock",
    "ImageBlock",
    "ContentBlock",
    "parse_content_blocks",
    "is_comic_chapter",
    "render_blocks_fallback",
]

_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(
    r"""([a-zA-Z_:][a-zA-Z0-9_.:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
)


@dataclass(frozen=True)
class TextBlock:
    """Plain text segment (one or more consecutive non-image lines)."""

    text: str
    kind: str = "text"


@dataclass(frozen=True)
class ImageBlock:
    """Image segment parsed from an ``<img>`` element.

    ``url`` preserves the source attribute string verbatim (entities unescaped,
    no URL rewriting or normalization).
    """

    url: str
    alt: str = ""
    local_path: str | None = None
    error: str = ""
    kind: str = "image"


ContentBlock = Union[TextBlock, ImageBlock]


def _extract_img_attrs(tag: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _ATTR_RE.finditer(tag):
        name = match.group(1).lower()
        raw = match.group(2)
        if raw is None:
            raw = match.group(3)
        if raw is None:
            raw = match.group(4) or ""
        if name not in attrs:
            attrs[name] = html.unescape(raw).strip()
    return attrs


def _pick_image_url(attrs: dict[str, str]) -> str:
    """Select URL from ``src`` / ``data-src`` / ``data-original`` without rewriting it."""
    src = attrs.get("src", "")
    data_src = attrs.get("data-src", "")
    data_original = attrs.get("data-original", "")
    # Lazy-loaded chapters often put an inline blank data URI in ``src`` while
    # keeping the real image URL in ``data-src`` or ``data-original``.
    if src and not src.lower().startswith("data:"):
        return src
    if data_src:
        return data_src
    if data_original:
        return data_original
    return src


def parse_content_blocks(body: str) -> list[ContentBlock]:
    """Split chapter text into ordered ``TextBlock`` and ``ImageBlock`` items.

    * Only splits blocks; never normalizes or resolves URLs.
    * Supports standalone ``<img ...>`` lines and inline images mixed with text.
    * Consecutive text lines without images stay merged in a single ``TextBlock``.
    """
    text = str(body or "")
    if not text:
        return []
    if "<img" not in text.lower():
        return [TextBlock(text=text)]

    blocks: list[ContentBlock] = []
    text_lines: list[str] = []

    def flush_text() -> None:
        if text_lines:
            if any(item.strip() for item in text_lines):
                blocks.append(TextBlock(text="\n".join(text_lines)))
            text_lines.clear()

    for line in text.splitlines():
        if "<img" not in line.lower():
            text_lines.append(line)
            continue
        cursor = 0
        line_emitted_image = False
        line_text_parts: list[str] = []
        for match in _IMG_TAG_RE.finditer(line):
            before = line[cursor : match.start()]
            if before:
                line_text_parts.append(before)
            attrs = _extract_img_attrs(match.group(0))
            url = _pick_image_url(attrs)
            if url:
                if line_text_parts:
                    joined = "".join(line_text_parts)
                    line_text_parts.clear()
                    if joined.strip():
                        text_lines.append(joined)
                flush_text()
                blocks.append(ImageBlock(url=url, alt=attrs.get("alt", "")))
                line_emitted_image = True
            cursor = match.end()
        after = line[cursor:]
        if after:
            line_text_parts.append(after)
        if line_text_parts:
            joined = "".join(line_text_parts)
            if not line_emitted_image or joined.strip():
                text_lines.append(joined)

    flush_text()
    return blocks


def is_comic_chapter(blocks: Sequence[ContentBlock]) -> bool:
    """True when the chapter contains at least one image and no non-blank text."""
    has_image = False
    for block in blocks:
        if isinstance(block, ImageBlock):
            has_image = True
        elif isinstance(block, TextBlock) and block.text.strip():
            return False
    return has_image


def render_blocks_fallback(blocks: Sequence[ContentBlock]) -> str:
    """Plain-text degradation keeping prose intact and marking every image block."""
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, TextBlock):
            parts.append(block.text)
        elif isinstance(block, ImageBlock):
            parts.append(f"[图片加载失败: {block.url}]")
    return "\n".join(parts)
