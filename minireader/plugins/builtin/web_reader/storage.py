"""Pure-Python configuration helpers for 摸鱼网页小窗.

No Qt, no network and no filesystem work here: the plugin stores its config
through ``PluginContext.load_config/save_config`` under its own plugin data
directory, completely separate from MiniReader's own settings.
"""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import urlsplit, urlunparse

PLUGIN_ID = "web_reader"

OPACITY_MIN = 0.20
OPACITY_MAX = 1.0
DEFAULT_OPACITY = 0.95
DEFAULT_ALWAYS_ON_TOP = True
DEFAULT_COMPACT_MODE = False
MAX_BOOKMARKS = 60
MAX_TITLE_LENGTH = 80
MAX_URL_LENGTH = 4096
HOME_URL = "https://www.qidian.com"
DEFAULT_WINDOW_SIZE = (860, 640)
MIN_WINDOW_SIZE = (560, 360)
MAX_WINDOW_SIZE = (4096, 4096)

DEFAULT_BOOKMARKS: tuple[dict[str, str], ...] = (
    {"title": "起点中文网", "url": "https://www.qidian.com"},
    {"title": "微信读书", "url": "https://weread.qq.com"},
    {"title": "晋江文学城", "url": "https://www.jjwxc.net"},
    {"title": "番茄小说", "url": "https://fanqienovel.com"},
)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SCHEME_PREFIX_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):(.*)$", re.S)
_PORT_TAIL_RE = re.compile(r"^\d{1,5}(?:[/?#].*)?$", re.S)


def default_bookmarks() -> list[dict[str, str]]:
    """Fresh copies of the official-site presets (never shared references)."""
    return [dict(item) for item in DEFAULT_BOOKMARKS]


def default_config() -> dict[str, Any]:
    return {
        "last_url": "",
        "bookmarks": default_bookmarks(),
        "opacity": DEFAULT_OPACITY,
        "always_on_top": DEFAULT_ALWAYS_ON_TOP,
        "compact_mode": DEFAULT_COMPACT_MODE,
        "window_size": list(DEFAULT_WINDOW_SIZE),
    }


def _looks_like_host(text: str) -> bool:
    candidate = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    host = candidate.rsplit("@", 1)[-1].split(":", 1)[0].strip("[]").lower()
    return host == "localhost" or "." in host


def normalize_web_url(raw: Any) -> str:
    """Validate and normalize an http(s) URL; raise ``ValueError`` otherwise.

    Only ordinary public web pages are accepted.  ``javascript:``, ``data:``,
    ``file:``, ``about:``, custom app schemes and malformed hosts are rejected.
    A bare host such as ``www.qidian.com`` gets ``https://`` prepended.
    """
    if not isinstance(raw, str):
        raise ValueError("网页地址必须是字符串")
    text = raw.strip()
    if not text:
        raise ValueError("网页地址不能为空")
    if len(text) > MAX_URL_LENGTH:
        raise ValueError("网页地址过长")
    if _CONTROL_RE.search(text) or any(ch.isspace() for ch in text) or "\\" in text:
        raise ValueError("网页地址包含不允许的空白或控制字符")

    match = _SCHEME_PREFIX_RE.match(text)
    if match:
        scheme = match.group(1).lower()
        rest = match.group(2)
        if scheme in ("http", "https"):
            if rest.startswith("//"):
                pass
            elif _looks_like_host(rest):
                text = f"{scheme}://{rest}"
            else:
                raise ValueError("仅支持有效的 http/https 网页地址")
        elif _looks_like_host(rest):
            # Bare ``host:port`` — the matched "scheme" is really a host name.
            text = f"https://{text}"
        elif _PORT_TAIL_RE.match(rest):
            # ``localhost:8000/path`` etc.
            text = f"https://{text}"
        else:
            raise ValueError("仅支持 http/https 官方网页地址，不接受该协议")
    else:
        text = f"https://{text}"

    try:
        parts = urlsplit(text)
        hostname = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"网页地址格式非法：{exc}") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("仅支持 http/https 网页地址")
    if not hostname:
        raise ValueError("网页地址缺少主机名")
    if "@" in parts.netloc:
        raise ValueError("网页地址不接受内嵌用户名或密码")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("网页地址端口超出范围")
    if not (hostname == "localhost" or "." in hostname or ":" in hostname):
        raise ValueError("网页地址主机名无效")
    if any(ch in parts.netloc for ch in "\r\n\t \\"):
        raise ValueError("网页地址主机名非法")

    return urlunparse(
        (
            scheme,
            parts.netloc,
            parts.path or "",
            "",
            parts.query,
            parts.fragment,
        )
    )


def is_web_url(raw: Any) -> bool:
    try:
        normalize_web_url(raw)
    except (ValueError, TypeError):
        return False
    return True


def _clean_text(value: Any, max_length: int) -> str:
    if not isinstance(value, str):
        return ""
    clean = _CONTROL_RE.sub("", value).strip()
    return clean[:max_length]


def default_bookmark_title(url: str) -> str:
    try:
        host = (urlsplit(normalize_web_url(url)).hostname or "").lower()
    except (ValueError, TypeError):
        host = ""
    if host.startswith("www."):
        host = host[4:]
    if not host or len(host) > MAX_TITLE_LENGTH:
        return "网页书签"
    return host


def normalize_bookmark_title(title: Any, url: str) -> str:
    clean = _clean_text(title, MAX_TITLE_LENGTH)
    return clean or default_bookmark_title(url)


def normalize_opacity(value: Any) -> float:
    """Round to 2 decimals and clamp to the safe visible range 0.20–1.00."""
    if isinstance(value, bool):
        raise ValueError("透明度必须是数字")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("透明度必须是数字") from exc
    if not math.isfinite(number):
        raise ValueError("透明度必须是有限数字")
    clamped = max(OPACITY_MIN, min(OPACITY_MAX, number))
    return round(clamped, 2)


def sanitize_config(raw: Any) -> dict[str, Any]:
    """Turn arbitrary stored JSON into a valid, defensive configuration copy."""
    config = default_config()
    if not isinstance(raw, dict):
        return config

    try:
        config["opacity"] = normalize_opacity(raw.get("opacity", DEFAULT_OPACITY))
    except (ValueError, TypeError):
        config["opacity"] = DEFAULT_OPACITY

    always_on_top = raw.get("always_on_top", DEFAULT_ALWAYS_ON_TOP)
    if isinstance(always_on_top, bool):
        config["always_on_top"] = always_on_top
    compact_mode = raw.get("compact_mode", DEFAULT_COMPACT_MODE)
    if isinstance(compact_mode, bool):
        config["compact_mode"] = compact_mode
    raw_size = raw.get("window_size", None)
    if (
        isinstance(raw_size, (list, tuple))
        and len(raw_size) == 2
        and not isinstance(raw_size[0], bool)
        and not isinstance(raw_size[1], bool)
    ):
        try:
            width = int(raw_size[0])
            height = int(raw_size[1])
        except (TypeError, ValueError):
            width = height = 0
        if width > 0 and height > 0:
            width = max(MIN_WINDOW_SIZE[0], min(MAX_WINDOW_SIZE[0], width))
            height = max(MIN_WINDOW_SIZE[1], min(MAX_WINDOW_SIZE[1], height))
            config["window_size"] = [width, height]

    raw_bookmarks = raw.get("bookmarks", None)
    if isinstance(raw_bookmarks, list):
        bookmarks: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw_bookmarks:
            if len(bookmarks) >= MAX_BOOKMARKS:
                break
            if not isinstance(item, dict):
                continue
            try:
                url = normalize_web_url(item.get("url"))
            except (ValueError, TypeError):
                continue
            if url in seen:
                continue
            seen.add(url)
            title = normalize_bookmark_title(item.get("title"), url)
            bookmarks.append({"title": title, "url": url})
        config["bookmarks"] = bookmarks

    raw_last_url = raw.get("last_url", "")
    if isinstance(raw_last_url, str):
        try:
            config["last_url"] = normalize_web_url(raw_last_url)
        except (ValueError, TypeError):
            config["last_url"] = ""
    return config


__all__ = [
    "PLUGIN_ID",
    "OPACITY_MIN",
    "OPACITY_MAX",
    "DEFAULT_OPACITY",
    "DEFAULT_ALWAYS_ON_TOP",
    "DEFAULT_COMPACT_MODE",
    "MAX_BOOKMARKS",
    "MAX_TITLE_LENGTH",
    "MAX_URL_LENGTH",
    "HOME_URL",
    "DEFAULT_WINDOW_SIZE",
    "MIN_WINDOW_SIZE",
    "MAX_WINDOW_SIZE",
    "DEFAULT_BOOKMARKS",
    "default_bookmarks",
    "default_config",
    "normalize_web_url",
    "is_web_url",
    "default_bookmark_title",
    "normalize_bookmark_title",
    "normalize_opacity",
    "sanitize_config",
]
