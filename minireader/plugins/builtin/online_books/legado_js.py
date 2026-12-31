"""Sandboxed JavaScript bridge for Legado-compatible book source rules.

The module is deliberately pure Python (no Qt imports).  A bare V8 isolate is
created through the optional :mod:`py_mini_racer` package for every evaluation
round.  Legado's ``java.*``/``source.*``/``cookie.*``/``cache.*`` APIs are
implemented in Python and exposed to JavaScript through a deterministic replay
log; the isolate itself never receives filesystem or process objects.

The engine is optional.  When it is absent ``js_engine_available()`` returns
``False`` and callers turn that into a clear ``unsupported_js`` ChannelError.
Every created MiniRacer instance is closed in a ``finally`` block so V8's
background event-loop thread cannot keep the host process alive.
"""

from __future__ import annotations

import base64
import copy
import datetime
import gzip
import hashlib
import html as html_lib
import io
import json
import logging
import math
import os
import re
import threading
import time
import uuid
import urllib.parse
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .channels.base import ChannelError

logger = logging.getLogger(__name__)

JS_RUNTIME_UNAVAILABLE_MESSAGE = "含 JS 脚本（当前环境缺少 JS 运行时）"
JS_TIMEOUT_SECONDS = 5.0
_MAX_ROUNDS = 4096
_AUTO_FACTORY = object()
_factory_override: Any = _AUTO_FACTORY
_factory_lock = threading.RLock()
# py_mini_racer's V8 isolate cannot be constructed concurrently in one
# process (it aborts in partition_address_space.cc).  Serialize the complete
# isolate lifecycle; host RPC calls still happen outside this lock.
_ENGINE_LOCK = threading.RLock()


def _default_engine_factory() -> Any:
    """Return MiniRacer class when the optional dependency is importable."""
    try:
        from py_mini_racer import MiniRacer  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - depends on optional native package
        return None
    return MiniRacer


def _resolve_engine_factory(engine_factory: Any = _AUTO_FACTORY) -> Any:
    if engine_factory is not _AUTO_FACTORY:
        return engine_factory
    with _factory_lock:
        if _factory_override is not _AUTO_FACTORY:
            return _factory_override
    return _default_engine_factory()


def js_engine_available(engine_factory: Any = _AUTO_FACTORY) -> bool:
    """Return True when a JavaScript isolate can be supplied by the runtime."""
    factory = _resolve_engine_factory(engine_factory)
    if factory is None:
        return False
    if hasattr(factory, "MiniRacer"):
        factory = getattr(factory, "MiniRacer")
    return callable(factory)


@contextmanager
def js_engine_override(factory: Any):
    """Temporarily override the engine factory (tests / controlled embedding).

    Pass ``None`` to simulate a machine without a JS runtime.  The fake factory
    must return an object with ``eval(code, timeout_sec=...)`` and ``close()``.
    """
    global _factory_override
    with _factory_lock:
        previous = _factory_override
        _factory_override = factory
    try:
        yield
    finally:
        with _factory_lock:
            _factory_override = previous


def _new_engine(factory: Any) -> Any:
    actual = factory
    if not callable(actual) and hasattr(actual, "MiniRacer"):
        actual = getattr(actual, "MiniRacer")
    if not callable(actual):
        raise ChannelError(JS_RUNTIME_UNAVAILABLE_MESSAGE, "unsupported_js", "legado")
    return actual()


def _close_engine(engine: Any) -> None:
    close = getattr(engine, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the real result
        logger.debug("关闭 MiniRacer 失败：%s", exc)


@dataclass
class JSState:
    """In-memory state shared by JS evaluations for one Legado source."""

    source_variables: dict[str, Any] = field(default_factory=dict)
    source_info: dict[str, Any] = field(default_factory=dict)
    book_variables: dict[str, Any] = field(default_factory=dict)
    java_values: dict[str, Any] = field(default_factory=dict)
    elements: dict[str, Any] = field(default_factory=dict)
    next_element_id: int = 0
    element_index: dict[int, str] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)
    cache: dict[str, Any] = field(default_factory=dict)
    cache_expiry: dict[str, float] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)
    cache_dir: str | Path | None = None
    cookie_get: Any = field(default=None, repr=False, compare=False)
    cookie_sink: Any = field(default=None, repr=False, compare=False)
    cookie_remove: Any = field(default=None, repr=False, compare=False)
    cookie_replace: Any = field(default=None, repr=False, compare=False)
    logs: list[str] = field(default_factory=list)
    source_key: str = ""
    # Read-only context objects exposed as the Legado ``book`` / ``chapter``
    # globals during rule scripts.  They are refreshed by the adapter flow and
    # deliberately excluded from replay snapshots (scripts may assign extra
    # properties such as ``book.type`` while evaluating a rule).
    book: dict[str, Any] = field(default_factory=dict)
    chapter: dict[str, Any] = field(default_factory=dict)
    chapter_map: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Some Legado sources publish shared helper objects from ``loginCheckJs``
    # (for example ``java.put("util", ...)``) and use them from ordinary
    # search/detail scripts.  Bootstrap that initializer lazily once per state.
    login_bootstrapped: bool = False
    lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False
    )


def _zh_convert(text: Any, target: str) -> str:
    """Convert Chinese text with optional ``zhconv`` installed."""
    value = "" if text is None else str(text)
    if not value:
        return value
    try:
        from zhconv import convert  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - optional dependency
        return value
    try:
        return str(convert(value, target))
    except Exception:  # pragma: no cover - malformed optional package data
        return value


def _jsonable(value: Any) -> Any:
    """Convert a Python value to something V8's JSON.parse always accepts."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, Mapping):
        try:
            return {str(key): _jsonable(item) for key, item in value.items()}
        except Exception:
            return str(value)
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return str(value)


def _read_source_variables(source: Mapping[str, Any]) -> dict[str, Any]:
    raw = source.get("variable")
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw.lstrip("\ufeff"))
        except (ValueError, TypeError):
            return {}
    if isinstance(raw, Mapping):
        return {str(key): _jsonable(value) for key, value in raw.items()}
    return {}


def build_js_state(
    source: Mapping[str, Any] | None = None, state: JSState | None = None
) -> JSState:
    """Create or enrich a :class:`JSState` from a Legado source mapping."""
    result = state if state is not None else JSState()
    if isinstance(source, Mapping):
        # Keep the scalar fields of the BookSource bean available to scripts
        # (source.bookSourceUrl, source.header, source.getLoginHeader(), ...).
        info_fields = (
            "bookSourceUrl",
            "bookSourceName",
            "bookSourceGroup",
            "bookSourceComment",
            "bookSourceType",
            "header",
            "loginUrl",
            "loginUi",
            "loginHeader",
            "loginInfo",
            "variable",
            "enabledCookieJar",
            "concurrentRate",
            "customOrder",
        )
        for field_name in info_fields:
            if field_name in source:
                result.source_info[field_name] = _jsonable(source.get(field_name))
        if not result.source_key:
            result.source_key = str(
                source.get("bookSourceUrl")
                or source.get("sourceKey")
                or source.get("bookSourceName")
                or ""
            )
        if not result.source_variables:
            result.source_variables.update(_read_source_variables(source))
    return result


# ---------------------------------------------------------------------------
# HTTP and rule helpers called by RPC handlers
# ---------------------------------------------------------------------------


def _validate_http_url(value: Any, base_url: str = "") -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ChannelError("请求地址为空", "invalid_url", "legado")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme:
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise ChannelError(f"仅允许 http/https 地址：{raw[:160]}", "invalid_url", "legado")
        candidate = raw
    elif raw.startswith("//"):
        base_scheme = urllib.parse.urlsplit(str(base_url or "")).scheme.lower()
        scheme = base_scheme if base_scheme in ("http", "https") else "https"
        candidate = f"{scheme}:{raw}"
    elif base_url:
        candidate = urllib.parse.urljoin(str(base_url), raw)
    else:
        raise ChannelError(f"请求地址缺少 http/https 协议：{raw[:160]}", "invalid_url", "legado")
    final = urllib.parse.urlsplit(candidate)
    if final.scheme.lower() not in ("http", "https") or not final.netloc:
        raise ChannelError(f"仅允许 http/https 地址：{raw[:160]}", "invalid_url", "legado")
    return urllib.parse.urlunsplit(
        (final.scheme.lower(), final.netloc, final.path or "/", final.query, "")
    )


def _headers(value: Any) -> dict[str, str]:
    if isinstance(value, Mapping):
        return {str(key): str(item) for key, item in value.items() if item is not None}
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {}
        if isinstance(parsed, Mapping):
            return {str(key): str(item) for key, item in parsed.items() if item is not None}
    return {}


def _merge_headers(default_headers: Any, headers: Any) -> dict[str, str]:
    defaults = _headers(default_headers)
    explicit = _headers(headers)
    if not defaults:
        return explicit
    if not explicit:
        return defaults
    explicit_keys = {key.lower() for key in explicit}
    merged = {
        key: value
        for key, value in defaults.items()
        if key.lower() not in explicit_keys
    }
    merged.update(explicit)
    return merged


def _http_call(
    http_client: Any,
    method: str,
    url: Any,
    *,
    base_url: str = "",
    body: Any = None,
    headers: Any = None,
    default_headers: Any = None,
    with_response: bool = False,
) -> Any:
    if http_client is None:
        raise ChannelError("缺少 HTTP 客户端", "network_error", "legado")
    target = _validate_http_url(url, base_url)
    header_map = _merge_headers(default_headers, headers)
    upper = str(method or "GET").upper()
    if upper not in ("GET", "POST", "HEAD"):
        raise ChannelError(f"不支持的请求方法：{upper}", "invalid_method", "legado")
    body_text: str | None = None
    if body is not None:
        if isinstance(body, (Mapping, list, tuple)):
            body_text = json.dumps(body, ensure_ascii=False)
        else:
            body_text = str(body)
    if with_response and hasattr(http_client, "request_response"):
        try:
            response = http_client.request_response(
                target,
                method=upper,
                body=body_text,
                headers=header_map or None,
                encoding=None,
                channel_id="legado",
                follow_redirects=False,
            )
        except ChannelError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ChannelError(
                f"HTTP 请求失败：{exc}", "network_error", "legado"
            ) from exc
        if isinstance(response, Mapping):
            return {
                "body": str(response.get("body") or ""),
                "url": str(
                    response.get("url")
                    or response.get("final_url")
                    or response.get("requested_url")
                    or target
                ),
                "status": int(
                    response.get("status") or response.get("status_code") or 0
                ),
                "headers": _jsonable(response.get("headers") or {}),
            }
    if hasattr(http_client, "request_text_with_url"):
        try:
            result = http_client.request_text_with_url(
                target,
                method=upper,
                body=body_text,
                headers=header_map or None,
                encoding=None,
                channel_id="legado",
            )
        except TypeError as exc:
            # A narrow fake client may accept fewer keyword arguments.  Real
            # HttpClient errors are ChannelError; TypeError here is a signature
            # mismatch, so retry only the minimal signature below.
            logger.debug("request_text_with_url fallback: %s", exc)
            result = None
        except ChannelError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ChannelError(f"HTTP 请求失败：{exc}", "network_error", "legado") from exc
        if result is not None:
            if isinstance(result, tuple):
                return str(result[0])
            return str(result)
    try:
        if upper == "GET" and hasattr(http_client, "get_text"):
            return str(
                http_client.get_text(target, headers=header_map or None, encoding=None)
            )
        if upper == "POST" and hasattr(http_client, "post_text"):
            return str(
                http_client.post_text(
                    target,
                    body_text,
                    headers=header_map or None,
                    encoding=None,
                )
            )
    except ChannelError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ChannelError(f"HTTP 请求失败：{exc}", "network_error", "legado") from exc
    raise ChannelError("HTTP 客户端不支持当前请求方法", "network_error", "legado")


def _content_argument(value: Any, current: Any) -> Any:
    if value is None:
        return current
    return value


def _rule_root(content: Any, state: JSState | None = None) -> Any:
    from . import legado_rules as rules

    # A script may start with ``result`` exposed as an org.jsoup Elements
    # wrapper (when it references DOM methods such as ``result.sort``).  The
    # JS bridge serializes that wrapper as its element handle; passing the
    # handle onward to java.getElements/java.getString must resolve the stored
    # element instead of parsing the opaque string as HTML.
    if isinstance(content, str) and state is not None:
        element = state.elements.get(content)
        if element is not None:
            return element
    if isinstance(content, str):
        return rules._parse_root(content)
    return content


def _element_html(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return json.dumps(value, ensure_ascii=False)
    if hasattr(value, "decode") and hasattr(value, "attrs"):
        try:
            from . import legado_rules as rules

            return rules._html_outer(value)
        except Exception:
            pass
    return str(value)


def _rpc_get_string(
    args: list[Any],
    base_url: str,
    *,
    state: JSState | None = None,
    http_client: Any = None,
) -> str:
    from . import legado_rules as rules

    raw_rule = str(args[0] if args else "")
    second = args[1] if len(args) > 1 else None
    third = args[2] if len(args) > 2 else False
    if isinstance(second, bool):
        content = None
        is_url = second
    else:
        content = second
        is_url = bool(third)
    rule = raw_rule.strip()
    if content is None:
        # The wrapper passes current result explicitly; an explicit boolean is
        # handled above.  Avoid using a stale global when the wrapper omitted it.
        content = ""
    if not rule and isinstance(content, str):
        return rules._clean_text(content)
    # Nested JS in java.getString rules shares the same source runtime.
    value = rules.extract_text(
        _rule_root(content, state),
        rule,
        base_url=base_url,
        js_state=state,
        http_client=http_client,
    )
    if is_url:
        return rules._abs_url(value, base_url)
    return value


def _rpc_get_string_list(
    args: list[Any],
    base_url: str,
    *,
    state: JSState | None = None,
    http_client: Any = None,
) -> list[str]:
    from . import legado_rules as rules

    raw_rule = str(args[0] if args else "")
    second = args[1] if len(args) > 1 else None
    third = args[2] if len(args) > 2 else False
    if isinstance(second, bool):
        content = None
        is_url = second
    else:
        content = second
        is_url = bool(third)
    if content is None:
        content = ""
    root = _rule_root(content, state)
    if not raw_rule.strip():
        text = rules._clean_text(str(content)) if isinstance(content, str) else ""
        values = [text] if text else []
    else:
        values = rules.extract_texts(
            root,
            raw_rule,
            base_url=base_url,
            js_state=state,
            http_client=http_client,
        )
    if is_url:
        values = [rules._abs_url(item, base_url) for item in values]
        values = [item for item in values if item]
    return values


def _rpc_get_elements(
    args: list[Any],
    base_url: str,
    *,
    state: JSState | None = None,
    http_client: Any = None,
) -> list[str]:
    from . import legado_rules as rules

    raw_rule = str(args[0] if args else "")
    content = args[1] if len(args) > 1 else ""
    if content is None:
        content = ""
    if not raw_rule.strip():
        return []
    root = _rule_root(content, state)
    values = rules.extract_elements(
        root,
        raw_rule,
        base_url=base_url,
        js_state=state,
        http_client=http_client,
    )
    return [_element_html(value) for value in values]


def _decode_base64(value: Any) -> bytes:
    text = str(value or "").strip()
    if not text:
        return b""
    # Some sites embed JSON-escaped base64 inside inline scripts
    # (``\/`` and ``\u002b``/``\u002f`` escape sequences).
    for escaped, plain in (
        ("\\u002B", "+"),
        ("\\u002b", "+"),
        ("\\u002F", "/"),
        ("\\u002f", "/"),
        ("\\u003D", "="),
        ("\\u003d", "="),
        ("\\/", "/"),
    ):
        text = text.replace(escaped, plain)
    if "\\" in text:
        text = text.replace("\\", "")
    # Normalise URL-safe alphabets and tolerate whitespace in MIME chunks.
        text = "".join(text.split()).replace("-", "+").replace("_", "/")
    # Some sources embed base64 inside a larger template/URL expression;
    # tolerate stray decorations instead of rejecting the whole value.
    text = "".join(re.findall(r"[A-Za-z0-9+/=]", text)).rstrip("=")
    if len(text) % 4 == 1:
        text = text[:-1]
    padding = "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text + padding, validate=False)
    except Exception as exc:  # noqa: BLE001
        raise ChannelError(f"Base64 解码失败：{exc}", "js_error", "legado") from exc


def _store_element(state: JSState, element: Any) -> str:
    key = id(element)
    existing = state.element_index.get(key)
    if existing and state.elements.get(existing) is element:
        return existing
    state.next_element_id += 1
    handle = f"e{state.next_element_id}"
    state.elements[handle] = element
    state.element_index[key] = handle
    return handle


def _element_handles(state: JSState, raw: Any) -> list[Any]:
    if isinstance(raw, (list, tuple)):
        keys = raw
    else:
        keys = [raw]
    return [state.elements[str(key)] for key in keys if str(key) in state.elements]


def _jsoup_regex_selector(selector: str):
    """Translate Jsoup's ``:matches``/``:matchesOwn`` to marker attributes.

    Soup Sieve implements standard CSS only.  Legado rules (and therefore the
    Jsoup API exposed to their scripts) additionally support regular
    expression pseudo-classes.  We mark matching elements on the live parsed
    fragment and hand Soup Sieve a plain attribute selector; callers must
    remove the returned marker attributes in a ``finally`` block.
    """
    import re

    opening = re.compile(r":matches(?:Own)?\(", re.IGNORECASE)
    translated = selector
    marks: list[tuple[str, Any]] = []
    search_from = 0
    while True:
        match = opening.search(translated, search_from)
        if match is None:
            break
        own = match.group(0).lower().startswith(":matchesown")
        start = match.end()
        depth = 1
        index = start
        escaped = False
        in_class = False
        while index < len(translated):
            char = translated[index]
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == "[":
                in_class = True
            elif char == "]" and in_class:
                in_class = False
            elif not in_class:
                if char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if depth == 0:
                        break
            index += 1
        if depth:
            raise ValueError("unclosed :matches pseudo-class")
        raw_pattern = translated[start:index]
        compiled = _compile_jsoup_regex(raw_pattern)
        attr = f"data-mr-regex-{len(marks)}-b7e4"
        marks.append((attr, compiled, "own" if own else "text"))
        translated = translated[: match.start()] + f"[{attr}]" + translated[index + 1 :]
        search_from = match.start() + len(attr) + 2

    # Unlike CSS ``~=`` (one whitespace-separated word), Jsoup's ``~=``
    # compares the entire attribute with a regular expression.  Mark matching
    # attributes too, so these filters also work inside ``:not(...)`` and
    # ``:has(...)`` where a post-filter on the final result would be wrong.
    attribute_opening = re.compile(
        r"\[\s*([A-Za-z_:][\w:.-]*)\s*~\s*=\s*"
        r"(?:\"((?:\\.|[^\"])*)\"|'((?:\\.|[^'])*)'|([^\]]*?))\s*\]"
    )
    while True:
        match = attribute_opening.search(translated)
        if match is None:
            break
        raw_pattern = match.group(2)
        if raw_pattern is None:
            raw_pattern = match.group(3) if match.group(3) is not None else match.group(4)
        raw_pattern = str(raw_pattern or "").replace('\\"', '"').replace("\\'", "'").replace("\\\\", "\\")
        compiled = _compile_jsoup_regex(raw_pattern)
        attr = f"data-mr-regex-{len(marks)}-b7e4"
        marks.append((attr, compiled, match.group(1)))
        translated = translated[: match.start()] + f"[{attr}]" + translated[match.end() :]
    return translated, marks


def _compile_jsoup_regex(raw_pattern: str) -> Any:
    import re

    flags = 0
    pattern = raw_pattern
    if pattern.startswith("(?i)"):
        flags |= re.IGNORECASE
        pattern = pattern[4:]
    # Jsoup (Java) uses these syntaxes; map the common ones to Python.
    pattern = re.sub(
        r"\\Q(.*?)\\E", lambda m: re.escape(m.group(1)), pattern, flags=re.DOTALL
    )
    pattern = re.sub(r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>", r"(?P<\1>", pattern)
    pattern = re.sub(r"\\k<([A-Za-z_][A-Za-z0-9_]*)>", r"(?P=\1)", pattern)
    return re.compile(pattern, flags)


def _jsoup_mark_regex_roots(roots: list[Any], marks: list[tuple[str, Any]]) -> None:
    """Annotate each parsed root and its descendants for regex matching."""
    from bs4 import NavigableString

    for root in roots:
        nodes = [root] if hasattr(root, "attrs") else []
        find_all = getattr(root, "find_all", None)
        if callable(find_all):
            nodes.extend(find_all(True))
        seen: set[int] = set()
        for node in nodes:
            if id(node) in seen or not hasattr(node, "attrs"):
                continue
            seen.add(id(node))
            children = list(getattr(node, "children", []))
            for attr, compiled, mode in marks:
                if mode == "text":
                    text = node.get_text(" ", strip=True) if hasattr(node, "get_text") else ""
                elif mode == "own":
                    text = " ".join(
                        str(child).strip()
                        for child in children
                        if isinstance(child, NavigableString)
                    ).strip()
                else:
                    getter = getattr(node, "get", None)
                    value = getter(mode) if callable(getter) else None
                    if value is None:
                        continue
                    text = " ".join(str(item) for item in value) if isinstance(value, (list, tuple)) else str(value)
                text = " ".join(text.split())
                if compiled.search(text):
                    node.attrs[attr] = ""


def _jsoup_attr_filters_match(node: Any, filters: list[tuple[str, Any]]) -> bool:
    """Apply Jsoup's regular-expression attribute filters to one node."""
    if not filters:
        return True
    getter = getattr(node, "get", None)
    if not callable(getter):
        return False
    for attribute, pattern in filters:
        value = getter(attribute)
        if value is None or pattern.search(str(value)) is None:
            return False
    return True


def _describe_jsoup_element(element: Any) -> dict[str, Any]:
    """Serialize read-only DOM data once so JS loops avoid per-item RPC replay."""
    attrs: dict[str, str] = {}
    raw_attrs = getattr(element, "attrs", None)
    if isinstance(raw_attrs, Mapping):
        for name, value in raw_attrs.items():
            if isinstance(value, (list, tuple)):
                text = " ".join(str(item) for item in value)
            else:
                text = "" if value is None else str(value)
            attrs[str(name)] = text
    raw_text = (
        element.get_text(" ", strip=True)
        if hasattr(element, "get_text")
        else str(element).strip()
    )
    text = " ".join(str(raw_text).split())
    own_raw = ""
    if hasattr(element, "find_all"):
        try:
            from bs4 import NavigableString

            own_raw = " ".join(
                str(child).strip()
                for child in getattr(element, "children", [])
                if isinstance(child, NavigableString)
            ).strip()
        except Exception:  # noqa: BLE001
            own_raw = ""
    own_text = " ".join(own_raw.split())
    html = (
        element.decode_contents()
        if hasattr(element, "decode_contents")
        else str(element)
    )
    tag = str(getattr(element, "name", "") or "").lower()
    data_text = element.get_text() if tag in ("script", "style") and hasattr(element, "get_text") else ""
    return {
        "attrs": attrs,
        "text": text,
        "ownText": own_text,
        "html": html,
        "outer": str(element),
        "data": str(data_text),
    }


def _rpc_jsoup(kind: str, args: list[Any], state: JSState) -> Any:
    """A deliberately small org.jsoup bridge for real Legado rule scripts."""
    if kind == "jsoup.unescape":
        from html import unescape

        return unescape(str(args[0] if args else ""))
    if kind == "jsoup.parse":
        try:
            from bs4 import BeautifulSoup
        except Exception as exc:  # noqa: BLE001
            raise ChannelError(
                "当前环境缺少 BeautifulSoup，无法执行 Jsoup 解析",
                "js_error",
                "legado",
            ) from exc
        soup = BeautifulSoup(str(args[0] if args else ""), "html.parser")
        # Jsoup returns the parsed document's root element; storing the
        # BeautifulSoup document itself would lose ``attrs`` on one-node
        # fragments such as ``Jsoup.parse('<a href="...">').attr('href')``.
        top_level = [
            child for child in soup.contents if getattr(child, "name", None)
        ]
        root = top_level[0] if len(top_level) == 1 else soup
        return [_store_element(state, root)]
    if kind == "jsoup.parse_many":
        try:
            from bs4 import BeautifulSoup
        except Exception as exc:  # noqa: BLE001
            raise ChannelError(
                "当前环境缺少 BeautifulSoup，无法执行 Jsoup 解析",
                "js_error",
                "legado",
            ) from exc
        source_items = args[0] if args and isinstance(args[0], (list, tuple)) else []
        handles: list[str] = []
        for item in source_items:
            text = "" if item is None else str(item)
            soup = BeautifulSoup(text, "html.parser")
            root = soup.find() or soup
            handles.append(_store_element(state, root))
        return handles
    if kind == "jsoup.describe_many":
        described_handles = _element_handles(state, args[0] if args else [])
        return [_describe_jsoup_element(element) for element in described_handles]
    if kind == "jsoup.selectFirst":
        return _rpc_jsoup("jsoup.select", args, state)[:1]
    handles = _element_handles(state, args[0] if args else [])
    if kind == "jsoup.select":
        selector = str(args[1] if len(args) > 1 else "").strip()
        if not selector:
            return []
        found: list[str] = []
        regex_markers: list[tuple[str, Any]] = []
        attr_filters: list[tuple[str, Any]] = []
        css_selector = selector
        try:
            from .legado_rules import _translate_css

            css_selector, regex_markers = _jsoup_regex_selector(selector)
            css_selector, attr_filters = _translate_css(css_selector)
            if regex_markers:
                _jsoup_mark_regex_roots(handles, regex_markers)
            try:
                import soupsieve
            except Exception:  # noqa: BLE001 - optional dependency
                soupsieve = None
            seen: set[int] = set()
            for element in handles:
                # Jsoup's ``Elements.select`` includes the collection roots
                # themselves when they match.  BeautifulSoup's Tag.select
                # only walks descendants, while Legado rules routinely hold a
                # collection and select attributes on its members (e.g.
                # ``groups.select('[data-id=2]')``).
                if soupsieve is not None and id(element) not in seen:
                    try:
                        if soupsieve.match(css_selector, element):
                            if _jsoup_attr_filters_match(element, attr_filters):
                                seen.add(id(element))
                                found.append(_store_element(state, element))
                    except Exception:  # noqa: BLE001 - match validates below
                        pass
                if soupsieve is not None and hasattr(element, "attrs"):
                    try:
                        children = soupsieve.select(css_selector, element)
                    except Exception:  # noqa: BLE001 - validated below
                        children = []
                else:
                    select = getattr(element, "select", None)
                    children = select(css_selector) if callable(select) else []
                for child in children:
                    if id(child) not in seen and _jsoup_attr_filters_match(child, attr_filters):
                        seen.add(id(child))
                        found.append(_store_element(state, child))
        except Exception as exc:  # noqa: BLE001
            raise ChannelError(
                f"Jsoup 选择器无效：{selector[:120]}", "js_error", "legado"
            ) from exc
        finally:
            for attr, *_ in regex_markers:
                for element in handles:
                    nodes = [element] if hasattr(element, "attrs") else []
                    find_all = getattr(element, "find_all", None)
                    if callable(find_all):
                        nodes.extend(find_all(attrs={attr: True}))
                    for node in nodes:
                        attrs = getattr(node, "attrs", None)
                        if isinstance(attrs, dict):
                            attrs.pop(attr, None)
        return found
    if kind == "jsoup.all":
        results: list[str] = []
        for element in handles:
            if hasattr(element, "find_all"):
                results.append(_store_element(state, element))
                for child in element.find_all(True):
                    results.append(_store_element(state, child))
        return results
    if kind == "jsoup.attributes":
        pairs: list[list[str]] = []
        for element in handles[:1]:
            attrs = getattr(element, "attrs", None)
            if not isinstance(attrs, Mapping):
                continue
            for name, value in attrs.items():
                if isinstance(value, (list, tuple)):
                    text = " ".join(str(item) for item in value)
                else:
                    text = "" if value is None else str(value)
                pairs.append([str(name), text])
        return pairs
    if kind == "jsoup.nextElementSibling":
        siblings: list[str] = []
        for element in handles:
            sibling = getattr(element, "find_next_sibling", lambda: None)()
            if sibling is not None and getattr(sibling, "name", None):
                siblings.append(_store_element(state, sibling))
        return siblings
    if kind == "jsoup.previousElementSibling":
        siblings = []
        for element in handles:
            sibling = getattr(element, "find_previous_sibling", lambda: None)()
            if sibling is not None and getattr(sibling, "name", None):
                siblings.append(_store_element(state, sibling))
        return siblings
    if not handles:
        return {
            "jsoup.attr": "",
            "jsoup.text": "",
            "jsoup.ownText": "",
            "jsoup.html": "",
            "jsoup.outer": "",
            "jsoup.eachText": [],
            "jsoup.data": "",
        }.get(kind)
    if kind == "jsoup.attr":
        name = str(args[1] if len(args) > 1 else "")
        value = handles[0].get(name) if hasattr(handles[0], "get") else None
        if value is None:
            return ""
        return value if isinstance(value, str) else " ".join(str(v) for v in value)
    if kind == "jsoup.hasAttr":
        name = str(args[1] if len(args) > 1 else "")
        return bool(hasattr(handles[0], "has_attr") and handles[0].has_attr(name))
    if kind in ("jsoup.text", "jsoup.ownText"):
        pieces: list[str] = []
        for element in handles:
            if kind == "jsoup.text":
                value = element.get_text(" ", strip=True) if hasattr(element, "get_text") else str(element).strip()
            else:
                value = ""
                if hasattr(element, "find_all"):
                    from bs4 import NavigableString
                    value = " ".join(
                        str(child).strip()
                        for child in getattr(element, "children", [])
                        if isinstance(child, NavigableString)
                    ).strip()
            if value:
                pieces.append(" ".join(value.split()))
        return " ".join(pieces)
    if kind == "jsoup.eachText":
        return [
            " ".join((element.get_text(" ", strip=True) if hasattr(element, "get_text") else str(element)).split())
            for element in handles
        ]
    if kind == "jsoup.html":
        element = handles[0]
        return element.decode_contents() if hasattr(element, "decode_contents") else str(element)
    if kind == "jsoup.outer":
        return str(handles[0])
    if kind == "jsoup.data":
        name = str(args[1]) if len(args) > 1 and args[1] is not None else ""
        if name:
            value = handles[0].get("data-" + name) if hasattr(handles[0], "get") else ""
            return str(value or "")
        element = handles[0]
        tag = str(getattr(element, "name", "") or "").lower()
        if tag in ("script", "style"):
            return element.get_text() if hasattr(element, "get_text") else str(element)
        return ""
    if kind == "jsoup.remove":
        for element in handles:
            if hasattr(element, "decompose"):
                element.decompose()
            elif hasattr(element, "extract"):
                element.extract()
        return None
    if kind == "jsoup.hasClass":
        name = str(args[1] if len(args) > 1 else "")
        return bool(getattr(handles[0], "has_attr", lambda _: False)("class")) and name in (handles[0].get("class") or [])
    raise ChannelError(f"Legado JS 调用了不支持的 Jsoup 接口：{kind}", "js_error", "legado")


def _time_format(value: Any) -> str:
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(stamp):
        return ""
    # Legado's Java API takes epoch milliseconds; tolerate seconds as well.
    if abs(stamp) < 100_000_000_000:
        stamp *= 1000.0
    try:
        return time.strftime("%Y/%m/%d %H:%M:%S", time.localtime(stamp / 1000.0))
    except (OSError, OverflowError, ValueError):
        return ""


_NAMED_TZ_OFFSETS = {
    "utc": 0.0,
    "gmt": 0.0,
    "z": 0.0,
    "asia/shanghai": 8.0,
    "asia/chongqing": 8.0,
    "asia/hong_kong": 8.0,
    "asia/taipei": 8.0,
    "asia/tokyo": 9.0,
    "america/new_york": -5.0,
}


def _parse_tz_offset(tz_spec: Any) -> datetime.timezone | None:
    if tz_spec is None or isinstance(tz_spec, bool):
        return None
    if isinstance(tz_spec, (int, float)):
        hours = float(tz_spec)
        if not math.isfinite(hours) or abs(hours) >= 24.0:
            return None
        return datetime.timezone(datetime.timedelta(hours=hours))
    raw = str(tz_spec).strip()
    if not raw:
        return None
    low = raw.lower()
    if low in _NAMED_TZ_OFFSETS:
        return datetime.timezone(datetime.timedelta(hours=_NAMED_TZ_OFFSETS[low]))
    cleaned = re.sub(r"^(?:utc|gmt)", "", raw, flags=re.IGNORECASE).strip()
    match = re.fullmatch(r"([+-]?)(\d{1,2})(?::?(\d{2}))?", cleaned)
    if match:
        sign = -1.0 if match.group(1) == "-" else 1.0
        hrs = int(match.group(2))
        mins = int(match.group(3) or "0")
        total_hours = sign * (hrs + mins / 60.0)
        if abs(total_hours) < 24.0:
            return datetime.timezone(datetime.timedelta(hours=total_hours))
    return None


def _format_java_date(
    value: Any,
    pattern: str,
    *,
    tz_spec: Any = None,
    default_utc: bool = False,
) -> str:
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(stamp):
        return ""
    if abs(stamp) < 100_000_000_000:
        stamp *= 1000.0
    tz = _parse_tz_offset(tz_spec)
    if tz is None and default_utc:
        tz = datetime.timezone.utc
    try:
        dt = datetime.datetime.fromtimestamp(stamp / 1000.0, tz=tz)
    except (OSError, OverflowError, ValueError):
        return ""
    fmt = str(pattern or "yyyy-MM-dd HH:mm:ss")
    ms = int(round(dt.microsecond / 1000.0)) % 1000
    hour12 = dt.hour % 12 or 12
    tokens = {
        "yyyy": f"{dt.year:04d}",
        "yy": f"{dt.year % 100:02d}",
        "MM": f"{dt.month:02d}",
        "M": str(dt.month),
        "dd": f"{dt.day:02d}",
        "d": str(dt.day),
        "HH": f"{dt.hour:02d}",
        "H": str(dt.hour),
        "hh": f"{hour12:02d}",
        "h": str(hour12),
        "mm": f"{dt.minute:02d}",
        "m": str(dt.minute),
        "ss": f"{dt.second:02d}",
        "s": str(dt.second),
        "SSS": f"{ms:03d}",
        "a": "AM" if dt.hour < 12 else "PM",
    }
    ordered_keys = ("yyyy", "SSS", "yy", "MM", "dd", "HH", "hh", "mm", "ss", "M", "d", "H", "h", "m", "s", "a")
    out: list[str] = []
    i = 0
    length = len(fmt)
    while i < length:
        ch = fmt[i]
        if ch == "'":
            if i + 1 < length and fmt[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            i += 1
            while i < length:
                if fmt[i] == "'":
                    if i + 1 < length and fmt[i + 1] == "'":
                        out.append("'")
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    out.append(fmt[i])
                    i += 1
            continue
        matched = False
        for key in ordered_keys:
            if fmt.startswith(key, i):
                out.append(tokens[key])
                i += len(key)
                matched = True
                break
        if not matched:
            out.append(ch)
            i += 1
    return "".join(out)


def _regex_match_rpc(args: list[Any]) -> dict[str, Any]:
    op = str(args[0] if args else "find_all")
    pattern = str(args[1] if len(args) > 1 and args[1] is not None else "")
    text = str(args[2] if len(args) > 2 and args[2] is not None else "")
    java_flags = int(args[3] or 0) if len(args) > 3 and args[3] is not None else 0
    py_flags = 0
    if java_flags & 2:
        py_flags |= re.IGNORECASE
    if java_flags & 8:
        py_flags |= re.MULTILINE
    if java_flags & 32:
        py_flags |= re.DOTALL
    try:
        compiled = re.compile(pattern, py_flags)
    except re.error as exc:
        raise ChannelError(f"无效的正则表达式：{exc}", "js_error", "legado") from exc
    matches: list[dict[str, Any]] = []
    if op == "fullmatch":
        m = compiled.fullmatch(text)
        if m is not None:
            groups = [m.group(i) for i in range(compiled.groups + 1)]
            spans = [[m.start(i), m.end(i)] for i in range(compiled.groups + 1)]
            matches.append({"groups": groups, "spans": spans})
    else:
        for idx, m in enumerate(compiled.finditer(text)):
            if idx >= 5000:
                break
            groups = [m.group(i) for i in range(compiled.groups + 1)]
            spans = [[m.start(i), m.end(i)] for i in range(compiled.groups + 1)]
            matches.append({"groups": groups, "spans": spans})
    return {"group_count": compiled.groups, "matches": matches}


def _signed_byte_list(data: bytes) -> list[int]:
    """Mirror Java's signed byte[] when a result crosses into JavaScript."""
    return [value if value < 128 else value - 256 for value in data]


def _bytes_from_js(value: Any, encoding: str = "utf-8") -> bytes:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode(encoding)
    if isinstance(value, (list, tuple)):
        return bytes(int(item) & 0xFF for item in value)
    raise ChannelError("JS 字节参数类型无效", "js_error", "legado")


def _crypto_modules() -> Any:
    try:
        from Crypto.Cipher import AES, DES, DES3, PKCS1_v1_5
        from Crypto.PublicKey import RSA
    except Exception as exc:  # noqa: BLE001
        raise ChannelError(
            "当前环境缺少加密库（pycryptodome），无法执行插件 JS 加密",
            "js_error",
            "legado",
        ) from exc
    return AES, DES, DES3, PKCS1_v1_5, RSA


def _symmetric_apply(
    transformation: str,
    key: Any,
    iv: Any,
    data: Any,
    *,
    encrypt: bool,
    input_mode: str = "bytes",
) -> Any:
    """Execute HUTool-style AES/DES/DESede operations for Legado JS rules."""
    AES, DES, DES3, _, _ = _crypto_modules()
    parts = [part.strip().lower() for part in str(transformation).split("/") if part.strip()]
    if not parts:
        raise ChannelError("对称加密算法为空", "js_error", "legado")
    algorithm = parts[0]
    mode = parts[1] if len(parts) > 1 else "ecb"
    padding = parts[2] if len(parts) > 2 else "pkcs5padding"
    cipher_specs = {
        "aes": (AES, (16, 24, 32), 16),
        "des": (DES, (8,), 8),
        "desede": (DES3, (16, 24), 8),
    }
    if algorithm not in cipher_specs:
        raise ChannelError(f"不支持的对称加密算法：{transformation}", "js_error", "legado")
    module, key_lengths, block_size = cipher_specs[algorithm]
    key_bytes = _bytes_from_js(key)
    if len(key_bytes) not in key_lengths:
        raise ChannelError(f"对称加密密钥长度无效：{transformation}", "js_error", "legado")
    if input_mode == "base64":
        raw = _decode_base64(data)
    elif encrypt:
        raw = _bytes_from_js(data)
    else:
        raw = _bytes_from_js(data)
    if encrypt:
        if padding == "nopadding":
            if len(raw) % block_size:
                raise ChannelError("待加密数据长度不是分组的整数倍", "js_error", "legado")
            padded = raw
        elif padding in ("zeropadding", "zerobytespadding"):
            padded = raw + b"\x00" * ((-len(raw)) % block_size)
        elif padding in ("pkcs5padding", "pkcs7padding", "pkcs7", "pkcs5"):
            pad = block_size - (len(raw) % block_size)
            padded = raw + bytes([pad]) * pad
        else:
            raise ChannelError(f"不支持的填充方式：{padding}", "js_error", "legado")
    else:
        if len(raw) % block_size:
            raise ChannelError("密文长度不是分组的整数倍", "js_error", "legado")
        padded = raw
    mode_name = getattr(module, f"MODE_{mode.upper()}", None)
    if mode_name is None:
        raise ChannelError(f"不支持的加密模式：{mode}", "js_error", "legado")
    try:
        if mode == "ecb":
            cipher = module.new(key_bytes, mode_name)
        elif mode == "cbc":
            iv_bytes = _bytes_from_js(iv)
            if len(iv_bytes) != block_size:
                raise ChannelError(f"加密向量长度无效：{transformation}", "js_error", "legado")
            cipher = module.new(key_bytes, mode_name, iv=iv_bytes)
        else:
            raise ChannelError(f"不支持的加密模式：{mode}", "js_error", "legado")
        result = cipher.encrypt(padded) if encrypt else cipher.decrypt(padded)
    except ChannelError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ChannelError(f"JS 加解密失败：{exc}", "js_error", "legado") from exc
    if not encrypt:
        if padding in ("pkcs5padding", "pkcs7padding", "pkcs7", "pkcs5"):
            if not result or not 1 <= result[-1] <= block_size:
                raise ChannelError("JS 解密失败：填充无效", "js_error", "legado")
            pad = result[-1]
            if result[-pad:] != bytes([pad]) * pad:
                raise ChannelError("JS 解密失败：填充无效", "js_error", "legado")
            result = result[:-pad]
        elif padding in ("zeropadding", "zerobytespadding"):
            result = result.rstrip(b"\x00")
    return _signed_byte_list(result)


def _rsa_apply(args: list[Any]) -> Any:
    _, _, _, PKCS1_v1_5, RSA = _crypto_modules()
    operation = str(args[0] if args else "")
    transformation = str(args[1] if len(args) > 1 else "RSA/ECB/PKCS1Padding")
    key_value = args[2] if len(args) > 2 else None
    data = args[3] if len(args) > 3 else ""
    if key_value is None:
        raise ChannelError("RSA 密钥尚未设置", "js_error", "legado")
    key_bytes = _bytes_from_js(key_value)
    raw: bytes
    if operation == "decryptStr":
        raw = _decode_base64(data) if isinstance(data, str) else _bytes_from_js(data)
    elif operation == "encrypt":
        raw = _bytes_from_js(data)
    elif operation == "decrypt":
        raw = _decode_base64(data) if isinstance(data, str) else _bytes_from_js(data)
    else:
        raw = _bytes_from_js(data)
    try:
        key = RSA.import_key(key_bytes)
        if "oaep" in transformation.lower():
            from Crypto.Cipher import PKCS1_OAEP
            cipher = PKCS1_OAEP.new(key.public_key() if operation.startswith("encrypt") else key)
        else:
            cipher = PKCS1_v1_5.new(key.public_key() if operation.startswith("encrypt") else key)
        if operation.startswith("encrypt"):
            output = cipher.encrypt(raw)
        else:
            sentinel = object()
            output = cipher.decrypt(raw, sentinel)
            if output is sentinel:
                raise ChannelError("JS RSA 解密失败", "js_error", "legado")
    except ChannelError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ChannelError(f"JS RSA 操作失败：{exc}", "js_error", "legado") from exc
    if operation == "decryptStr":
        return output.decode("utf-8", errors="replace")
    if operation == "encryptBase64":
        return base64.b64encode(output).decode("ascii")
    if operation == "encryptHex":
        return output.hex()
    return _signed_byte_list(output)


def _handle_rpc(
    kind: str,
    args: list[Any],
    *,
    http_client: Any,
    state: JSState,
    base_url: str,
) -> Any:
    source_headers = state.source_info.get("header")
    if kind == "http.ajax":
        return _http_call(
            http_client,
            "GET",
            args[0] if args else "",
            base_url=base_url,
            default_headers=source_headers,
        )
    if kind == "http.connect":
        return _http_call(
            http_client,
            "GET",
            args[0] if args else "",
            base_url=base_url,
            headers=args[1] if len(args) > 1 else None,
            default_headers=source_headers,
        )
    if kind == "http.webView":
        # Headless approximation of Legado's WebView: a plain GET whose body
        # is returned to the script.  JavaScript-rendered pages still require
        # a real browser engine, but static pages work without one.
        return _http_call(
            http_client,
            "GET",
            args[0] if args else "",
            base_url=base_url,
            default_headers=source_headers,
        )
    if kind == "http.get":
        return _http_call(
            http_client,
            "GET",
            args[0] if args else "",
            base_url=base_url,
            headers=args[1] if len(args) > 1 else None,
            default_headers=source_headers,
            with_response=True,
        )
    if kind == "http.post":
        return _http_call(
            http_client,
            "POST",
            args[0] if args else "",
            base_url=base_url,
            body=args[1] if len(args) > 1 else None,
            headers=args[2] if len(args) > 2 else None,
            default_headers=source_headers,
            with_response=True,
        )
    if kind == "http.head":
        return _http_call(
            http_client,
            "HEAD",
            args[0] if args else "",
            base_url=base_url,
            headers=args[1] if len(args) > 1 else None,
            default_headers=source_headers,
            with_response=True,
        )
    if kind == "java.getString":
        return _rpc_get_string(
            args, base_url, state=state, http_client=http_client
        )
    if kind == "java.getStringList":
        return _rpc_get_string_list(
            args, base_url, state=state, http_client=http_client
        )
    if kind == "java.getElements":
        return _rpc_get_elements(
            args, base_url, state=state, http_client=http_client
        )
    if kind == "java.randomUUID":
        return str(uuid.uuid4())
    if kind == "java.randomBytes":
        try:
            length = int(args[0] if args else 0)
        except (TypeError, ValueError) as exc:
            raise ChannelError("SecureRandom 字节长度无效", "js_error", "legado") from exc
        if length < 0 or length > 65536:
            raise ChannelError("SecureRandom 字节长度超出限制", "js_error", "legado")
        return _signed_byte_list(os.urandom(length))
    if kind == "java.gunzip":
        raw = bytes(int(item) & 0xFF for item in (args[0] or []))
        max_bytes = 16 * 1024 * 1024
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as stream:
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ChannelError("GZIP 解压结果超过大小限制", "js_error", "legado")
                    chunks.append(chunk)
            return _signed_byte_list(b"".join(chunks))
        except ChannelError:
            raise
        except (OSError, EOFError, zlib.error) as exc:
            raise ChannelError(f"GZIP 解压失败：{exc}", "js_error", "legado") from exc
    if kind == "java.downloadFile":
        # Legado JsExtensions supports downloadFile(url) and downloadFile(content, url).
        # Store strictly inside the per-source sandboxed cache namespace.
        if len(args) >= 2 and args[1] is not None:
            content_text = "" if args[0] is None else str(args[0])
            url_text = str(args[1])
        else:
            url_text = str(args[0] if args else "")
            if not url_text:
                return ""
            content_text = _http_call(
                http_client,
                "GET",
                url_text,
                base_url=base_url,
                default_headers=source_headers,
            )
        digest = hashlib.md5(url_text.encode("utf-8", "surrogatepass")).hexdigest()
        rel_key = f"cache/{digest}"
        state.files[rel_key] = content_text
        if state.cache_dir:
            try:
                root = Path(state.cache_dir).resolve()
                target = (root / "cache" / digest).resolve()
                if target.is_relative_to(root):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content_text, encoding="utf-8")
            except OSError as exc:
                logger.debug("写入沙箱缓存文件失败：%s", exc)
        return rel_key
    if kind == "java.readTxtFile":
        raw_path = "" if not args or args[0] is None else str(args[0]).strip()
        if not raw_path:
            return ""
        normalized = raw_path.replace("\\", "/").lstrip("/")
        if "\x00" in normalized or Path(raw_path).is_absolute():
            return ""
        parts = [p for p in normalized.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts):
            return ""
        rel_key = "/".join(parts)
        if rel_key in state.files:
            return state.files[rel_key]
        cache_key = f"cache/{rel_key}"
        if cache_key in state.files:
            return state.files[cache_key]
        if state.cache_dir:
            try:
                root = Path(state.cache_dir).resolve()
                for candidate_rel in (rel_key, cache_key):
                    candidate = (root / candidate_rel).resolve()
                    if candidate.is_relative_to(root) and candidate.is_file():
                        return candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return ""
        return ""
    if kind == "java.openUrl":
        target = "" if not args or args[0] is None else str(args[0])
        state.logs.append(f"[openUrl] {target}")
        logger.debug("Legado JS openUrl (headless ignored): %s", target)
        return None
    if kind == "java.digestHex":
        algorithm = str(args[1] if len(args) > 1 else "MD5").lower()
        aliases = {
            "md5": "md5",
            "sha1": "sha1",
            "sha-1": "sha1",
            "sha256": "sha256",
            "sha-256": "sha256",
            "sha512": "sha512",
            "sha-512": "sha512",
        }
        if algorithm not in aliases:
            raise ChannelError(f"不支持的哈希算法：{algorithm}", "js_error", "legado")
        return hashlib.new(aliases[algorithm], str(args[0] if args else "").encode("utf-8")).hexdigest()
    if kind in ("java.hmacBase64", "java.hmacHex"):
        import hmac as _hmac

        message = str(args[0] if args else "")
        algorithm = re.sub(r"[^a-z0-9]", "", str(args[1] if len(args) > 1 else "HmacSHA256").lower())
        key = str(args[2] if len(args) > 2 else "")
        if algorithm in ("hmacsha1", "hmacsha"):
            digest = "sha1"
        elif algorithm in ("hmacsha256",):
            digest = "sha256"
        elif algorithm in ("hmacsha512",):
            digest = "sha512"
        elif algorithm in ("hmacmd5",):
            digest = "md5"
        else:
            raise ChannelError(f"不支持的 HMAC 算法：{algorithm}", "js_error", "legado")
        raw = _hmac.new(key.encode("utf-8"), message.encode("utf-8"), digest).digest()
        if kind == "java.hmacHex":
            return raw.hex()
        return base64.b64encode(raw).decode("ascii")
    if kind == "java.md5Encode":
        return hashlib.md5(str(args[0] if args else "").encode("utf-8")).hexdigest()
    if kind == "java.md5Encode16":
        digest = hashlib.md5(str(args[0] if args else "").encode("utf-8")).hexdigest()
        return digest[8:24]
    if kind == "java.base64Encode":
        value = args[0] if args else ""
        raw = _bytes_from_js(value) if isinstance(value, (list, tuple)) else str(value).encode("utf-8")
        return base64.b64encode(raw).decode("ascii")
    if kind == "java.base64Decode":
        return _decode_base64(args[0] if args else "").decode("utf-8", errors="replace")
    if kind == "java.base64DecodeToByteArray":
        return _signed_byte_list(_decode_base64(args[0] if args else ""))
    if kind == "java.tripleDESEncodeBase64Str":
        # Hutool signature: (data, key, mode, padding, iv).  Legado exposes
        # this legacy helper to Qidian-style signers.
        data_text = str(args[0] if args else "")
        key = str(args[1] if len(args) > 1 and args[1] is not None else "")
        mode = str(args[2] if len(args) > 2 and args[2] else "CBC").upper()
        padding = str(args[3] if len(args) > 3 and args[3] else "PKCS5Padding")
        iv = str(args[4] if len(args) > 4 and args[4] is not None else "")
        encrypted = _symmetric_apply(
            f"DESede/{mode}/{padding}",
            key.encode("utf-8"),
            iv.encode("utf-8"),
            data_text.encode("utf-8"),
            encrypt=True,
        )
        raw_encrypted = bytes((item & 0xFF) for item in encrypted)
        return base64.b64encode(raw_encrypted).decode("ascii")
    if kind == "java.hexDecodeToByteArray":
        text = re.sub(r"\s+", "", str(args[0] if args else ""))
        if text.lower().startswith("0x"):
            text = text[2:]
        if len(text) % 2:
            text = "0" + text
        try:
            return _signed_byte_list(bytes.fromhex(text))
        except ValueError as exc:
            raise ChannelError(f"十六进制解码失败：{exc}", "js_error", "legado") from exc
    if kind == "java.strToBytes":
        charset = str(args[1]) if len(args) > 1 and args[1] else "utf-8"
        try:
            return _signed_byte_list(str(args[0] if args else "").encode(charset))
        except (LookupError, UnicodeEncodeError) as exc:
            raise ChannelError(f"字符串编码失败：{exc}", "js_error", "legado") from exc
    if kind == "java.bytesToStr":
        charset = str(args[1]) if len(args) > 1 and args[1] else "utf-8"
        raw = _bytes_from_js(args[0] if args else [])
        try:
            return raw.decode(charset, errors="replace")
        except LookupError as exc:
            raise ChannelError(f"不支持的字符集：{charset}", "js_error", "legado") from exc
    if kind in ("java.aesBase64DecodeToString", "java.aesBase64DecodeToByteArray"):
        # Legado exposes Hutool-style helpers:
        # java.aesBase64DecodeToString(base64, key, "AES/CBC/PKCS5Padding", iv)
        encrypted = _decode_base64(args[0] if args else "")
        key = args[1] if len(args) > 1 else ""
        transformation = str(args[2] if len(args) > 2 and args[2] else "AES/ECB/PKCS5Padding")
        iv = args[3] if len(args) > 3 else ""
        plain = _symmetric_apply(
            transformation,
            key,
            iv,
            _signed_byte_list(encrypted),
            encrypt=False,
        )
        raw_plain = bytes((item & 0xFF) for item in plain)
        if kind == "java.aesBase64DecodeToString":
            try:
                return raw_plain.decode("utf-8")
            except UnicodeDecodeError:
                return raw_plain.decode("utf-8", errors="replace")
        return plain
    if kind == "crypto.symmetric":
        operation = str(args[0] if args else "")
        transformation = str(args[1] if len(args) > 1 else "")
        key = args[2] if len(args) > 2 else None
        iv = args[3] if len(args) > 3 else None
        data = args[4] if len(args) > 4 else ""
        if operation == "decryptStr" and isinstance(data, str):
            raw = _decode_base64(data)
            plain = _symmetric_apply(
                transformation, key, iv, _signed_byte_list(raw), encrypt=False
            )
            return bytes((item & 0xFF) for item in plain).decode("utf-8", errors="replace")
        if operation == "encryptBase64":
            raw = _bytes_from_js(data)
            encrypted = _symmetric_apply(
                transformation, key, iv, _signed_byte_list(raw), encrypt=True
            )
            return base64.b64encode(
                bytes((item & 0xFF) for item in encrypted)
            ).decode("ascii")
        if operation == "encryptHex":
            raw = _bytes_from_js(data)
            encrypted = _symmetric_apply(
                transformation, key, iv, _signed_byte_list(raw), encrypt=True
            )
            return bytes((item & 0xFF) for item in encrypted).hex()
        if operation == "encrypt":
            return _symmetric_apply(
                transformation, key, iv, data, encrypt=True
            )
        if operation == "decryptStr":
            decrypted = _symmetric_apply(
                transformation, key, iv, data, encrypt=False
            )
            return bytes((item & 0xFF) for item in decrypted).decode(
                "utf-8", errors="replace"
            )
        if operation == "decrypt":
            return _symmetric_apply(
                transformation, key, iv, data, encrypt=False
            )
        raise ChannelError(f"不支持的加解密操作：{operation}", "js_error", "legado")
    if kind == "crypto.rsa":
        return _rsa_apply(args)
    if kind == "java.hexDecodeToString":
        text = str(args[0] if args else "").strip()
        try:
            return bytes.fromhex(text).decode("utf-8", errors="replace")
        except ValueError as exc:
            raise ChannelError(f"十六进制解码失败：{exc}", "js_error", "legado") from exc
    if kind == "java.hashBytes":
        algorithm = str(args[0] if args else "MD5").strip().lower().replace("-", "")
        aliases = {
            "md5": "md5",
            "sha1": "sha1",
            "sha256": "sha256",
            "sha384": "sha384",
            "sha512": "sha512",
        }
        if algorithm not in aliases:
            raise ChannelError(f"不支持的哈希算法：{algorithm}", "js_error", "legado")
        raw = _bytes_from_js(args[1] if len(args) > 1 else [])
        return _signed_byte_list(hashlib.new(aliases[algorithm], raw).digest())
    if kind == "java.cipher":
        transformation = str(args[0] if args else "")
        mode = args[1] if len(args) > 1 else 0
        key = args[2] if len(args) > 2 else []
        iv = args[3] if len(args) > 3 else []
        data = args[4] if len(args) > 4 else []
        result = _symmetric_apply(
            transformation,
            key,
            iv or None,
            data,
            encrypt=mode == 1,
        )
        return _signed_byte_list(bytes(int(item) & 0xFF for item in result))
    if kind == "java.timeFormat":
        return _time_format(args[0] if args else 0)
    if kind == "java.formatDate":
        return _format_java_date(
            args[0] if args else None,
            str(args[1] if len(args) > 1 and args[1] else "yyyy-MM-dd HH:mm:ss"),
            tz_spec=args[2] if len(args) > 2 else None,
            default_utc=False,
        )
    if kind == "java.timeFormatUTC":
        return _format_java_date(
            args[0] if args else None,
            str(args[1] if len(args) > 1 and args[1] else "yyyy-MM-dd HH:mm:ss"),
            tz_spec=args[2] if len(args) > 2 else 0,
            default_utc=True,
        )
    if kind == "java.regexMatch":
        return _regex_match_rpc(args)
    if kind == "java.put":
        key = str(args[0]) if args else ""
        value = _jsonable(args[1] if len(args) > 1 else None)
        state.java_values[key] = value
        # Legado's ``java.put`` doubles as an inline-template expression:
        # ``{{key;java.put("key", key)}}`` must leave the stored value in the
        # request URL while making it available to the following rule script.
        return value
    if kind in ("java.log", "java.toast"):
        message = str(args[0] if args else "")
        state.logs.append(message)
        logger.debug("Legado JS: %s", message)
        return None
    if kind == "source.putVariable":
        key = args[0] if args else None
        value = _jsonable(args[1] if len(args) > 1 else None)
        if key is None and isinstance(value, Mapping):
            state.source_variables.update(value)
        elif key is not None:
            state.source_variables[str(key)] = value
        return None
    if kind == "source.replaceVariable":
        value = args[0] if args else {}
        if isinstance(value, Mapping):
            state.source_variables.clear()
            state.source_variables.update(
                {str(key): _jsonable(item) for key, item in value.items()}
            )
        return None
    if kind == "source.put":
        key = str(args[0] if args else "")
        value = _jsonable(args[1] if len(args) > 1 else None)
        if key:
            state.source_info[key] = value
        return value
    if kind == "source.putLoginHeader":
        state.source_info["loginHeader"] = str(args[0] if args else "")
        return None
    if kind == "source.putLoginInfo":
        value = _jsonable(args[0] if args else {})
        state.source_info["loginInfo"] = value if isinstance(value, dict) else {}
        return None
    if kind == "source.removeLoginHeader":
        state.source_info["loginHeader"] = ""
        return None
    if kind == "source.removeLoginInfo":
        state.source_info["loginInfo"] = {}
        return None
    if kind == "java.urlEncode":
        text = "" if not args or args[0] is None else str(args[0])
        raw_charset = str(args[1] if len(args) > 1 and args[1] else "UTF-8").strip()
        charset = "utf-8" if raw_charset.lower() == "utf8" else raw_charset
        try:
            return urllib.parse.quote_plus(text, encoding=charset)
        except LookupError as exc:
            raise ChannelError(f"不支持的字符集：{raw_charset}", "js_error", "legado") from exc
    if kind == "java.urlDecode":
        text = "" if not args or args[0] is None else str(args[0])
        raw_charset = str(args[1] if len(args) > 1 and args[1] else "UTF-8").strip()
        charset = "utf-8" if raw_charset.lower() == "utf8" else raw_charset
        try:
            return urllib.parse.unquote_plus(text, encoding=charset, errors="replace")
        except LookupError as exc:
            raise ChannelError(f"不支持的字符集：{raw_charset}", "js_error", "legado") from exc
    if kind == "java.fromHtml":
        text = "" if not args or args[0] is None else str(args[0])
        return html_lib.unescape(text)
    if kind == "book.putVariable":
        key = args[0] if args else None
        value = _jsonable(args[1] if len(args) > 1 else None)
        if key is None and isinstance(value, Mapping):
            state.book_variables.update(value)
        elif key is not None:
            state.book_variables[str(key)] = value
        return None
    if kind.startswith("jsoup."):
        return _rpc_jsoup(kind, args, state)
    if kind == "java.t2s":
        return _zh_convert(args[0] if args else "", "zh-cn")
    if kind == "java.s2t":
        return _zh_convert(args[0] if args else "", "zh-tw")
    if kind == "java.inflate":
        raw = bytes(int(item) & 0xFF for item in (args[0] or []))
        for window_bits in (-15, 15, 31):
            try:
                return _signed_byte_list(list(zlib.decompress(raw, window_bits)))
            except zlib.error:
                continue
        raise ChannelError("Inflater 解压失败", "js_error", "legado")
    if kind == "java.parseUrl":
        text = str(args[0] if args else "")
        base = str(args[1]) if len(args) > 1 and args[1] is not None else ""
        absolute = urllib.parse.urljoin(base, text) if base else text
        parts = urllib.parse.urlsplit(absolute)
        try:
            port = parts.port
        except ValueError:
            port = None
        hostname = parts.hostname or ""
        if parts.port is not None and hostname:
            host = f"{hostname}:{parts.port}"
        else:
            host = hostname
        return {
            "href": urllib.parse.urlunsplit(parts),
            "protocol": parts.scheme,
            "host": host,
            "hostname": hostname,
            "port": port if port is not None else -1,
            "pathname": parts.path or ("/" if parts.scheme in ("http", "https") else ""),
            "search": f"?{parts.query}" if parts.query else "",
            "hash": f"#{parts.fragment}" if parts.fragment else "",
            "authority": parts.netloc,
            "query": parts.query or None,
            "ref": parts.fragment or None,
            "file": (parts.path or "") + (f"?{parts.query}" if parts.query else ""),
        }
    if kind == "cookie.get":
        url = str(args[0] if args else "")
        callback = getattr(state, "cookie_get", None)
        if callable(callback):
            value = str(callback(url) or "")
        else:
            value = ""
        if not value:
            value = str(state.cookies.get(url, ""))
        state.cookies[url] = value
        return value
    if kind == "cookie.set":
        url = str(args[0] if args else "")
        value = str(args[1] if len(args) > 1 else "")
        state.cookies[url] = value
        callback = getattr(state, "cookie_sink", None)
        if callable(callback):
            callback(url, value)
        return None
    if kind == "cookie.remove":
        url = str(args[0] if args else "")
        state.cookies.pop(url, None)
        callback = getattr(state, "cookie_remove", None)
        if callable(callback):
            callback(url)
        return None
    if kind == "cookie.replace":
        url = str(args[0] if args else "")
        value = str(args[1] if len(args) > 1 else "")
        replacer = getattr(state, "cookie_replace", None)
        remover = getattr(state, "cookie_remove", None)
        sink = getattr(state, "cookie_sink", None)
        if callable(replacer):
            replacer(url, value)
        else:
            if callable(remover):
                remover(url)
            if callable(sink):
                sink(url, value)
        state.cookies[url] = value
        return None
    if kind == "cache.put":
        key = str(args[0]) if args else ""
        value = _jsonable(args[1] if len(args) > 1 else None)
        state.cache[key] = value
        raw_save_time = args[2] if len(args) > 2 else None
        try:
            save_time = float(raw_save_time) if raw_save_time is not None else 0.0
        except (TypeError, ValueError):
            save_time = 0.0
        if save_time > 0:
            state.cache_expiry[key] = time.time() + save_time
        else:
            state.cache_expiry.pop(key, None)
        return None
    if kind == "cache.remove":
        key = str(args[0]) if args else ""
        state.cache.pop(key, None)
        state.cache_expiry.pop(key, None)
        return None
    if kind == "codec.base64Encode":
        raw = bytes.fromhex(str(args[0] if args else ""))
        return base64.b64encode(raw).decode("ascii")
    if kind == "codec.base64Decode":
        return _decode_base64(args[0] if args else "").hex()
    if kind == "crypto.hash":
        algorithm = str(args[0] if args else "md5").lower()
        raw = bytes.fromhex(str(args[1] if len(args) > 1 else ""))
        if algorithm not in ("md5", "sha1", "sha256", "sha512"):
            raise ChannelError(f"不支持的哈希算法：{algorithm}", "js_error", "legado")
        return hashlib.new(algorithm, raw).hexdigest()
    raise ChannelError(f"Legado JS 调用了不支持的宿主接口：{kind}", "js_error", "legado")


# ---------------------------------------------------------------------------
# V8 prelude and replay loop
# ---------------------------------------------------------------------------

_PRELUDE = r"""
(function () {
  var __seed = __SEED__;
  // Rhino's Java-flavoured String.replaceAll accepted a non-global RegExp and
  // replaced every match.  V8 throws for that legacy call shape; restore the
  // old behaviour while leaving standard calls untouched.
  (function () {
    var nativeReplaceAll = String.prototype.replaceAll;
    if (typeof nativeReplaceAll !== "function") { return; }
    Object.defineProperty(String.prototype, "replaceAll", {
      value: function (search, replacement) {
        if (search instanceof RegExp && !search.global) {
          var flags = search.flags.indexOf("g") >= 0 ? search.flags : search.flags + "g";
          return String(this).replace(new RegExp(search.source, flags), replacement);
        }
        return nativeReplaceAll.call(String(this), search, replacement);
      },
      writable: true, configurable: true
    });
  })();
  // A rule script is replayed once per host RPC.  Freeze wall-clock time and
  // pseudo randomness for the whole evaluation so signed requests, nonces and
  // hashes stay identical across replay rounds.
  var __frozenNow = Number(__seed.nowMs) || 0;
  if (typeof Date === "function") {
    var __RealDate = Date;
    function __FrozenDate(...args) {
      if (new.target) {
        return args.length === 0 ? new __RealDate(__frozenNow) : new __RealDate(...args);
      }
      return new __RealDate(__frozenNow).toString();
    }
    Object.setPrototypeOf(__FrozenDate, __RealDate);
    __FrozenDate.prototype = __RealDate.prototype;
    __FrozenDate.now = function () { return __frozenNow; };
    globalThis.Date = __FrozenDate;
  }
  var __randomState = (Number(__seed.randomSeed) || 1) >>> 0;
  Math.random = function () {
    __randomState = (1664525 * __randomState + 1013904223) >>> 0;
    return __randomState / 4294967296;
  };
  var __clone = function (v) {
    if (v === undefined) { return undefined; }
    return JSON.parse(JSON.stringify(v));
  };
  var __rpcIndex = 0;
  var __rpcLog = __seed.rpcLog || [];
  function __rpc(kind, args) {
    if (__rpcIndex < __rpcLog.length) {
      var __entry = __rpcLog[__rpcIndex];
      __rpcIndex += 1;
      if (!__entry || __entry.kind !== kind ||
          JSON.stringify(__entry.args) !== JSON.stringify(args)) {
        throw new Error("Legado JS 重放请求不一致: " + kind + " / " +
          (__entry ? __entry.kind : "missing") + " / " +
          String(__rpcIndex - 1));
      }
      return __clone(__entry.result);
    }
    var __payload = JSON.stringify({kind: kind, args: args});
    globalThis.__minireader_rpc_pending = __payload;
    throw new Error("__MINIREADER_LEGADO_RPC__" + __payload);
  }
  globalThis.__minireader_rpc_pending = null;

  function __utf8Bytes(text) {
    var out = [];
    var str = String(text);
    for (var i = 0; i < str.length; i++) {
      var code = str.charCodeAt(i);
      if (code >= 0xD800 && code <= 0xDBFF && i + 1 < str.length) {
        var low = str.charCodeAt(i + 1);
        if (low >= 0xDC00 && low <= 0xDFFF) {
          code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00);
          i++;
        }
      }
      if (code < 0x80) { out.push(code); }
      else if (code < 0x800) {
        out.push(0xC0 | (code >> 6), 0x80 | (code & 0x3F));
      } else if (code < 0x10000) {
        out.push(0xE0 | (code >> 12), 0x80 | ((code >> 6) & 0x3F), 0x80 | (code & 0x3F));
      } else {
        out.push(0xF0 | (code >> 18), 0x80 | ((code >> 12) & 0x3F),
                 0x80 | ((code >> 6) & 0x3F), 0x80 | (code & 0x3F));
      }
    }
    return out;
  }
  function __utf8Decode(bytes) {
    var out = "";
    var i = 0;
    while (i < bytes.length) {
      var b = bytes[i++];
      var cp;
      if (b < 0x80) { cp = b; }
      else if (b >= 0xC0 && b < 0xE0 && i < bytes.length) {
        cp = ((b & 0x1F) << 6) | (bytes[i++] & 0x3F);
      } else if (b >= 0xE0 && b < 0xF0 && i + 1 < bytes.length) {
        cp = ((b & 0x0F) << 12) | ((bytes[i++] & 0x3F) << 6) | (bytes[i++] & 0x3F);
      } else if (b >= 0xF0 && b < 0xF8 && i + 2 < bytes.length) {
        cp = ((b & 0x07) << 18) | ((bytes[i++] & 0x3F) << 12) |
             ((bytes[i++] & 0x3F) << 6) | (bytes[i++] & 0x3F);
      } else { cp = 0xFFFD; }
      if (cp > 0xFFFF) {
        cp -= 0x10000;
        out += String.fromCharCode(0xD800 + (cp >> 10), 0xDC00 + (cp & 0x3FF));
      } else { out += String.fromCharCode(cp); }
    }
    return out;
  }
  function __bytesToHex(bytes) {
    var out = "";
    for (var i = 0; i < bytes.length; i++) {
      var h = (bytes[i] & 255).toString(16);
      out += h.length === 1 ? "0" + h : h;
    }
    return out;
  }
  function __hexToBytes(hex) {
    var clean = String(hex || "").replace(/[^0-9a-fA-F]/g, "");
    var out = [];
    for (var i = 0; i + 1 < clean.length; i += 2) {
      out.push(parseInt(clean.substr(i, 2), 16));
    }
    return out;
  }
  function __toBytes(value) {
    if (value && Object.prototype.hasOwnProperty.call(value, "__bytes")) {
      return Array.prototype.slice.call(value.__bytes);
    }
    return __utf8Bytes(String(value));
  }
  function __wordArray(bytes) {
    var arr = Array.prototype.slice.call(bytes || []);
    var wa = {
      __bytes: arr,
      sigBytes: arr.length,
      words: [],
      toString: function (encoder) {
        return (encoder || CryptoJS.enc.Hex).stringify(this);
      },
      concat: function (other) {
        var b = __toBytes(other);
        return __wordArray(arr.concat(b));
      },
      clone: function () { return __wordArray(arr); }
    };
    for (var i = 0; i < arr.length; i++) {
      wa.words[i >>> 2] = (wa.words[i >>> 2] || 0) | (arr[i] << (24 - (i % 4) * 8));
    }
    return wa;
  }
  var CryptoJS = {
    enc: {
      Hex: {
        parse: function (s) { return __wordArray(__hexToBytes(s)); },
        stringify: function (w) { return __bytesToHex(__toBytes(w)); }
      },
      Utf8: {
        parse: function (s) { return __wordArray(__utf8Bytes(s)); },
        stringify: function (w) { return __utf8Decode(__toBytes(w)); }
      },
      Latin1: {
        parse: function (s) {
          var out = [];
          for (var i = 0; i < String(s).length; i++) { out.push(String(s).charCodeAt(i) & 255); }
          return __wordArray(out);
        },
        stringify: function (w) {
          var b = __toBytes(w), out = "";
          for (var i = 0; i < b.length; i++) { out += String.fromCharCode(b[i]); }
          return out;
        }
      },
      Base64: {
        parse: function (s) {
          return __wordArray(__hexToBytes(__rpc("codec.base64Decode", [String(s)])));
        },
        stringify: function (w) {
          return __rpc("codec.base64Encode", [__bytesToHex(__toBytes(w))]);
        }
      }
    }
  };
  function __hash(algo) {
    return function (message) {
      var hex = __rpc("crypto.hash", [algo, __bytesToHex(__toBytes(message))]);
      return __wordArray(__hexToBytes(hex));
    };
  }
  CryptoJS.MD5 = __hash("md5");
  CryptoJS.SHA1 = __hash("sha1");
  CryptoJS.SHA256 = __hash("sha256");
  CryptoJS.SHA512 = __hash("sha512");
  globalThis.CryptoJS = CryptoJS;

  var __vars = __seed.vars || {};
  for (var __k in __vars) {
    if (Object.prototype.hasOwnProperty.call(__vars, __k)) {
      globalThis[__k] = __vars[__k];
    }
  }
  // Legado passes a Java BookChapter bean to chapter rules.  JSON seeding
  // keeps its fields, but older source scripts also call the bean getters.
  if (globalThis.chapter && typeof globalThis.chapter === "object" &&
      !Array.isArray(globalThis.chapter)) {
    var __chapterBean = globalThis.chapter;
    var __chapterValues = {};
    var __boolChapter = function (name) {
      return Boolean(__chapterValues[name]);
    };
    var __chapterBoolNames = ["isVip", "isVolume", "isPay", "isRead"];
    for (var __bi = 0; __bi < __chapterBoolNames.length; __bi++) {
      var __bn = __chapterBoolNames[__bi];
      var __bv = __chapterBean[__bn];
      if (__bv === undefined) {
        __bv = __chapterBean[__bn.replace(/[A-Z]/g, function (c) { return "_" + c.toLowerCase(); })];
      }
      __chapterValues[__bn] = Boolean(__bv);
    }
    var __chapterFns = {
      isVip: function () { return __boolChapter("isVip"); },
      isVolume: function () { return __boolChapter("isVolume"); },
      isPay: function () { return __boolChapter("isPay"); },
      isRead: function () { return __boolChapter("isRead"); },
      getTitle: function () { return String(__chapterBean.title === undefined ? "" : __chapterBean.title); },
      getUrl: function () { return String(__chapterBean.url === undefined ? "" : __chapterBean.url); },
      getIndex: function () { return Number(__chapterBean.index || 0); },
      getBookUrl: function () { return String(__chapterBean.bookUrl === undefined ? "" : __chapterBean.bookUrl); },
      getUpdatedAt: function () { return __chapterBean.updatedAt === undefined ? null : __chapterBean.updatedAt; }
    };
    for (var __cf in __chapterFns) {
      if (Object.prototype.hasOwnProperty.call(__chapterFns, __cf) &&
          typeof __chapterBean[__cf] !== "function") {
        Object.defineProperty(__chapterBean, __cf, {
          value: __chapterFns[__cf], enumerable: false, configurable: true, writable: true
        });
      }
    }
  }
  // Some rules consume ``result`` as a JSON object (``result.data.items``)
  // while helpers they call do ``JSON.parse(result)`` / ``result.startsWith``
  // as if it were the raw response text.  A plain object can behave as both:
  // give it a non-enumerable JSON-string form and forward String methods.
  if (globalThis.result && typeof globalThis.result === "object" &&
      !Array.isArray(globalThis.result) &&
      Object.getPrototypeOf(globalThis.result) === Object.prototype) {
    if (typeof globalThis.result.toString !== "function" ||
        globalThis.result.toString === Object.prototype.toString) {
      Object.defineProperty(globalThis.result, "toString", {
        value: function () { return JSON.stringify(this); },
        enumerable: false, configurable: true
      });
    }
    var __stringMethodNames = ["startsWith", "endsWith", "includes", "indexOf",
      "lastIndexOf", "slice", "substring", "substr", "trim", "trimStart",
      "trimEnd", "toLowerCase", "toUpperCase", "split", "match", "matchAll",
      "replace", "replaceAll", "charAt", "charCodeAt", "padStart", "padEnd",
      "concat", "localeCompare", "normalize"];
    for (var __mi = 0; __mi < __stringMethodNames.length; __mi++) {
      (function (methodName) {
        Object.defineProperty(globalThis.result, methodName, {
          value: function () {
            var text = JSON.stringify(this === undefined ? {} : this);
            return String.prototype[methodName].apply(String(text), arguments);
          },
          enumerable: false, configurable: true, writable: true
        });
      })(__stringMethodNames[__mi]);
    }
    Object.defineProperty(globalThis.result, "length", {
      get: function () { return JSON.stringify(this).length; },
      enumerable: false, configurable: true
    });
    var __resultMapMethods = {
      get: function (k) {
        var key = String(k);
        if (!Object.prototype.hasOwnProperty.call(this, key)) { return null; }
        return this[key] === undefined ? null : this[key];
      },
      containsKey: function (k) {
        return Object.prototype.hasOwnProperty.call(this, String(k));
      },
      put: function (k, v) {
        this[String(k)] = v;
        return v;
      },
      remove: function (k) {
        var key = String(k);
        if (!Object.prototype.hasOwnProperty.call(this, key)) { return null; }
        var old = this[key] === undefined ? null : this[key];
        delete this[key];
        return old;
      },
      size: function () { return Object.keys(this).length; },
      isEmpty: function () { return Object.keys(this).length === 0; },
      keySet: function () { return Object.keys(this); },
      values: function () {
        var self = this;
        return Object.keys(self).map(function (k) { return self[k]; });
      },
      entrySet: function () {
        var self = this;
        return Object.keys(self).map(function (k) {
          return {
            getKey: function () { return k; },
            getValue: function () { return self[k]; }
          };
        });
      }
    };
    for (var __rmKey in __resultMapMethods) {
      if (Object.prototype.hasOwnProperty.call(__resultMapMethods, __rmKey) &&
          !Object.prototype.hasOwnProperty.call(globalThis.result, __rmKey)) {
        Object.defineProperty(globalThis.result, __rmKey, {
          value: __resultMapMethods[__rmKey],
          enumerable: false, configurable: true, writable: true
        });
      }
    }
  }
  if (__seed.loginInit) {
    globalThis.result = {
      code: function () { return -1; },
      statusCode: function () { return -1; },
      body: function () { return ""; },
      toString: function () { return ""; }
    };
  }
  function __var(name) { return globalThis[name]; }
  function __arg(args, idx) { return idx < args.length ? args[idx] : undefined; }
  function __nullable(value) { return value === undefined ? null : value; }
  function __javaMap(raw) {
    var data = (raw && typeof raw === "object") ? raw : {};
    var api = {};
    for (var key in data) {
      if (Object.prototype.hasOwnProperty.call(data, key)) { api[key] = data[key]; }
    }
    api.get = function (k) {
      k = String(k);
      return Object.prototype.hasOwnProperty.call(data, k) ? data[k] : null;
    };
    api.put = function (k, v) { data[String(k)] = v; return v; };
    api.remove = function (k) {
      k = String(k);
      var old = Object.prototype.hasOwnProperty.call(data, k) ? data[k] : null;
      delete data[k];
      return old;
    };
    api.containsKey = function (k) {
      return Object.prototype.hasOwnProperty.call(data, String(k));
    };
    api.size = function () { return Object.keys(data).length; };
    api.isEmpty = function () { return Object.keys(data).length === 0; };
    api.keySet = function () { return Object.keys(data); };
    api.values = function () {
      return Object.keys(data).map(function (k) { return data[k]; });
    };
    api.entrySet = function () {
      return Object.keys(data).map(function (k) {
        return { getKey: function () { return k; }, getValue: function () { return data[k]; } };
      });
    };
    return api;
  }

  function __legacyResponse(raw) {
    if (!raw || typeof raw !== "object" || !Object.prototype.hasOwnProperty.call(raw, "body")) {
      return raw;
    }
    var bodyText = raw.body == null ? "" : String(raw.body);
    var headerData = raw.headers || {};
    var statusCode = Number(raw.status || raw.status_code || 0);
    function headerValues(name) {
      var wanted = String(name == null ? "" : name).toLowerCase();
      for (var k in headerData) {
        if (Object.prototype.hasOwnProperty.call(headerData, k) && k.toLowerCase() === wanted) {
          var value = headerData[k];
          if (value == null) { return []; }
          return Array.isArray(value) ? value.map(String) : [String(value)];
        }
      }
      return [];
    }
    function pickHeader(name) {
      var values = headerValues(name);
      if (!values.length) { return null; }
      return values.length === 1 ? values[0] : values.join(", ");
    }
    return {
      body: function () { return bodyText; },
      url: function () { return String(raw.url || raw.final_url || ""); },
      headers: function (name) {
        // Legado's response.headers(name) returns a Java List<String>;
        // sources index it (``headers('Location')[0]``) or join it.
        return name === undefined ? headerData : headerValues(name);
      },
      header: function (name) { return pickHeader(name); },
      statusCode: function () { return statusCode; },
      status: function () { return statusCode; },
      toString: function () { return bodyText; },
      valueOf: function () { return bodyText; },
      toJSON: function () { return bodyText; }
    };
  }
  function __legacyConnectResponse(raw, target) {
    // Legado's java.connect(url) exposes an OkHttp call chain to legacy
    // sources (raw().request().url(), raw().body().string(), ...).  The RPC
    // performs the request eagerly and hands back its body; keep the small
    // set of chained accessors that real rule scripts use while remaining
    // string-coercible for callers that only want the response text.
    var bodyText = raw === undefined || raw === null ? "" : String(raw);
    var request = {
      url: function () { return target; },
      toString: function () { return target; }
    };
    var rawBody = {
      request: function () { return request; },
      body: function () { return rawBody; },
      string: function () { return bodyText; },
      bytes: function () { return __rpc("java.strToBytes", [bodyText, "UTF-8"]); },
      url: function () { return target; },
      headers: function () { return {}; },
      header: function () { return null; },
      toString: function () { return bodyText; },
      valueOf: function () { return bodyText; }
    };
    return {
      raw: function () { return rawBody; },
      string: function () { return bodyText; },
      body: function () { return rawBody; },
      toString: function () { return bodyText; },
      valueOf: function () { return bodyText; },
      toJSON: function () { return bodyText; }
    };
  }

  globalThis.java = {
    ajax: function (url) { return __rpc("http.ajax", [String(url)]); },
    ajaxAll: function (urls) {
      if (!urls || typeof urls.length !== "number") { return []; }
      var out = [];
      for (var i = 0; i < urls.length; i++) { out.push(java.ajax(urls[i])); }
      return out;
    },
    connect: function (url, headers) {
      var target = String(url);
      var args = arguments.length >= 2 ? [target, __nullable(headers)] : [target];
      return __legacyConnectResponse(__rpc("http.connect", args), target);
    },
    get: function (first, headers) {
      if (arguments.length >= 2) {
        return __legacyResponse(__rpc("http.get", [String(first), __nullable(headers)]));
      }
      var key = String(first);
      if (/^https?:\/\//i.test(key)) {
        return __legacyResponse(__rpc("http.get", [key, null]));
      }
      if (!Object.prototype.hasOwnProperty.call(__seed.javaVars, key)) { return null; }
      return __clone(__seed.javaVars[key]);
    },
    post: function (url, body, headers) {
      return __legacyResponse(
        __rpc("http.post", [String(url), __nullable(body), __nullable(headers)])
      );
    },
    getString: function (rule, content, isUrl) {
      var c = content;
      var u = isUrl;
      if (typeof c === "boolean" && u === undefined) { u = c; c = undefined; }
      return __rpc("java.getString", [
        String(rule), __nullable(c === undefined ? globalThis.result : c), Boolean(u)
      ]);
    },
    getStringList: function (rule, content, isUrl) {
      var c = content;
      var u = isUrl;
      if (typeof c === "boolean" && u === undefined) { u = c; c = undefined; }
      return __javaList(__rpc("java.getStringList", [
        String(rule), __nullable(c === undefined ? globalThis.result : c), Boolean(u)
      ]));
    },
    setContent: function (content) {
      globalThis.__legado_dom_content = content === undefined || content === null ? "" : String(content);
    },
    getElements: function (rule) {
      var content = globalThis.__legado_dom_content !== undefined
        ? globalThis.__legado_dom_content : globalThis.result;
      return __javaList(__rpc("java.getElements", [String(rule), __nullable(content)]), true);
    },
    getElement: function (rule) {
      // Legado's Jsoup bridge exposes ``java.getElement`` as an Elements
      // collection: sources call ``.length``, ``.select(...)``, ``.first()``
      // and ``.text()`` on the returned value (for a single hit ``.text()``
      // behaves like the first element).  It is not an Element-only helper.
      var content = globalThis.__legado_dom_content !== undefined
        ? globalThis.__legado_dom_content : globalThis.result;
      var all = __rpc("java.getElements", [String(rule), __nullable(content)]);
      return __jsoup(__rpc("jsoup.parse_many", [all || []]));
    },
    md5Encode: function (s) { return new __JavaString(__rpc("java.md5Encode", [String(s)])); },
    md5Encode16: function (s) { return new __JavaString(__rpc("java.md5Encode16", [String(s)])); },
    base64Encode: function (s) { return __rpc("java.base64Encode", [s]); },
    base64Decode: function (s) { return __rpc("java.base64Decode", [String(s)]); },
    base64DecodeToByteArray: function (s) {
      return __rpc("java.base64DecodeToByteArray", [String(s)]);
    },
    tripleDESEncodeBase64Str: function (data, key, mode, padding, iv) {
      return __rpc("java.tripleDESEncodeBase64Str", [
        String(data), __nullable(key), __nullable(mode), __nullable(padding), __nullable(iv)
      ]);
    },
    toNumChapter: function (title) {
      var s = String(title == null ? "" : title);
      var m = s.match(/(?:第)?\s*([0-9]+|[零〇一二两三四五六七八九十百千万]+)\s*[章節节回卷]/);
      if (!m) { m = s.match(/[0-9]+/); if (!m) { return null; } return parseInt(m[0], 10); }
      if (/^[0-9]+$/.test(m[1])) { return parseInt(m[1], 10); }
      var d = {"零":0,"〇":0,"一":1,"二":2,"两":2,"三":3,"四":4,"五":5,"六":6,"七":7,"八":8,"九":9};
      var u = {"十":10,"百":100,"千":1000,"万":10000}, total = 0, section = 0, num = 0;
      for (var i = 0; i < m[1].length; i++) {
        var ch = m[1].charAt(i);
        if (Object.prototype.hasOwnProperty.call(d, ch)) { num = d[ch]; }
        else if (u[ch] === 10000) { section = (section + num) * 10000; total += section; section = 0; num = 0; }
        else if (u[ch]) { section += (num || 1) * u[ch]; num = 0; }
      }
      return total + section + num;
    },
    aesBase64DecodeToString: function (data, key, transformation, iv) {
      return __rpc("java.aesBase64DecodeToString", [
        String(data), __nullable(key), __nullable(transformation), __nullable(iv)
      ]);
    },
    aesBase64DecodeToByteArray: function (data, key, transformation, iv) {
      return __rpc("java.aesBase64DecodeToByteArray", [
        String(data), __nullable(key), __nullable(transformation), __nullable(iv)
      ]);
    },
    hexDecodeToByteArray: function (s) {
      return __rpc("java.hexDecodeToByteArray", [String(s)]);
    },
    strToBytes: function (s, charset) {
      return __rpc("java.strToBytes", [String(s), charset == null ? null : String(charset)]);
    },
    bytesToStr: function (bytes, charset) {
      return __rpc("java.bytesToStr", [bytes, charset == null ? null : String(charset)]);
    },
    createSymmetricCrypto: function (transformation, key, iv) {
      var kind = String(transformation);
      function call(op, data) {
        return __rpc("crypto.symmetric", [op, kind, __nullable(key), __nullable(iv), data]);
      }
      return {
        encrypt: function (data) { return call("encrypt", data); },
        encryptBase64: function (data) { return call("encryptBase64", data); },
        encryptHex: function (data) { return call("encryptHex", data); },
        decrypt: function (data) { return call("decrypt", data); },
        decryptStr: function (data) { return call("decryptStr", data); }
      };
    },
    createAsymmetricCrypto: function (transformation) {
      var api = { _kind: String(transformation), _key: null };
      function call(op, data) {
        return __rpc("crypto.rsa", [op, api._kind, __nullable(api._key), data]);
      }
      api.setPublicKey = function (key) { api._key = key; return api; };
      api.setPrivateKey = function (key) { api._key = key; return api; };
      api.encrypt = function (data) { return call("encrypt", data); };
      api.encryptBase64 = function (data) { return call("encryptBase64", data); };
      api.decrypt = function (data) { return call("decrypt", data); };
      api.decryptStr = function (data) { return call("decryptStr", data); };
      return api;
    },
    hexDecodeToString: function (s) { return __rpc("java.hexDecodeToString", [String(s)]); },
    encodeURI: function (s) { return encodeURI(String(s)); },
    timeFormat: function (ts) { return __rpc("java.timeFormat", [ts]); },
    timeFormatUTC: function (ts, format, sh) {
      return __rpc("java.timeFormatUTC", [
        ts,
        format === undefined || format === null ? "yyyy-MM-dd HH:mm:ss" : String(format),
        sh === undefined ? 0 : sh
      ]);
    },
    put: function (k, v) { return __rpc("java.put", [String(k), __nullable(v)]); },
    log: function (msg) { return __rpc("java.log", [String(msg)]); },
    toast: function (msg) { return __rpc("java.toast", [String(msg)]); },
    longToast: function (msg) { return __rpc("java.toast", [String(msg)]); },
    openUrl: function (url) { return __rpc("java.openUrl", [String(url == null ? "" : url)]); },
    readTxtFile: function (path) {
      var raw = path == null ? "" : String(path).trim();
      if (!raw || raw.indexOf("\0") >= 0 || /^(\/|[a-zA-Z]:[\\/])/.test(raw)) { return ""; }
      var parts = raw.replace(/\\/g, "/").split("/").filter(function (p) { return p && p !== "."; });
      if (!parts.length || parts.indexOf("..") >= 0) { return ""; }
      var norm = parts.join("/");
      if (Object.prototype.hasOwnProperty.call(__mrFiles, norm)) { return String(__mrFiles[norm]); }
      var cacheNorm = "cache/" + norm;
      if (Object.prototype.hasOwnProperty.call(__mrFiles, cacheNorm)) { return String(__mrFiles[cacheNorm]); }
      return __rpc("java.readTxtFile", [raw]);
    },
    downloadFile: function (a, b) {
      if (arguments.length >= 2) {
        var content = a == null ? "" : String(a);
        var url = b == null ? "" : String(b);
        var key = __rpc("java.downloadFile", [content, url]);
        if (key) { __mrFiles[String(key)] = content; }
        return key;
      }
      return __rpc("java.downloadFile", [a == null ? "" : String(a)]);
    },
    t2s: function (s) { return __rpc("java.t2s", [String(s == null ? "" : s)]); },
    s2t: function (s) { return __rpc("java.s2t", [String(s == null ? "" : s)]); },
    androidId: function () { return "minireader000000"; },
    randomUUID: function () { return __rpc("java.randomUUID", []); },
    randomString: function (n) {
      var alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
      var count = Math.max(0, Number(n) || 0);
      var out = "";
      for (var i = 0; i < count; i++) {
        out += alphabet.charAt(Math.floor(Math.random() * alphabet.length));
      }
      return out;
    },
    digestHex: function (message, algorithm) {
      return new __JavaString(__rpc("java.digestHex", [String(message), String(algorithm || "MD5")]));
    },
    HMacBase64: function (message, algorithm, key) {
      return new __JavaString(__rpc("java.hmacBase64", [
        String(message), String(algorithm || "HmacSHA256"), String(key || "")
      ]));
    },
    HMacHex: function (message, algorithm, key) {
      return new __JavaString(__rpc("java.hmacHex", [
        String(message), String(algorithm || "HmacSHA256"), String(key || "")
      ]));
    },
    getWebViewUA: function () {
      return "Mozilla/5.0 (Linux; Android 13; Pixel 6) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36";
    },
    getUserAgent: function () {
      return this.getWebViewUA();
    },
    getStrResponse: function () { return ""; },
    refreshExplore: function () { return null; },
    startBrowser: function () { return null; },
    startBrowserAwait: function () { return ""; },
  webView: function (view, url, js) {
    var target = (typeof url === "string" && url) ? url : (typeof view === "string" ? view : "");
    if (!target) { return ""; }
    return __rpc("http.webView", [String(target)]);
  },
    getCookie: function (url, key) {
      return globalThis.cookie.getCookie(url, key);
    },
    head: function (url, headers) {
      return __legacyResponse(
        __rpc("http.head", [String(url), __nullable(headers)])
      );
    },
    splitNotBlank: function (value) {
      if (value === undefined || value === null) { return []; }
      var text = String(value);
      if (!text.trim()) { return []; }
      var seps = Array.prototype.slice.call(arguments, 1).filter(function (s) {
        return s !== undefined && s !== null && String(s) !== "";
      });
      var parts = [text];
      if (!seps.length) {
        parts = text.split(/\s+/);
      } else {
        for (var si = 0; si < seps.length; si++) {
          var sep = String(seps[si]);
          var nextParts = [];
          var pattern = null;
          try { pattern = new RegExp(sep); } catch (e) { pattern = null; }
          for (var pi = 0; pi < parts.length; pi++) {
            var chunks = pattern ? parts[pi].split(pattern) : parts[pi].split(sep);
            for (var ci = 0; ci < chunks.length; ci++) { nextParts.push(chunks[ci]); }
          }
          parts = nextParts;
        }
      }
      var out = [];
      for (var oi = 0; oi < parts.length; oi++) {
        var trimmed = parts[oi].trim();
        if (trimmed) { out.push(trimmed); }
      }
      return out;
    },
    fromHtml: function (html) {
      return __rpc("java.fromHtml", [html === undefined || html === null ? "" : String(html)]);
    },
    toURL: function (str, base) {
      return new __JavaURL(str, base);
    },
    copyText: function () { return null; },
    getVerificationCode: function () { return null; }
  };
  // Legado book sources use both ``java.xxx`` and the unprefixed helper names.
  globalThis.md5Encode = java.md5Encode;
  globalThis.md5Encode16 = java.md5Encode16;
  globalThis.base64Encode = java.base64Encode;
  globalThis.base64Decode = java.base64Decode;
  globalThis.hexDecodeToString = java.hexDecodeToString;
  globalThis.timeFormat = java.timeFormat;
  globalThis.timeFormatUTC = java.timeFormatUTC;
  globalThis.getString = java.getString;
  globalThis.getStringList = java.getStringList;
  globalThis.getElements = java.getElements;

  var __jsoupSingles = {};
  var __jsoupMeta = {};
  function __jsoupDescribe(handles) {
    var missing = [];
    for (var i = 0; i < handles.length; i++) {
      var key = String(handles[i]);
      if (!Object.prototype.hasOwnProperty.call(__jsoupMeta, key)) { missing.push(key); }
    }
    if (!missing.length) { return; }
    var described = __rpc("jsoup.describe_many", [missing]) || [];
    for (var j = 0; j < missing.length; j++) {
      __jsoupMeta[missing[j]] = described[j] || {
        attrs: {}, text: "", ownText: "", html: "", outer: "", data: ""
      };
    }
  }
  function __jsoupMetaOf(handle) {
    var key = String(handle);
    if (!Object.prototype.hasOwnProperty.call(__jsoupMeta, key)) {
      __jsoupDescribe([key]);
    }
    return __jsoupMeta[key] || {
      attrs: {}, text: "", ownText: "", html: "", outer: "", data: ""
    };
  }
  function __jsoup(handles) {
    var list = handles || [];
    if (list.length === 1 && __jsoupSingles[String(list[0])]) {
      return __jsoupSingles[String(list[0])];
    }
    __jsoupDescribe(list);
    function __firstMeta() { return list.length ? __jsoupMetaOf(list[0]) : null; }
    function __attrOf(meta, name) {
      if (!meta) { return ""; }
      var key = String(name === undefined ? "" : name);
      return Object.prototype.hasOwnProperty.call(meta.attrs || {}, key)
        ? String(meta.attrs[key]) : "";
    }
    function __textsOf(kind) {
      var pieces = [];
      for (var i = 0; i < list.length; i++) {
        var meta = __jsoupMetaOf(list[i]);
        var value = kind === "ownText" ? meta.ownText : meta.text;
        if (value) { pieces.push(String(value)); }
      }
      return pieces.join(" ");
    }
    var api = {
      length: list.length,
      select: function (css) {
        return __jsoup(__rpc("jsoup.select", [list, String(css)]));
      },
      getElementsByTag: function (tag) {
        return __jsoup(__rpc("jsoup.select", [list, String(tag)]));
      },
      getElementsByClass: function (cls) {
        return __jsoup(__rpc("jsoup.select", [list, "." + String(cls).split(/\s+/).join(".")]));
      },
      getElementsByAttribute: function (name) {
        return __jsoup(__rpc("jsoup.select", [list, "[" + String(name) + "]"]));
      },
      getElementsByAttributeValue: function (name, value) {
        return __jsoup(__rpc("jsoup.select", [
          list, "[" + String(name) + "=\"" + String(value).replace(/"/g, "\\\"") + "\"]"
        ]));
      },
      not: function (css) {
        var rejected = __rpc("jsoup.select", [list, String(css)]) || [];
        return __jsoup(list.filter(function (handle) {
          return rejected.indexOf(handle) < 0;
        }));
      },
      getAllElements: function () {
        return __jsoup(__rpc("jsoup.all", [list])).toArray();
      },
      attr: function (name) {
        return __attrOf(__firstMeta(), name);
      },
      text: function () { return __textsOf("text"); },
      ownText: function () { return __textsOf("ownText"); },
      html: function () {
        var meta = __firstMeta();
        return meta ? String(meta.html || "") : "";
      },
      outerHtml: function () {
        var meta = __firstMeta();
        return meta ? String(meta.outer || "") : "";
      },
      data: function (name) {
        var meta = __firstMeta();
        if (!meta) { return ""; }
        if (name !== undefined && name !== null) {
          return __attrOf(meta, "data-" + String(name));
        }
        return String(meta.data || "");
      },
      remove: function () {
        __rpc("jsoup.remove", [list]);
        // The document changed; previously described element data is stale.
        for (var key in __jsoupMeta) {
          if (Object.prototype.hasOwnProperty.call(__jsoupMeta, key)) { delete __jsoupMeta[key]; }
        }
        return null;
      },
      toString: function () { return __rpc("jsoup.outer", [list]); },
      includes: function (search, fromIndex) {
        return __rpc("jsoup.outer", [list]).indexOf(String(search), Number(fromIndex) || 0) >= 0;
      },
      indexOf: function (search, fromIndex) {
        return __rpc("jsoup.outer", [list]).indexOf(String(search), Number(fromIndex) || 0);
      },
      startsWith: function (search) {
        return __rpc("jsoup.outer", [list]).indexOf(String(search)) === 0;
      },
      endsWith: function (search) {
        var text = __rpc("jsoup.outer", [list]);
        var suffix = String(search);
        return text.length >= suffix.length && text.slice(text.length - suffix.length) === suffix;
      },
      trim: function () { return __rpc("jsoup.outer", [list]).trim(); },
      replace: function (search, replacement) {
        return __rpc("jsoup.outer", [list]).replace(search, replacement);
      },
      slice: function (start, end) {
        var text = __rpc("jsoup.outer", [list]);
        return end === undefined ? text.slice(Number(start)) : text.slice(Number(start), Number(end));
      },
      substring: function (start, end) {
        var text = __rpc("jsoup.outer", [list]);
        return end === undefined ? text.substring(Number(start)) : text.substring(Number(start), Number(end));
      },
      hasAttr: function (name) {
        var meta = __firstMeta();
        return !!meta && Object.prototype.hasOwnProperty.call(meta.attrs || {}, String(name));
      },
      hasClass: function (name) {
        var meta = __firstMeta();
        return !!meta && __attrOf(meta, "class").split(/\s+/).indexOf(String(name)) >= 0;
      },
      eachText: function () { return __rpc("jsoup.eachText", [list]); },
      val: function () { return __attrOf(__firstMeta(), "value"); },
      size: function () { return list.length; },
      isEmpty: function () { return list.length === 0; },
      get: function (i) {
        var idx = Number(i);
        return idx >= 0 && idx < list.length ? __jsoup([list[idx]]) : null;
      },
      first: function () { return list.length ? __jsoup([list[0]]) : null; },
      last: function () { return list.length ? __jsoup([list[list.length - 1]]) : null; },
      selectFirst: function (css) {
        var matched = __jsoup(__rpc("jsoup.select", [list, String(css)]));
        return matched.length ? matched.first() : null;
      },
      attributes: function () {
        var meta = __firstMeta();
        var attrs = meta && meta.attrs ? meta.attrs : {};
        var pairs = [];
        for (var key in attrs) {
          if (Object.prototype.hasOwnProperty.call(attrs, key)) { pairs.push([key, String(attrs[key])]); }
        }
        var out = [];
        for (var i = 0; i < pairs.length; i++) {
          var pair = pairs[i] || [];
          var name = String(pair[0]);
          var value = String(pair[1] === undefined || pair[1] === null ? "" : pair[1]);
          out.push({
            getKey: (function (k) { return function () { return k; }; })(name),
            getValue: (function (v) { return function () { return v; }; })(value),
            toString: (function (k, v) { return function () { return k + "=\"" + v + "\""; }; })(name, value),
            toJSON: (function (k, v) { return function () { return k + "=\"" + v + "\""; }; })(name, value)
          });
        }
        return out;
      },
      nextElementSibling: function () {
        return __jsoup(__rpc("jsoup.nextElementSibling", [list]));
      },
      previousElementSibling: function () {
        return __jsoup(__rpc("jsoup.previousElementSibling", [list]));
      },
      sort: function (comparator) {
        if (typeof comparator === "function") {
          list = list.slice();
          list.sort(function (left, right) {
            return comparator(__jsoup([left]), __jsoup([right]));
          });
        }
        return api;
      },
      toArray: function () {
        var out = [];
        for (var i = 0; i < list.length; i++) { out.push(__jsoup([list[i]])); }
        return out;
      },
      eq: function (i) {
        var idx = Number(i);
        return idx >= 0 && idx < list.length ? __jsoup([list[idx]]) : null;
      },
      filter: function (predicate) {
        var out = [];
        for (var i = 0; i < list.length; i++) {
          var item = __jsoup([list[i]]);
          if (predicate(item, i, api)) { out.push(item); }
        }
        return out;
      },
      forEach: function (action) {
        for (var i = 0; i < list.length; i++) {
          action(__jsoup([list[i]]), i, api);
        }
      },
      map: function (action) {
        var out = [];
        for (var i = 0; i < list.length; i++) {
          out.push(action(__jsoup([list[i]]), i, api));
        }
        return out;
      }
    };
    Object.defineProperty(api, Symbol.iterator, {
      value: function () {
        var position = 0;
        return {
          next: function () {
            if (position < list.length) {
              var value = __jsoup([list[position++]]);
              return { value: value, done: false };
            }
            return { value: undefined, done: true };
          }
        };
      },
      enumerable: false, configurable: true, writable: false
    });
    for (var __index = 0; __index < list.length; __index++) {
      Object.defineProperty(api, __index, {
        enumerable: true,
        get: (function (idx) { return function () { return __jsoup([list[idx]]); }; })(__index)
      });
    }
    Object.defineProperty(api, "__minireader_jsoup", {
      value: list.slice(), enumerable: false, configurable: true, writable: false
    });
    // Element collections contain an enumerable getter per item and their
    // items may point back at the same cached single-element wrapper.  A plain
    // JSON.stringify() therefore reports a circular structure.  Jsoup Elements
    // serialize as their markup; expose handles here and let Python materialize
    // them as HTML after the script returns.
    Object.defineProperty(api, "toJSON", {
      value: function () { return list.length === 1 ? list[0] : list.slice(); },
      enumerable: false, configurable: true, writable: false
    });
    if (list.length === 1) { __jsoupSingles[String(list[0])] = api; }
    // Legacy rules iterate a Jsoup Elements collection with ``for (i in $)``.
    // Rhino only enumerates the indexed elements, while V8 exposes every own
    // property of an object literal.  Keep the helper methods callable but
    // non-enumerable so iteration only yields indices.
    for (var __key in api) {
      if (!/^(0|[1-9]\d*)$/.test(__key)) {
        try { Object.defineProperty(api, __key, {enumerable: false}); } catch (e) {}
      }
    }
    return api;
  }
  var __Jsoup = {
    parse: function (html) { return __jsoup(__rpc("jsoup.parse", [String(html)])); }
  };
  var __HTML_ENTITIES = {
    amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: "\u00a0",
    copy: "\u00a9", reg: "\u00ae", trade: "\u2122", hellip: "\u2026",
    mdash: "\u2014", ndash: "\u2013", ldquo: "\u201c", rdquo: "\u201d",
    lsquo: "\u2018", rsquo: "\u2019", middot: "\u00b7", bull: "\u2022",
    times: "\u00d7", divide: "\u00f7", yen: "\u00a5", euro: "\u20ac",
    pound: "\u00a3", cent: "\u00a2", deg: "\u00b0", plusmn: "\u00b1",
    laquo: "\u00ab", raquo: "\u00bb", sect: "\u00a7", para: "\u00b6",
    micro: "\u00b5", iexcl: "\u00a1", iquest: "\u00bf", szlig: "\u00df",
    frac12: "\u00bd", frac14: "\u00bc", frac34: "\u00be",
    agrave: "\u00e0", aacute: "\u00e1", egrave: "\u00e8", eacute: "\u00e9",
    igrave: "\u00ec", iacute: "\u00ed", ograve: "\u00f2", oacute: "\u00f3",
    ugrave: "\u00f9", uacute: "\u00fa", ntilde: "\u00f1", ccedil: "\u00e7",
    uuml: "\u00fc", ouml: "\u00f6", auml: "\u00e4", Eacute: "\u00c9"
  };
  function __decodeEntities(text) {
    return String(text === undefined || text === null ? "" : text).replace(
      /&(#[xX][0-9a-fA-F]+|#[0-9]+|[a-zA-Z][a-zA-Z0-9]+);/g,
      function (whole, body) {
        if (body.charAt(0) === "#") {
          var hex = body.charAt(1) === "x" || body.charAt(1) === "X";
          var code = parseInt(body.slice(hex ? 2 : 1), hex ? 16 : 10);
          if (!isFinite(code) || code <= 0 || code > 0x10ffff ||
              (code >= 0xd800 && code <= 0xdfff)) { return whole; }
          try { return String.fromCodePoint(code); } catch (e) { return whole; }
        }
        return Object.prototype.hasOwnProperty.call(__HTML_ENTITIES, body)
          ? __HTML_ENTITIES[body] : whole;
      }
    );
  }
  var __Parser = {
    unescapeEntities: function (text, inAttribute) {
      return __decodeEntities(text);
    }
  };
  function __legacyElementClass() {}
  globalThis.org = {
    jsoup: {
      Jsoup: __Jsoup,
      parser: { Parser: __Parser },
      nodes: {
        Document: __legacyElementClass,
        Element: __legacyElementClass,
        Elements: __legacyElementClass,
        Node: __legacyElementClass
      }
    }
  };
  globalThis.Packages = { org: globalThis.org };
  function __javaBytes(list) { return Array.isArray(list) ? list : []; }
  function __JavaString(value) {
    if (!(this instanceof __JavaString)) { return new __JavaString(value); }
    if (Array.isArray(value)) {
      var chars = value;
      var charset = "UTF-8";
      if (arguments.length >= 4 && typeof arguments[1] === "number" && typeof arguments[2] === "number") {
        chars = value.slice(Number(arguments[1]), Number(arguments[1]) + Number(arguments[2]));
        charset = String(arguments[3]);
      } else if (arguments.length > 1) {
        charset = String(arguments[1]);
      }
      this.__text = String(__rpc("java.bytesToStr", [chars, charset]));
    } else {
      this.__text = value === undefined || value === null ? "null" : String(value);
    }
  }
  __JavaString.prototype.toString = function () { return this.__text; };
  __JavaString.prototype.valueOf = function () { return this.__text; };
  __JavaString.prototype.toJSON = function () { return this.__text; };
  __JavaString.prototype.length = function () { return this.__text.length; };
  __JavaString.prototype.isEmpty = function () { return this.__text.length === 0; };
  __JavaString.prototype.trim = function () { return new __JavaString(this.__text.trim()); };
  __JavaString.prototype.toUpperCase = function () { return new __JavaString(this.__text.toUpperCase()); };
  __JavaString.prototype.toLowerCase = function () { return new __JavaString(this.__text.toLowerCase()); };
  __JavaString.prototype.contains = function (s) { return this.__text.indexOf(String(s)) >= 0; };
  __JavaString.prototype.indexOf = function (s) { return this.__text.indexOf(String(s)); };
  __JavaString.prototype.equals = function (s) { return this.__text === String(s); };
  __JavaString.prototype.charAt = function (i) { return this.__text.charAt(Number(i)); };
  __JavaString.prototype.substring = function (a, b) {
    return new __JavaString(b === undefined ? this.__text.substring(Number(a)) : this.__text.substring(Number(a), Number(b)));
  };
  __JavaString.prototype.slice = function (a, b) {
    return b === undefined ? this.__text.slice(Number(a)) : this.__text.slice(Number(a), Number(b));
  };
  __JavaString.prototype.substr = function (a, b) {
    return b === undefined ? this.__text.substr(Number(a)) : this.__text.substr(Number(a), Number(b));
  };
  __JavaString.prototype.split = function (sep, limit) {
    return limit === undefined ? this.__text.split(sep) : this.__text.split(sep, Number(limit));
  };
  __JavaString.prototype.replace = function (a, b) {
    return new __JavaString(this.__text.replace(a, b));
  };
  __JavaString.prototype.replaceAll = function (a, b) {
    return new __JavaString(this.__text.replace(new RegExp(String(a), "g"), String(b)));
  };
  __JavaString.prototype.replaceFirst = function (a, b) {
    return new __JavaString(this.__text.replace(new RegExp(String(a)), String(b)));
  };
  __JavaString.prototype.matches = function (a) {
    return new RegExp("^(?:" + String(a) + ")$").test(this.__text);
  };
  __JavaString.prototype.startsWith = function (a) {
    return this.__text.indexOf(String(a)) === 0;
  };
  __JavaString.prototype.endsWith = function (a) {
    var suffix = String(a);
    return this.__text.slice(this.__text.length - suffix.length) === suffix;
  };
  __JavaString.prototype.getBytes = function (charset) {
    return __rpc("java.strToBytes", [this.__text, String(charset || "UTF-8")]);
  };
  __JavaString.prototype.getBytes_ = __JavaString.prototype.getBytes;
  __JavaString.valueOf = function (value) { return new __JavaString(value); };
  __JavaString.copyValueOf = function (value) { return new __JavaString(value); };
  if (typeof String.prototype.getBytes !== "function") {
    Object.defineProperty(String.prototype, "getBytes", {
      value: function (charset) {
        return __rpc("java.strToBytes", [String(this), String(charset || "UTF-8")]);
      },
      writable: true, configurable: true
    });
  }
  function __javaB64Encoder() {
    return {
      withoutPadding: function () { return this; },
      encodeToString: function (data) {
        return __rpc("java.base64Encode", [__javaBytes(data)]);
      },
      encode: function (data) { return __rpc("java.base64Encode", [__javaBytes(data)]); }
    };
  }
  function __javaB64Decoder() {
    return {
      decode: function (text) {
        var s = text instanceof __JavaString ? text.__text : String(text || "");
        return __javaBytes(__rpc("java.base64DecodeToByteArray", [s]));
      }
    };
  }
  var __JavaBase64 = {
    getEncoder: __javaB64Encoder,
    getUrlEncoder: __javaB64Encoder,
    getMimeEncoder: __javaB64Encoder,
    getDecoder: __javaB64Decoder,
    getUrlDecoder: __javaB64Decoder,
    getMimeDecoder: __javaB64Decoder
  };
  __JavaBase64.__javaClassName = "Base64";
  var __JavaArrays = {
    asList: function () {
      var items = Array.prototype.slice.call(arguments);
      // Rhino resolves Arrays.asList(array) and varargs Arrays.asList(a, b)
      // to the same method.  A single real array is unpacked; a single
      // primitive remains a one-element list.
      if (items.length === 1 && Array.isArray(items[0])) { items = items[0]; }
      return __javaList(items);
    },
    copyOfRange: function (arr, from, to) {
      var a = Array.isArray(arr) ? arr : [];
      var start = Math.max(0, Number(from) || 0);
      var end = to === undefined ? a.length : Number(to);
      var out = [];
      for (var i = start; i < end; i++) { out.push(i < a.length ? a[i] : 0); }
      // Rhino lets Java's ``String(byte[])`` decode a byte slice.  Keep the
      // array a real Array for Cipher/JSON helpers, but give it the Java
      // conversion to text instead of JavaScript's comma-joined numbers.
      Object.defineProperty(out, "toString", {
        value: function () {
          return __rpc("java.bytesToStr", [this.slice(), "UTF-8"]);
        },
        writable: true, configurable: true
      });
      return out;
    },
    copyOf: function (arr, length) {
      var a = Array.isArray(arr) ? arr : [];
      var out = [];
      for (var i = 0; i < Number(length); i++) { out.push(i < a.length ? a[i] : 0); }
      return out;
    },
    fill: function (arr, value) { for (var i = 0; i < arr.length; i++) { arr[i] = value; } return arr; },
    toString: function (arr) { return "[" + (arr || []).join(", ") + "]"; },
    equals: function (a, b) {
      if (!a || !b || a.length !== b.length) { return false; }
      for (var i = 0; i < a.length; i++) { if (a[i] !== b[i]) { return false; } }
      return true;
    }
  };
  __JavaArrays.__javaClassName = "Arrays";
  function __javaDigest(name) {
    var pending = __javaBytes(__rpc("java.strToBytes", ["", "ISO-8859-1"]));
    var digest = {
      update: function (data) {
        var bytes = __javaBytes(data);
        for (var i = 0; i < bytes.length; i++) { pending.push(bytes[i]); }
        return null;
      },
      digest: function (data) {
        var payload = data === undefined ? pending.slice() : __javaBytes(data);
        return __javaBytes(__rpc("java.hashBytes", [String(name), payload]));
      },
      reset: function () { pending = []; return null; },
      getAlgorithm: function () { return String(name); }
    };
    return digest;
  }
  var __JavaMessageDigest = {
    getInstance: function (name) { return __javaDigest(name); }
  };
  __JavaMessageDigest.__javaClassName = "MessageDigest";
  function __JavaSecretKeySpec(key, algorithm) {
    if (!(this instanceof __JavaSecretKeySpec)) { return new __JavaSecretKeySpec(key, algorithm); }
    this.__key = __javaBytes(key);
    this.__algorithm = String(algorithm || "");
  }
  __JavaSecretKeySpec.prototype.getEncoded = function () { return this.__key.slice(); };
  __JavaSecretKeySpec.prototype.getAlgorithm = function () { return this.__algorithm; };
  __JavaSecretKeySpec.__javaClassName = "SecretKeySpec";
  function __JavaIvParameterSpec(iv) {
    if (!(this instanceof __JavaIvParameterSpec)) { return new __JavaIvParameterSpec(iv); }
    this.__iv = __javaBytes(iv);
  }
  __JavaIvParameterSpec.prototype.getIV = function () { return this.__iv.slice(); };
  __JavaIvParameterSpec.__javaClassName = "IvParameterSpec";
  function __javaCipherInstance(transformation) {
    var mode = 0;
    var key = [];
    var iv = [];
    return {
      init: function (opmode, keySpec, ivSpec) {
        mode = Number(opmode);
        if (keySpec instanceof __JavaSecretKeySpec) { key = keySpec.getEncoded(); }
        else if (keySpec && typeof keySpec.getEncoded === "function") { key = keySpec.getEncoded(); }
        else { key = __javaBytes(keySpec); }
        if (ivSpec instanceof __JavaIvParameterSpec) { iv = ivSpec.getIV(); }
        else if (ivSpec && typeof ivSpec.getIV === "function") { iv = ivSpec.getIV(); }
        else if (ivSpec !== undefined && ivSpec !== null) { iv = __javaBytes(ivSpec); }
        return null;
      },
      doFinal: function (data) {
        if (mode !== 1 && mode !== 2) { throw new Error("Cipher not initialized"); }
        return __javaBytes(__rpc("java.cipher", [
          String(transformation), mode, key, iv, __javaBytes(data)
        ]));
      },
      update: function (data) { return null; },
      getIV: function () { return iv.slice(); },
      getBlockSize: function () { return 16; },
      getAlgorithm: function () { return String(transformation).split("/")[0]; }
    };
  }
  var __JavaCipher = {
    ENCRYPT_MODE: 1,
    DECRYPT_MODE: 2,
    getInstance: __javaCipherInstance
  };
  __JavaCipher.__javaClassName = "Cipher";
  function __JavaArrayList(initial) {
    var values = Array.isArray(initial) ? initial : [];
    return __javaList(values);
  }
  function __JavaLinkedList(initial) { return __JavaArrayList(initial); }
  function __JavaHashMap(initial) {
    var store = Object.create(null);
    var map = {};
    function keys() { return Object.keys(store); }
    map.put = function (k, v) { store[String(k)] = v; return v; };
    map.get = function (k) {
      var key = String(k);
      return Object.prototype.hasOwnProperty.call(store, key) ? store[key] : null;
    };
    map.getOrDefault = function (k, fallback) {
      var value = map.get(k);
      return value === null ? fallback : value;
    };
    map.containsKey = function (k) { return Object.prototype.hasOwnProperty.call(store, String(k)); };
    map.containsValue = function (v) { return keys().some(function (k) { return store[k] === v; }); };
    map.remove = function (k) {
      var key = String(k);
      if (!Object.prototype.hasOwnProperty.call(store, key)) { return null; }
      var value = store[key]; delete store[key]; return value;
    };
    map.size = function () { return keys().length; };
    map.isEmpty = function () { return keys().length === 0; };
    map.clear = function () { for (var i = 0, ks = keys(); i < ks.length; i++) { delete store[ks[i]]; } return null; };
    map.putAll = function (other) {
      if (other && typeof other.entrySet === "function") {
        other.entrySet().forEach(function (entry) { map.put(entry.getKey(), entry.getValue()); });
      } else if (other && typeof other === "object") {
        for (var key in other) { if (Object.prototype.hasOwnProperty.call(other, key)) { map.put(key, other[key]); } }
      }
      return null;
    };
    map.keySet = function () { return __javaList(keys()); };
    map.values = function () { return __javaList(keys().map(function (k) { return store[k]; })); };
    map.entrySet = function () {
      return __javaList(keys().map(function (k) {
        return {
          getKey: function () { return k; },
          getValue: function () { return store[k]; },
          setValue: function (v) { store[k] = v; return v; }
        };
      }));
    };
    map.forEach = function (fn) {
      keys().forEach(function (k) { fn(k, store[k]); });
      return null;
    };
    if (initial && typeof initial === "object") { map.putAll(initial); }
    return map;
  }
  function __JavaStringBuilder(initial) {
    if (!(this instanceof __JavaStringBuilder)) { return new __JavaStringBuilder(initial); }
    this.__parts = [];
    if (initial !== undefined && initial !== null) { this.__parts.push(String(initial)); }
  }
  __JavaStringBuilder.prototype.toString = function () { return this.__parts.join(""); };
  __JavaStringBuilder.prototype.valueOf = __JavaStringBuilder.prototype.toString;
  __JavaStringBuilder.prototype.append = function (value) {
    if (Array.isArray(value)) { this.__parts.push(String(value)); }
    else { this.__parts.push(value === null || value === undefined ? "null" : String(value)); }
    return this;
  };
  __JavaStringBuilder.prototype.length = function () { return this.toString().length; };
  __JavaStringBuilder.prototype.charAt = function (i) { return this.toString().charAt(Number(i)); };
  __JavaStringBuilder.prototype.reverse = function () {
    var text = this.toString(); this.__parts = [text.split("").reverse().join("")]; return this;
  };
  __JavaStringBuilder.prototype.insert = function (offset, value) {
    var text = this.toString(); var pos = Math.max(0, Number(offset) || 0);
    this.__parts = [text.slice(0, pos) + String(value) + text.slice(pos)];
    return this;
  };
  __JavaStringBuilder.prototype.delete = function (start, end) {
    var text = this.toString(); this.__parts = [text.slice(0, Number(start)) + text.slice(Number(end))]; return this;
  };
  __JavaStringBuilder.__javaClassName = "StringBuilder";
  function __JavaInflater(nowrap) {
    if (!(this instanceof __JavaInflater)) { return new __JavaInflater(nowrap); }
    this.__input = [];
    this.__output = [];
    this.__finished = false;
    this.__nowrap = Boolean(nowrap);
  }
  __JavaInflater.prototype.setInput = function (data) { this.__input = __javaBytes(data).slice(); this.__output = []; this.__finished = false; return null; };
  __JavaInflater.prototype.inflate = function (count) {
    if (!this.__output.length && !this.__finished) {
      this.__output = __javaBytes(__rpc("java.inflate", [this.__input || []]));
      this.__finished = true;
    }
    return count === undefined ? this.__output.slice() : this.__output.slice(0, Number(count));
  };
  __JavaInflater.prototype.getBytes = function () { return this.__output.slice(); };
  __JavaInflater.prototype.finished = function () { return this.__finished; };
  __JavaInflater.prototype.end = function () { this.__input = []; this.__output = []; return null; };
  __JavaInflater.prototype.reset = function () { this.__input = []; this.__output = []; this.__finished = false; return null; };
  __JavaInflater.__javaClassName = "Inflater";
  function __JavaBigInteger(value, radix) {
    if (!(this instanceof __JavaBigInteger)) { return new __JavaBigInteger(value, radix); }
    this.__val = __toBigInt(value, radix);
  }
  function __toBigInt(value, radix) {
    if (value instanceof __JavaBigInteger) { return value.__val; }
    if (typeof value === "bigint") { return value; }
    if (Array.isArray(value)) {
      if (!value.length) { return BigInt(0); }
      var neg = ((Number(value[0]) | 0) << 24 >> 24) < 0;
      var acc = BigInt(0);
      var byteMask = BigInt(255);
      for (var i = 0; i < value.length; i++) {
        var b = BigInt(Number(value[i]) & 255);
        acc = (acc << BigInt(8)) | (neg ? (b ^ byteMask) : b);
      }
      return neg ? -(acc + BigInt(1)) : acc;
    }
    if (typeof value === "number") {
      if (!isFinite(value)) { throw new Error("NumberFormatException: " + value); }
      return BigInt(Math.trunc(value));
    }
    if (value instanceof __JavaString) { value = value.__text; }
    if (value === null || value === undefined) { throw new Error("NumberFormatException: null"); }
    var text = String(value).trim();
    if (!text) { throw new Error("NumberFormatException: empty string"); }
    var r = radix === undefined || radix === null ? 10 : Number(radix);
    if (!isFinite(r) || r < 2 || r > 36 || Math.floor(r) !== r) {
      throw new Error("NumberFormatException: invalid radix " + radix);
    }
    if (r === 10) {
      if (!/^[+-]?[0-9]+$/.test(text)) { throw new Error("NumberFormatException: " + text); }
      return BigInt(text);
    }
    var sign = BigInt(1);
    if (text[0] === "-") { sign = BigInt(-1); text = text.slice(1); }
    else if (text[0] === "+") { text = text.slice(1); }
    if (!text) { throw new Error("NumberFormatException: " + value); }
    var base = BigInt(r);
    var res = BigInt(0);
    for (var j = 0; j < text.length; j++) {
      var d = parseInt(text[j], r);
      if (isNaN(d) || d >= r) { throw new Error("NumberFormatException: " + value); }
      res = res * base + BigInt(d);
    }
    return sign * res;
  }
  function __asBI(v) { return v instanceof __JavaBigInteger ? v.__val : __toBigInt(v); }
  function __wrapBI(v) { var o = Object.create(__JavaBigInteger.prototype); o.__val = v; return o; }
  __JavaBigInteger.valueOf = function (n) { return __wrapBI(__toBigInt(n)); };
  __JavaBigInteger.ZERO = __wrapBI(BigInt(0));
  __JavaBigInteger.ONE = __wrapBI(BigInt(1));
  __JavaBigInteger.TEN = __wrapBI(BigInt(10));
  __JavaBigInteger.prototype.add = function (b) { return __wrapBI(this.__val + __asBI(b)); };
  __JavaBigInteger.prototype.subtract = function (b) { return __wrapBI(this.__val - __asBI(b)); };
  __JavaBigInteger.prototype.multiply = function (b) { return __wrapBI(this.__val * __asBI(b)); };
  __JavaBigInteger.prototype.divide = function (b) {
    var d = __asBI(b);
    if (d === BigInt(0)) { throw new Error("ArithmeticException: division by zero"); }
    return __wrapBI(this.__val / d);
  };
  __JavaBigInteger.prototype.remainder = function (b) {
    var d = __asBI(b);
    if (d === BigInt(0)) { throw new Error("ArithmeticException: division by zero"); }
    return __wrapBI(this.__val % d);
  };
  __JavaBigInteger.prototype.mod = function (b) {
    var m = __asBI(b);
    if (m <= BigInt(0)) { throw new Error("ArithmeticException: modulus not positive"); }
    var r = this.__val % m;
    return __wrapBI(r < BigInt(0) ? r + m : r);
  };
  __JavaBigInteger.prototype.pow = function (n) {
    var exp = Number(n);
    if (!isFinite(exp) || exp < 0) { throw new Error("ArithmeticException: negative exponent"); }
    return __wrapBI(this.__val ** BigInt(Math.floor(exp)));
  };
  __JavaBigInteger.prototype.negate = function () { return __wrapBI(-this.__val); };
  __JavaBigInteger.prototype.abs = function () { return __wrapBI(this.__val < BigInt(0) ? -this.__val : this.__val); };
  __JavaBigInteger.prototype.and = function (b) { return __wrapBI(this.__val & __asBI(b)); };
  __JavaBigInteger.prototype.or = function (b) { return __wrapBI(this.__val | __asBI(b)); };
  __JavaBigInteger.prototype.xor = function (b) { return __wrapBI(this.__val ^ __asBI(b)); };
  __JavaBigInteger.prototype.not = function () { return __wrapBI(~this.__val); };
  __JavaBigInteger.prototype.andNot = function (b) { return __wrapBI(this.__val & ~__asBI(b)); };
  __JavaBigInteger.prototype.shiftLeft = function (n) {
    var k = Math.trunc(Number(n) || 0);
    return __wrapBI(k >= 0 ? (this.__val << BigInt(k)) : (this.__val >> BigInt(-k)));
  };
  __JavaBigInteger.prototype.shiftRight = function (n) {
    var k = Math.trunc(Number(n) || 0);
    return __wrapBI(k >= 0 ? (this.__val >> BigInt(k)) : (this.__val << BigInt(-k)));
  };
  __JavaBigInteger.prototype.testBit = function (n) {
    var k = Math.trunc(Number(n) || 0);
    if (k < 0) { throw new Error("ArithmeticException: negative bit address"); }
    return ((this.__val >> BigInt(k)) & BigInt(1)) === BigInt(1);
  };
  __JavaBigInteger.prototype.setBit = function (n) {
    var k = Math.trunc(Number(n) || 0);
    if (k < 0) { throw new Error("ArithmeticException: negative bit address"); }
    return __wrapBI(this.__val | (BigInt(1) << BigInt(k)));
  };
  __JavaBigInteger.prototype.bitLength = function () {
    var v = this.__val < BigInt(0) ? ~this.__val : this.__val;
    return v === BigInt(0) ? 0 : v.toString(2).length;
  };
  __JavaBigInteger.prototype.signum = function () {
    return this.__val < BigInt(0) ? -1 : (this.__val > BigInt(0) ? 1 : 0);
  };
  __JavaBigInteger.prototype.compareTo = function (b) {
    var o = __asBI(b);
    return this.__val < o ? -1 : (this.__val > o ? 1 : 0);
  };
  __JavaBigInteger.prototype.equals = function (b) {
    if (b instanceof __JavaBigInteger) { return this.__val === b.__val; }
    try { return this.__val === __toBigInt(b); } catch (e) { return false; }
  };
  __JavaBigInteger.prototype.intValue = function () { return Number(BigInt.asIntN(32, this.__val)); };
  __JavaBigInteger.prototype.longValue = function () { return Number(BigInt.asIntN(64, this.__val)); };
  __JavaBigInteger.prototype.doubleValue = function () { return Number(this.__val); };
  __JavaBigInteger.prototype.toByteArray = function () {
    var v = this.__val;
    if (v === BigInt(0)) { return [0]; }
    var byteLen = Math.floor(this.bitLength() / 8) + 1;
    var mask = (BigInt(1) << BigInt(byteLen * 8)) - BigInt(1);
    var u = v & mask;
    var out = [];
    for (var i = byteLen - 1; i >= 0; i--) {
      var raw = Number((u >> BigInt(i * 8)) & BigInt(255));
      out.push(raw > 127 ? raw - 256 : raw);
    }
    return out;
  };
  __JavaBigInteger.prototype.toString = function (radix) {
    var r = radix === undefined || radix === null ? 10 : Number(radix);
    return this.__val.toString(r);
  };
  __JavaBigInteger.prototype.valueOf = __JavaBigInteger.prototype.toString;
  __JavaBigInteger.__javaClassName = "BigInteger";

  function __JavaSecureRandom() {
    if (!(this instanceof __JavaSecureRandom)) { return new __JavaSecureRandom(); }
  }
  __JavaSecureRandom.prototype.nextBytes = function (byteArray) {
    if (!Array.isArray(byteArray)) { return null; }
    var n = byteArray.length;
    if (n <= 0) { return null; }
    var generated = __rpc("java.randomBytes", [n]);
    for (var i = 0; i < n; i++) { byteArray[i] = generated[i] | 0; }
    return null;
  };
  __JavaSecureRandom.prototype.generateSeed = function (n) {
    var count = Math.max(0, Math.trunc(Number(n) || 0));
    return count > 0 ? __rpc("java.randomBytes", [count]) : [];
  };
  __JavaSecureRandom.prototype.nextInt = function (bound) {
    var raw = __rpc("java.randomBytes", [4]);
    var u = (((raw[0] & 255) << 24) | ((raw[1] & 255) << 16) | ((raw[2] & 255) << 8) | (raw[3] & 255)) >>> 0;
    if (bound === undefined || bound === null) { return u | 0; }
    var b = Math.trunc(Number(bound));
    if (!isFinite(b) || b <= 0) { throw new Error("IllegalArgumentException: bound must be positive"); }
    return u % b;
  };
  __JavaSecureRandom.prototype.nextLong = function () {
    var raw = __rpc("java.randomBytes", [8]);
    var acc = BigInt(0);
    for (var i = 0; i < 8; i++) { acc = (acc << BigInt(8)) | BigInt(raw[i] & 255); }
    return Number(BigInt.asIntN(64, acc));
  };
  __JavaSecureRandom.prototype.nextBoolean = function () {
    return ((__rpc("java.randomBytes", [1])[0] || 0) & 1) === 1;
  };
  __JavaSecureRandom.__javaClassName = "SecureRandom";

  function __JavaByteArrayInputStream(buf, offset, length) {
    if (!(this instanceof __JavaByteArrayInputStream)) {
      return new __JavaByteArrayInputStream(buf, offset, length);
    }
    var src = __javaBytes(buf);
    var start = offset === undefined ? 0 : Math.max(0, Math.trunc(Number(offset) || 0));
    var end = length === undefined ? src.length : Math.min(src.length, start + Math.max(0, Math.trunc(Number(length) || 0)));
    this.__buf = src.slice(0, src.length);
    this.__pos = Math.min(start, end);
    this.__mark = this.__pos;
    this.__count = end;
  }
  __JavaByteArrayInputStream.prototype.read = function (dest, off, len) {
    if (dest === undefined) {
      if (this.__pos >= this.__count) { return -1; }
      return this.__buf[this.__pos++] & 255;
    }
    if (!Array.isArray(dest)) { return -1; }
    var offset = off === undefined ? 0 : Math.trunc(Number(off) || 0);
    var count = len === undefined ? (dest.length - offset) : Math.trunc(Number(len) || 0);
    if (count <= 0) { return 0; }
    if (this.__pos >= this.__count) { return -1; }
    var avail = this.__count - this.__pos;
    var n = Math.min(avail, count);
    for (var i = 0; i < n; i++) { dest[offset + i] = this.__buf[this.__pos + i]; }
    this.__pos += n;
    return n;
  };
  __JavaByteArrayInputStream.prototype.readAllBytes = function () {
    var out = this.__buf.slice(this.__pos, this.__count);
    this.__pos = this.__count;
    return out;
  };
  __JavaByteArrayInputStream.prototype.__remainingBytes = function () {
    return this.readAllBytes();
  };
  __JavaByteArrayInputStream.prototype.skip = function (n) {
    var req = Math.max(0, Math.trunc(Number(n) || 0));
    var actual = Math.min(req, this.__count - this.__pos);
    this.__pos += actual;
    return actual;
  };
  __JavaByteArrayInputStream.prototype.available = function () { return Math.max(0, this.__count - this.__pos); };
  __JavaByteArrayInputStream.prototype.markSupported = function () { return true; };
  __JavaByteArrayInputStream.prototype.mark = function () { this.__mark = this.__pos; return null; };
  __JavaByteArrayInputStream.prototype.reset = function () { this.__pos = this.__mark; return null; };
  __JavaByteArrayInputStream.prototype.close = function () { return null; };
  __JavaByteArrayInputStream.__javaClassName = "ByteArrayInputStream";

  function __JavaGZIPInputStream(inputStream) {
    if (!(this instanceof __JavaGZIPInputStream)) { return new __JavaGZIPInputStream(inputStream); }
    var raw = [];
    if (inputStream && typeof inputStream.__remainingBytes === "function") {
      raw = inputStream.__remainingBytes();
    } else if (inputStream && typeof inputStream.readAllBytes === "function") {
      raw = inputStream.readAllBytes();
    } else if (Array.isArray(inputStream)) {
      raw = inputStream;
    }
    this.__data = __javaBytes(__rpc("java.gunzip", [raw]));
    this.__pos = 0;
    this.__closed = false;
  }
  __JavaGZIPInputStream.prototype.read = function (dest, off, len) {
    if (this.__closed) { return -1; }
    if (dest === undefined) {
      if (this.__pos >= this.__data.length) { return -1; }
      return this.__data[this.__pos++] & 255;
    }
    if (!Array.isArray(dest)) { return -1; }
    var offset = off === undefined ? 0 : Math.trunc(Number(off) || 0);
    var count = len === undefined ? (dest.length - offset) : Math.trunc(Number(len) || 0);
    if (count <= 0) { return 0; }
    if (this.__pos >= this.__data.length) { return -1; }
    var n = Math.min(this.__data.length - this.__pos, count);
    for (var i = 0; i < n; i++) { dest[offset + i] = this.__data[this.__pos + i]; }
    this.__pos += n;
    return n;
  };
  __JavaGZIPInputStream.prototype.available = function () {
    return this.__closed ? 0 : (this.__pos < this.__data.length ? 1 : 0);
  };
  __JavaGZIPInputStream.prototype.close = function () {
    this.__closed = true;
    this.__data = [];
    return null;
  };
  __JavaGZIPInputStream.__javaClassName = "GZIPInputStream";

  function __JavaByteArrayOutputStream() {
    if (!(this instanceof __JavaByteArrayOutputStream)) { return new __JavaByteArrayOutputStream(); }
    this.__data = [];
  }
  __JavaByteArrayOutputStream.prototype.write = function (data) {
    var bytes = Array.isArray(data) ? data : [Number(data)];
    for (var i = 0; i < bytes.length; i++) { this.__data.push(bytes[i]); }
    return null;
  };
  __JavaByteArrayOutputStream.prototype.toByteArray = function () { return this.__data.slice(); };
  __JavaByteArrayOutputStream.prototype.toString = function (charset) {
    return __rpc("java.bytesToStr", [this.__data, String(charset || "UTF-8")]);
  };
  __JavaByteArrayOutputStream.prototype.size = function () { return this.__data.length; };
  __JavaByteArrayOutputStream.prototype.reset = function () { this.__data = []; return null; };
  __JavaByteArrayOutputStream.__javaClassName = "ByteArrayOutputStream";
  function __JavaURL(input, base) {
    if (!(this instanceof __JavaURL)) { return new __JavaURL(input, base); }
    var text = String(input);
    this.__url = __rpc("java.parseUrl", [text, base === undefined ? null : String(base)]);
  }
  __JavaURL.prototype.toString = function () { return String(this.__url.href || ""); };
  __JavaURL.prototype.toExternalForm = __JavaURL.prototype.toString;
  __JavaURL.prototype.toURI = function () { return { toString: __JavaURL.prototype.toString.bind(this) }; };
  __JavaURL.prototype.getProtocol = function () { return String(this.__url.protocol || ""); };
  __JavaURL.prototype.getHost = function () { return String(this.__url.hostname || ""); };
  __JavaURL.prototype.getPort = function () { return Number(this.__url.port || -1); };
  __JavaURL.prototype.getPath = function () { return String(this.__url.pathname || ""); };
  __JavaURL.prototype.getFile = function () { return String(this.__url.file || ""); };
  __JavaURL.prototype.getQuery = function () { return this.__url.query === undefined ? null : this.__url.query; };
  __JavaURL.prototype.getRef = function () { return this.__url.ref === undefined ? null : this.__url.ref; };
  __JavaURL.prototype.getAuthority = function () { return String(this.__url.authority || ""); };
  __JavaURL.__javaClassName = "URL";
  var __JavaURLEncoder = {
    encode: function (s, charset) {
      return __rpc("java.urlEncode", [
        s === undefined || s === null ? "" : String(s),
        charset === undefined || charset === null || String(charset) === "" ? "UTF-8" : String(charset)
      ]);
    }
  };
  __JavaURLEncoder.__javaClassName = "URLEncoder";
  var __JavaURLDecoder = {
    decode: function (s, charset) {
      return __rpc("java.urlDecode", [
        s === undefined || s === null ? "" : String(s),
        charset === undefined || charset === null || String(charset) === "" ? "UTF-8" : String(charset)
      ]);
    }
  };
  __JavaURLDecoder.__javaClassName = "URLDecoder";
  function __JavaLinkedHashMap(initial) {
    var store = Object.create(null);
    var order = [];
    var map = {};
    function removeKeyFromOrder(key) {
      var idx = order.indexOf(key);
      if (idx >= 0) { order.splice(idx, 1); }
    }
    map.put = function (k, v) {
      var key = String(k);
      if (!Object.prototype.hasOwnProperty.call(store, key)) { order.push(key); }
      store[key] = v;
      return v;
    };
    map.get = function (k) {
      var key = String(k);
      return Object.prototype.hasOwnProperty.call(store, key) ? store[key] : null;
    };
    map.getOrDefault = function (k, fallback) {
      var val = map.get(k);
      return val === null ? fallback : val;
    };
    map.containsKey = function (k) { return Object.prototype.hasOwnProperty.call(store, String(k)); };
    map.containsValue = function (v) { return order.some(function (k) { return store[k] === v; }); };
    map.remove = function (k) {
      var key = String(k);
      if (!Object.prototype.hasOwnProperty.call(store, key)) { return null; }
      var old = store[key];
      delete store[key];
      removeKeyFromOrder(key);
      return old;
    };
    map.size = function () { return order.length; };
    map.isEmpty = function () { return order.length === 0; };
    map.clear = function () {
      for (var i = 0; i < order.length; i++) { delete store[order[i]]; }
      order = [];
      return null;
    };
    map.putAll = function (other) {
      if (other && typeof other.entrySet === "function") {
        other.entrySet().forEach(function (entry) { map.put(entry.getKey(), entry.getValue()); });
      } else if (other && typeof other === "object") {
        for (var key in other) {
          if (Object.prototype.hasOwnProperty.call(other, key)) { map.put(key, other[key]); }
        }
      }
      return null;
    };
    map.keySet = function () { return __javaList(order.slice()); };
    map.values = function () { return __javaList(order.map(function (k) { return store[k]; })); };
    map.entrySet = function () {
      return __javaList(order.map(function (k) {
        return {
          getKey: function () { return k; },
          getValue: function () { return store[k]; },
          setValue: function (v) { store[k] = v; return v; }
        };
      }));
    };
    map.forEach = function (fn) {
      order.forEach(function (k) { fn(k, store[k]); });
      return null;
    };
    if (initial && typeof initial === "object") { map.putAll(initial); }
    return map;
  }
  __JavaLinkedHashMap.__javaClassName = "LinkedHashMap";
  function __JavaHashSet(initial) {
    var items = [];
    var set = {};
    function indexOfItem(v) {
      for (var i = 0; i < items.length; i++) {
        if (items[i] === v || (items[i] !== items[i] && v !== v)) { return i; }
      }
      return -1;
    }
    set.add = function (v) {
      if (indexOfItem(v) >= 0) { return false; }
      items.push(v);
      return true;
    };
    set.contains = function (v) { return indexOfItem(v) >= 0; };
    set.remove = function (v) {
      var idx = indexOfItem(v);
      if (idx < 0) { return false; }
      items.splice(idx, 1);
      return true;
    };
    set.size = function () { return items.length; };
    set.isEmpty = function () { return items.length === 0; };
    set.clear = function () { items = []; return null; };
    set.addAll = function (other) {
      var changed = false;
      if (other && typeof other.toArray === "function") {
        var arr = other.toArray();
        for (var i = 0; i < arr.length; i++) { if (set.add(arr[i])) { changed = true; } }
      } else if (Array.isArray(other)) {
        for (var j = 0; j < other.length; j++) { if (set.add(other[j])) { changed = true; } }
      }
      return changed;
    };
    set.toArray = function () { return items.slice(); };
    set.forEach = function (fn) { items.forEach(fn); return null; };
    if (initial !== undefined && initial !== null) { set.addAll(initial); }
    return set;
  }
  __JavaHashSet.__javaClassName = "HashSet";
  var __JavaCollections = {
    sort: function (list, comparator) {
      if (!list || typeof list.length !== "number" || list.length <= 1) { return list; }
      var copy = Array.prototype.slice.call(list);
      if (typeof comparator === "function") {
        copy.sort(comparator);
      } else {
        copy.sort(function (a, b) {
          if (typeof a === "number" && typeof b === "number") { return a - b; }
          var sa = String(a);
          var sb = String(b);
          return sa < sb ? -1 : (sa > sb ? 1 : 0);
        });
      }
      for (var i = 0; i < copy.length; i++) { list[i] = copy[i]; }
      return list;
    },
    reverse: function (list) {
      if (!list || typeof list.length !== "number" || list.length <= 1) { return list; }
      var copy = Array.prototype.slice.call(list).reverse();
      for (var i = 0; i < copy.length; i++) { list[i] = copy[i]; }
      return list;
    },
    emptyList: function () { return __javaList([]); },
    emptyMap: function () { return __JavaHashMap(); },
    singletonList: function (v) { return __javaList([v]); }
  };
  __JavaCollections.__javaClassName = "Collections";
  function __JavaDate(ms) {
    if (!(this instanceof __JavaDate)) { return new __JavaDate(ms); }
    this.__ms = ms === undefined || ms === null ? Number(__seed.nowMs || 0) : Number(ms);
  }
  __JavaDate.prototype.getTime = function () { return this.__ms; };
  __JavaDate.prototype.valueOf = function () { return this.__ms; };
  __JavaDate.prototype.toString = function () {
    return __rpc("java.formatDate", [this.__ms, "yyyy-MM-dd HH:mm:ss", null]);
  };
  __JavaDate.__javaClassName = "Date";
  function __JavaLocale(language, country) {
    if (!(this instanceof __JavaLocale)) { return new __JavaLocale(language, country); }
    this.language = String(language || "");
    this.country = String(country || "");
  }
  __JavaLocale.prototype.getLanguage = function () { return this.language; };
  __JavaLocale.prototype.getCountry = function () { return this.country; };
  __JavaLocale.prototype.toString = function () {
    return this.country ? (this.language + "_" + this.country) : this.language;
  };
  __JavaLocale.CHINA = new __JavaLocale("zh", "CN");
  __JavaLocale.CHINESE = new __JavaLocale("zh", "");
  __JavaLocale.US = new __JavaLocale("en", "US");
  __JavaLocale.ENGLISH = new __JavaLocale("en", "");
  __JavaLocale.JAPAN = new __JavaLocale("ja", "JP");
  __JavaLocale.ROOT = new __JavaLocale("", "");
  __JavaLocale.getDefault = function () { return __JavaLocale.CHINA; };
  __JavaLocale.__javaClassName = "Locale";
  function __JavaSimpleDateFormat(pattern, locale) {
    if (!(this instanceof __JavaSimpleDateFormat)) { return new __JavaSimpleDateFormat(pattern, locale); }
    this.__pattern = String(pattern || "yyyy-MM-dd HH:mm:ss");
    this.__locale = locale || __JavaLocale.CHINA;
    this.__tz = null;
  }
  __JavaSimpleDateFormat.prototype.setTimeZone = function (tz) {
    this.__tz = tz === undefined || tz === null ? null : (typeof tz.getID === "function" ? tz.getID() : tz);
    return null;
  };
  __JavaSimpleDateFormat.prototype.format = function (input) {
    var value = input;
    if (value && typeof value.getTime === "function") { value = value.getTime(); }
    return __rpc("java.formatDate", [value, this.__pattern, this.__tz]);
  };
  __JavaSimpleDateFormat.__javaClassName = "SimpleDateFormat";
  function __JavaMatcher(pattern, flags, text) {
    var input = text === undefined || text === null ? "" : String(text);
    var regexText = String(pattern);
    var regexFlags = Number(flags || 0);
    var cache = null;
    var index = -1;
    var active = null;
    function load(op) {
      var res = __rpc("java.regexMatch", [op, regexText, input, regexFlags]);
      cache = res || { group_count: 0, matches: [] };
      return cache;
    }
    return {
      find: function () {
        if (!cache) { load("find_all"); }
        index += 1;
        if (index < cache.matches.length) {
          active = cache.matches[index];
          return true;
        }
        active = null;
        return false;
      },
      matches: function () {
        var res = load("fullmatch");
        index = 0;
        active = res.matches.length ? res.matches[0] : null;
        return active !== null;
      },
      group: function (n) {
        if (!active) { throw new Error("IllegalStateException: No match found"); }
        var idx = n === undefined || n === null ? 0 : Number(n);
        if (idx < 0 || idx >= active.groups.length) {
          throw new Error("IndexOutOfBoundsException: No group " + idx);
        }
        return active.groups[idx];
      },
      groupCount: function () {
        if (!cache) { load("find_all"); }
        return Number(cache.group_count || 0);
      },
      start: function (n) {
        if (!active) { throw new Error("IllegalStateException: No match found"); }
        var idx = n === undefined || n === null ? 0 : Number(n);
        return active.spans[idx][0];
      },
      end: function (n) {
        if (!active) { throw new Error("IllegalStateException: No match found"); }
        var idx = n === undefined || n === null ? 0 : Number(n);
        return active.spans[idx][1];
      },
      reset: function () {
        index = -1;
        active = null;
        return this;
      }
    };
  }
  var __JavaPattern = {
    CASE_INSENSITIVE: 2,
    MULTILINE: 8,
    DOTALL: 32,
    compile: function (regex, flags) {
      var pat = String(regex);
      var fl = Number(flags || 0);
      return {
        pattern: function () { return pat; },
        flags: function () { return fl; },
        matcher: function (text) { return __JavaMatcher(pat, fl, text); },
        toString: function () { return pat; }
      };
    },
    matches: function (regex, text) {
      return __JavaMatcher(regex, 0, text).matches();
    }
  };
  __JavaPattern.__javaClassName = "Pattern";
  var __JavaUtil = {
    Base64: __JavaBase64, Arrays: __JavaArrays,
    HashMap: __JavaHashMap, LinkedHashMap: __JavaLinkedHashMap,
    HashSet: __JavaHashSet, Collections: __JavaCollections,
    ArrayList: __JavaArrayList, LinkedList: __JavaLinkedList,
    Date: __JavaDate, Locale: __JavaLocale,
    Objects: {
      isNull: function (v) { return v === null || v === undefined; },
      nonNull: function (v) { return v !== null && v !== undefined; },
      equals: function (a, b) { return a === b; },
      toString: function (v) { return String(v); }
    },
    zip: { Inflater: __JavaInflater, GZIPInputStream: __JavaGZIPInputStream },
    regex: { Pattern: __JavaPattern }
  };
  __JavaUtil.HashMap.__javaClassName = "HashMap";
  __JavaUtil.ArrayList.__javaClassName = "ArrayList";
  __JavaUtil.LinkedList.__javaClassName = "LinkedList";
  var __JavaSecurity = { MessageDigest: __JavaMessageDigest, SecureRandom: __JavaSecureRandom };
  var __JavaxCrypto = {
    Cipher: __JavaCipher, spec: {
      SecretKeySpec: __JavaSecretKeySpec, IvParameterSpec: __JavaIvParameterSpec
    }
  };
  globalThis.Packages.java = {
    lang: {
      String: __JavaString,
      StringBuilder: __JavaStringBuilder,
      StringBuffer: __JavaStringBuilder,
      System: {
        currentTimeMillis: function () { return Date.now(); },
        nanoTime: function () { return Date.now() * 1000000; },
        getProperty: function (name) { return String(name || ""); },
        lineSeparator: function () { return "\n"; }
      },
      Thread: { sleep: function () { return null; } }
    },
    math: { BigInteger: __JavaBigInteger },
    util: __JavaUtil,
    text: { SimpleDateFormat: __JavaSimpleDateFormat },
    net: { URL: __JavaURL, URLEncoder: __JavaURLEncoder, URLDecoder: __JavaURLDecoder },
    security: __JavaSecurity,
    io: {
      ByteArrayInputStream: __JavaByteArrayInputStream,
      ByteArrayOutputStream: __JavaByteArrayOutputStream
    },
    nio: {}
  };
  globalThis.Packages.java.util.zip = __JavaUtil.zip;
  globalThis.Packages.javax = { crypto: __JavaxCrypto };
  if (typeof globalThis.Integer === "undefined") {
    globalThis.Integer = {
      parseInt: function (text, radix) { return parseInt(String(text), radix === undefined ? 10 : Number(radix)); },
      valueOf: function (text) { return parseInt(String(text), 10); },
      toString: function (number) { return String(number); },
      MAX_VALUE: 2147483647, MIN_VALUE: -2147483648
    };
  }
  // Rhino scripts commonly import java.util.* and then call ``Arrays.*``
  // unqualified; expose the static helper globally as Rhino's importer does.
  globalThis.Arrays = __JavaArrays;
  globalThis.Packages.android = { text: { TextUtils: { isEmpty: function (s) {
    return s === undefined || s === null || String(s).length === 0;
  } } } };
  globalThis.Packages.org.jsoup.parser = { Parser: __Parser };
  globalThis.java.math = { BigInteger: __JavaBigInteger };
  globalThis.java.util = __JavaUtil;
  globalThis.java.util.zip = __JavaUtil.zip;
  globalThis.java.util.regex = __JavaUtil.regex;
  globalThis.java.text = { SimpleDateFormat: __JavaSimpleDateFormat };
  globalThis.java.net = { URL: __JavaURL, URLEncoder: __JavaURLEncoder, URLDecoder: __JavaURLDecoder };
  globalThis.java.io = {
    ByteArrayInputStream: __JavaByteArrayInputStream,
    ByteArrayOutputStream: __JavaByteArrayOutputStream
  };
  globalThis.java.security = __JavaSecurity;
  globalThis.javax = { crypto: __JavaxCrypto };
  var __javaTypeMap = {
    "java.lang.String": __JavaString,
    "java.lang.StringBuilder": __JavaStringBuilder,
    "java.lang.StringBuffer": __JavaStringBuilder,
    "java.lang.Integer": globalThis.Integer || Number,
    "java.lang.Long": Number,
    "java.lang.Double": Number,
    "java.lang.Float": Number,
    "java.lang.Boolean": Boolean,
    "java.lang.Math": Math,
    "java.lang.System": globalThis.Packages.java.lang.System,
    "java.util.ArrayList": __JavaArrayList,
    "java.util.LinkedList": __JavaLinkedList,
    "java.util.HashMap": __JavaHashMap,
    "java.util.LinkedHashMap": __JavaLinkedHashMap,
    "java.util.HashSet": __JavaHashSet,
    "java.util.Collections": __JavaCollections,
    "java.util.Date": __JavaDate,
    "java.util.Locale": __JavaLocale,
    "java.util.regex.Pattern": __JavaPattern,
    "java.text.SimpleDateFormat": __JavaSimpleDateFormat,
    "java.util.Arrays": __JavaArrays,
    "java.util.Base64": __JavaBase64,
    "java.util.Objects": __JavaUtil.Objects,
    "java.util.zip.Inflater": __JavaInflater,
    "java.util.zip.GZIPInputStream": __JavaGZIPInputStream,
    "java.math.BigInteger": __JavaBigInteger,
    "java.net.URL": __JavaURL,
    "java.net.URLEncoder": __JavaURLEncoder,
    "java.net.URLDecoder": __JavaURLDecoder,
    "java.io.ByteArrayInputStream": __JavaByteArrayInputStream,
    "java.io.ByteArrayOutputStream": __JavaByteArrayOutputStream,
    "java.security.MessageDigest": __JavaMessageDigest,
    "java.security.SecureRandom": __JavaSecureRandom,
    "javax.crypto.Cipher": __JavaCipher,
    "javax.crypto.spec.SecretKeySpec": __JavaSecretKeySpec,
    "javax.crypto.spec.IvParameterSpec": __JavaIvParameterSpec,
    "org.jsoup.Jsoup": __Jsoup
  };
  function __javaResolveType(name) {
    var key = String(name || "").replace(/^Packages\./, "");
    if (Object.prototype.hasOwnProperty.call(__javaTypeMap, key)) { return __javaTypeMap[key]; }
    var parts = key.split(".");
    var cursor = globalThis;
    for (var i = 0; i < parts.length; i++) {
      if (!cursor || (typeof cursor !== "object" && typeof cursor !== "function")) { cursor = undefined; break; }
      cursor = cursor[parts[i]];
    }
    if (cursor !== undefined && cursor !== null) { return cursor; }
    throw new Error("ClassNotFoundException: " + key);
  }
  globalThis.Java = {
    type: __javaResolveType,
    from: function (name) { return __javaResolveType(name); }
  };
  function JavaImporter() {
    this.__objects = [];
    for (var i = 0; i < arguments.length; i++) {
      if (arguments[i] && arguments[i].__javaClassName) { this.importClass(arguments[i]); }
      else { this.importPackage(arguments[i]); }
    }
  }
  JavaImporter.prototype.importPackage = function () {
    for (var p = 0; p < arguments.length; p++) {
      var pkg = arguments[p];
      if (pkg && (typeof pkg === "object" || typeof pkg === "function")) {
        for (var key in pkg) {
          if (Object.prototype.hasOwnProperty.call(pkg, key)) {
            this[key] = pkg[key];
            // Functions declared inside Rhino's ``with (javaImporter) { ... }``
            // retain access to imported classes after the with block ends.
            // V8's function declarations fall back to the global environment.
            if (typeof globalThis[key] === "undefined") { globalThis[key] = pkg[key]; }
          }
        }
      }
    }
    return this;
  };
  JavaImporter.prototype.importClass = function () {
    for (var c = 0; c < arguments.length; c++) {
      var clazz = arguments[c];
      if (clazz && clazz.__javaClassName) {
        this[clazz.__javaClassName] = clazz;
        if (typeof globalThis[clazz.__javaClassName] === "undefined") {
          globalThis[clazz.__javaClassName] = clazz;
        }
      }
    }
    return this;
  };
  globalThis.JavaImporter = JavaImporter;
  if (__seed.domResultHandles) {
    globalThis.result = __jsoup(__seed.domResultHandles);
  }
  function __javaList(value, asElements) {
    var arr = Array.isArray(value) ? value.slice() : [];
    if (asElements) {
      // Legado exposes ``java.getElements(rule)`` as a list of Jsoup
      // Element wrappers.  Iterating it with Array.from/forEach must yield
      // elements with .attr()/.text(), not raw HTML strings.
      var __pendingPositions = [];
      var __pendingRaws = [];
      for (var __elIdx = 0; __elIdx < arr.length; __elIdx++) {
        var __rawEl = arr[__elIdx];
        if (__rawEl && typeof __rawEl === "object" && typeof __rawEl.attr === "function") {
          continue;
        }
        __pendingPositions.push(__elIdx);
        __pendingRaws.push(String(__rawEl));
      }
      if (__pendingRaws.length) {
        // Parse and describe the whole list in one replayable call; wrapping
        // each element separately would make large TOC rules quadratic.
        var __parsedHandles = __rpc("jsoup.parse_many", [__pendingRaws]) || [];
        __jsoupDescribe(__parsedHandles);
        for (var __pIdx = 0; __pIdx < __pendingRaws.length; __pIdx++) {
          var __handle = __parsedHandles[__pIdx];
          if (__handle === undefined || __handle === null) { continue; }
          var __wrappedEl = __jsoup([__handle]);
          try {
            Object.defineProperty(__wrappedEl, "toJSON", {
              value: (function (raw) { return function () { return raw; }; })(__pendingRaws[__pIdx]),
              configurable: true
            });
          } catch (e) { /* wrapper stays an ordinary Jsoup element */ }
          arr[__pendingPositions[__pIdx]] = __wrappedEl;
        }
      }
    }
    function define(name, fn) {
      Object.defineProperty(arr, name, { value: fn, enumerable: false });
    }
    define("size", function () { return arr.length; });
    define("isEmpty", function () { return arr.length === 0; });
    define("get", function (i) {
      var idx = Number(i);
      if (idx < 0 || idx >= arr.length) { throw new Error("Index out of bounds: " + idx); }
      return arr[idx];
    });
    define("toArray", function () { return arr.slice(); });
    define("add", function (item) { arr.push(item); return true; });
    if (asElements) {
      // Jsoup's ``Elements`` collection helpers are frequently chained after
      // ``java.getElements(rule)``.  The returned value stays a real Array
      // (existing rules and tests use Array.isArray / JSON.stringify), while
      // these collection methods delegate to the element wrappers.
      define("text", function () {
        return arr.map(function (el) { return typeof el.text === "function" ? el.text() : ""; }).join(" ");
      });
      define("html", function () {
        return arr.map(function (el) {
          if (typeof el.html === "function") { return el.html(); }
          return String(el);
        }).join("\n");
      });
      define("outerHtml", function () {
        return arr.map(function (el) {
          return typeof el.outerHtml === "function" ? el.outerHtml() : String(el);
        }).join("\n");
      });
      define("attr", function (name) {
        return arr.length && typeof arr[0].attr === "function" ? arr[0].attr(name) : "";
      });
      define("first", function () { return arr.length ? arr[0] : null; });
      define("last", function () { return arr.length ? arr[arr.length - 1] : null; });
      define("eq", function (i) {
        var idx = Number(i);
        return idx >= 0 && idx < arr.length ? arr[idx] : null;
      });
      define("select", function (css) {
        var raw = arr.map(function (el) {
          return typeof el.outerHtml === "function" ? el.outerHtml() : String(el);
        });
        var handles = __rpc("jsoup.parse_many", [raw]);
        return __jsoup(__rpc("jsoup.select", [handles, String(css)]));
      });
      define("selectFirst", function (css) {
        var raw = arr.map(function (el) {
          return typeof el.outerHtml === "function" ? el.outerHtml() : String(el);
        });
        var handles = __rpc("jsoup.parse_many", [raw]);
        return __jsoup(__rpc("jsoup.selectFirst", [handles, String(css)]));
      });
      define("eachText", function () {
        return arr.map(function (el) { return typeof el.text === "function" ? el.text() : ""; });
      });
    }
    define("iterator", function () {
      var pos = 0;
      var it = {
        hasNext: function () { return pos < arr.length; },
        next: function () { return arr[pos++]; }
      };
      return it;
    });
    return arr;
  }

  function __jsonObject(value) {
    var obj = value && typeof value === "object" ? value : {};
    try {
      Object.defineProperty(obj, "toString", {
        value: function () { return JSON.stringify(this); },
        enumerable: false
      });
    } catch (e) { /* frozen primitive */ }
    return obj;
  }
  var __sourceInfo = __seed.sourceInfo || {};
  var __loginInfo = {};
  try {
    __loginInfo = typeof __sourceInfo.loginInfo === "string" && __sourceInfo.loginInfo.trim()
      ? JSON.parse(__sourceInfo.loginInfo) : (__sourceInfo.loginInfo || {});
  } catch (e) { __loginInfo = {}; }
  var __headerText = __sourceInfo.loginHeader || __sourceInfo.header || "";
  var __source = {
    getVariable: function (k) {
      if (k === undefined || k === null) { return __jsonObject(__clone(__seed.sourceVariables)); }
      var key = String(k);
      return Object.prototype.hasOwnProperty.call(__seed.sourceVariables, key)
        ? __clone(__seed.sourceVariables[key]) : null;
    },
    putVariable: function (k, v) {
      if (k && typeof k === "object" && v === undefined) {
        var allResult = __rpc("source.putVariable", [null, k]);
        var merged = __clone(k);
        for (var mergeKey in merged) {
          if (Object.prototype.hasOwnProperty.call(merged, mergeKey)) {
            __seed.sourceVariables[mergeKey] = __clone(merged[mergeKey]);
          }
        }
        return allResult;
      }
      var putResult = __rpc("source.putVariable", [String(k), __nullable(v)]);
      __seed.sourceVariables[String(k)] = __clone(__nullable(v));
      return putResult;
    },
    setVariable: function (k, v) {
      if (v === undefined) {
        var data = k;
        if (typeof data === "string") {
          try { data = JSON.parse(data); } catch (e) { data = null; }
        }
        if (data && typeof data === "object") {
          var replaceResult = __rpc("source.replaceVariable", [data]);
          __seed.sourceVariables = __clone(data);
          return replaceResult;
        }
        var stringPutResult = __rpc("source.putVariable", ["value", __nullable(k)]);
        __seed.sourceVariables["value"] = __clone(__nullable(k));
        return stringPutResult;
      }
      var pairPutResult = __rpc("source.putVariable", [String(k), __nullable(v)]);
      __seed.sourceVariables[String(k)] = __clone(__nullable(v));
      return pairPutResult;
    },
    getKey: function () { return __seed.sourceKey; },
    getLoginInfoMap: function () { return __javaMap(__clone(__loginInfo)); },
    getLoginHeader: function () {
      var text = String(__headerText || "");
      if (/^\s*@js:/.test(text)) {
        try {
          var value = eval(text.replace(/^\s*@js:/, ""));
          if (value !== undefined && value !== null) { return String(value); }
        } catch (e) { /* fall back to the raw header rule */ }
      }
      return text;
    },
    getHeader: function () { return __source.getLoginHeader(); },
    putLoginHeader: function (value) {
      __headerText = String(value === undefined || value === null ? "" : value);
      __sourceInfo.loginHeader = __headerText;
      __source.header = __headerText;
      __rpc("source.putLoginHeader", [__headerText]);
      return null;
    },
    putLoginInfo: function (value) {
      if (typeof value === "string") {
        try { value = JSON.parse(value); } catch (e) { value = {}; }
      }
      __loginInfo = value && typeof value === "object" ? value : {};
      __sourceInfo.loginInfo = __loginInfo;
      __rpc("source.putLoginInfo", [__loginInfo]);
      return null;
    },
    removeLoginHeader: function () {
      __headerText = "";
      __sourceInfo.loginHeader = "";
      __source.header = "";
      __rpc("source.removeLoginHeader", []);
      return null;
    },
    removeLoginInfo: function () {
      __loginInfo = {};
      __sourceInfo.loginInfo = {};
      __rpc("source.removeLoginInfo", []);
      return null;
    },
    getLoginHeaderMap: function () {
      try {
        var headerJson = __source.getLoginHeader().replace(/^#/, "");
        if (!headerJson.trim()) { headerJson = "{}"; }
        var parsed = JSON.parse(headerJson);
        return __javaMap(parsed);
      } catch (e) { return __javaMap({}); }
    },
    get: function (k) {
      k = String(k);
      return Object.prototype.hasOwnProperty.call(__sourceInfo, k) ? __sourceInfo[k] : null;
    },
    put: function (k, v) {
      var key = String(k);
      var stored = __nullable(v);
      __rpc("source.put", [key, stored]);
      __sourceInfo[key] = stored;
      return v;
    }
  };
  for (var __siKey in __sourceInfo) {
    if (Object.prototype.hasOwnProperty.call(__sourceInfo, __siKey)) {
      __source[__siKey] = __sourceInfo[__siKey];
    }
  }
  __source.key = __seed.sourceKey;
  globalThis.source = __source;
  globalThis.getHeaderMap = function () { return __source.getLoginHeaderMap(); };
  globalThis.getHeader = function () { return __source.getLoginHeader(); };

  var __book = (globalThis.book && typeof globalThis.book === "object") ? globalThis.book : {};
  if (!__book.bookUrl) { __book.bookUrl = String(__seed.baseUrl || ""); }
  if (__book.title === undefined) { __book.title = ""; }
  if (__book.author === undefined) { __book.author = ""; }
  if (__book.name === undefined) { __book.name = __book.title || ""; }
  if (__book.origin === undefined) { __book.origin = String(__seed.sourceKey || ""); }
  if (__book.originName === undefined) {
    __book.originName = String((__seed.sourceInfo || {}).bookSourceName || "");
  }
  if (__book.bookUrl === "" && globalThis.result && typeof globalThis.result === "object" &&
      globalThis.result.bookUrl) { __book.bookUrl = String(globalThis.result.bookUrl); }
  __book.getVariable = function (k) {
    if (k === undefined || k === null) { return __jsonObject(__clone(__seed.bookVariables || {})); }
    var key = String(k);
    return Object.prototype.hasOwnProperty.call(__seed.bookVariables || {}, key)
      ? __clone(__seed.bookVariables[key]) : null;
  };
  __book.putVariable = function (k, v) {
    if (k && typeof k === "object" && v === undefined) {
      var allBookResult = __rpc("book.putVariable", [null, __nullable(k)]);
      if (!__seed.bookVariables || typeof __seed.bookVariables !== "object") { __seed.bookVariables = {}; }
      var bookMerged = __clone(k);
      for (var bookMergeKey in bookMerged) {
        if (Object.prototype.hasOwnProperty.call(bookMerged, bookMergeKey)) {
          __seed.bookVariables[bookMergeKey] = __clone(bookMerged[bookMergeKey]);
        }
      }
      return allBookResult;
    }
    var bookPutResult = __rpc("book.putVariable", [String(k), __nullable(v)]);
    if (!__seed.bookVariables || typeof __seed.bookVariables !== "object") { __seed.bookVariables = {}; }
    __seed.bookVariables[String(k)] = __clone(__nullable(v));
    return bookPutResult;
  };
  if (__book.reverseToc === undefined) { __book.reverseToc = false; }
  __book.setReverseToc = function (value) {
    __book.reverseToc = !!value;
    return null;
  };
  var __durChapterIndex = (function () {
    if (__book.durChapterIndex !== undefined && __book.durChapterIndex !== null) {
      var n = Number(__book.durChapterIndex);
      return isFinite(n) ? n : 0;
    }
    if (globalThis.chapter && globalThis.chapter.index !== undefined && globalThis.chapter.index !== null) {
      var ci = Number(globalThis.chapter.index);
      return isFinite(ci) ? ci : 0;
    }
    return 0;
  })();
  var __durChapterTitle = (function () {
    if (__book.durChapterTitle !== undefined && __book.durChapterTitle !== null) {
      return String(__book.durChapterTitle);
    }
    if (globalThis.chapter && globalThis.chapter.title !== undefined && globalThis.chapter.title !== null) {
      return String(globalThis.chapter.title);
    }
    return "";
  })();
  Object.defineProperty(__book, "durChapterIndex", {
    get: function () { return __durChapterIndex; },
    enumerable: true, configurable: true
  });
  Object.defineProperty(__book, "durChapterTitle", {
    get: function () { return __durChapterTitle; },
    enumerable: true, configurable: true
  });
  globalThis.book = __book;

  var __mrCookieLocal = {};
  globalThis.cookie = {
    getCookie: function (url, key) {
      var cookieUrl = String(url);
      var raw;
      if (Object.prototype.hasOwnProperty.call(__mrCookieLocal, cookieUrl)) {
        raw = __mrCookieLocal[cookieUrl] === null ? "" : String(__mrCookieLocal[cookieUrl]);
      } else {
        raw = String(__rpc("cookie.get", [cookieUrl]) || "");
      }
      __seed.cookies[cookieUrl] = raw;
      if (key === undefined || key === null) { return raw; }
      var wanted = String(key);
      var parts = raw.split(";");
      for (var i = 0; i < parts.length; i++) {
        var part = parts[i].replace(/^\s+|\s+$/g, "");
        var eq = part.indexOf("=");
        if (eq > 0 && part.substring(0, eq) === wanted) {
          return part.substring(eq + 1).replace(/^\s+|\s+$/g, "");
        }
      }
      return "";
    },
    setCookie: function (url, val) {
      var cookieUrl = String(url);
      var cookieValue = String(val);
      var result = __rpc("cookie.set", [cookieUrl, cookieValue]);
      __seed.cookies[cookieUrl] = cookieValue;
      __mrCookieLocal[cookieUrl] = cookieValue;
      return result;
    },
    removeCookie: function (url) {
      var cookieUrl = String(url);
      var result = __rpc("cookie.remove", [cookieUrl]);
      delete __seed.cookies[cookieUrl];
      __mrCookieLocal[cookieUrl] = null;
      return result;
    },
    replaceCookie: function (url, val) {
      var cookieUrl = String(url);
      var cookieValue = String(val);
      var result = __rpc("cookie.replace", [cookieUrl, cookieValue]);
      __seed.cookies[cookieUrl] = cookieValue;
      __mrCookieLocal[cookieUrl] = cookieValue;
      return result;
    }
  };

  var __mrFiles = __clone(__seed.files || {});
  var __mrCache = __clone(__seed.cache || {});
  var __mrCacheExpiry = __clone(__seed.cacheExpiry || {});
  var __mrCacheRemove = function (key) {
    delete __mrCache[key];
    delete __mrCacheExpiry[key];
  };
  var __mrCacheRead = function (key) {
    if (!Object.prototype.hasOwnProperty.call(__mrCache, key)) { return null; }
    var expires = Number(__mrCacheExpiry[key] || 0);
    if (expires > 0 && expires <= Number(__seed.nowMs || 0)) {
      __mrCacheRemove(key);
      return null;
    }
    return __clone(__mrCache[key]);
  };
  globalThis.cache = {
    get: function (key) {
      var k = String(key);
      return __mrCacheRead(k);
    },
    put: function (key, val, saveTime) {
      var k = String(key);
      var value = __clone(__nullable(val));
      var ttl = Number(saveTime);
      var result = __rpc("cache.put", [k, value, __nullable(saveTime)]);
      __mrCache[k] = __clone(value);
      if (saveTime !== undefined && saveTime !== null && isFinite(ttl) && ttl > 0) {
        __mrCacheExpiry[k] = Number(__seed.nowMs || 0) + ttl * 1000;
      } else {
        delete __mrCacheExpiry[k];
      }
      return result;
    },
    delete: function (key) {
      var k = String(key);
      var result = __rpc("cache.remove", [k]);
      __mrCacheRemove(k);
      return result;
    },
    deleteMemory: function (key) {
      var k = String(key);
      var result = __rpc("cache.remove", [k]);
      __mrCacheRemove(k);
      return result;
    },
    getFromMemory: function (key) {
      return __mrCacheRead(String(key));
    },
    putMemory: function (key, val) {
      var k = String(key);
      var value = __clone(__nullable(val));
      var result = __rpc("cache.put", [k, value, null]);
      __mrCache[k] = __clone(value);
      delete __mrCacheExpiry[k];
      return result;
    }
  };

  globalThis.__minireader_rpc_pending = null;
  var __script = __SCRIPT__;
  var __value;
  try {
    __value = (0, eval)(__script);
  } catch (__err) {
    if ((__err instanceof SyntaxError) && /return/i.test(String(__err.message || __err))) {
      var __fn = new Function("with (globalThis) {\n" + __script + "\n}");
      __value = __fn();
    } else {
      throw __err;
    }
  }
  if (__value === undefined) {
    return JSON.stringify({type: "undefined"});
  }
  if (__value && typeof __value === "object") {
    var __unwrapDom = function (value) {
      if (!value || typeof value !== "object") { return value; }
      if (Object.prototype.hasOwnProperty.call(value, "__minireader_jsoup")) {
        var out = [];
        for (var __hi = 0; __hi < value.__minireader_jsoup.length; __hi++) {
          out.push(__rpc("jsoup.outer", [[value.__minireader_jsoup[__hi]]]));
        }
        return out;
      }
      return value;
    };
    __value = __unwrapDom(__value);
  }
  var __bookState = null;
  try {
    var __bookPlain = {};
    for (var __bk in __book) {
      if (Object.prototype.hasOwnProperty.call(__book, __bk) && typeof __book[__bk] !== "function") {
        __bookPlain[__bk] = __book[__bk];
      }
    }
    __bookState = JSON.parse(JSON.stringify(__bookPlain));
  } catch (e) {
    __bookState = {reverseToc: !!__book.reverseToc};
  }
  var __chapterState = null;
  try {
    if (globalThis.chapter && typeof globalThis.chapter === "object") {
      __chapterState = JSON.parse(JSON.stringify(globalThis.chapter));
    }
  } catch (e) {
    __chapterState = null;
  }
  return JSON.stringify({type: "value", value: __value, book: __bookState, chapter: __chapterState});
})()
"""


def _build_code(script: str, seed: Mapping[str, Any]) -> str:
    seed_json = json.dumps(seed, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    script_json = json.dumps(script, ensure_ascii=True, allow_nan=False)
    return _PRELUDE.replace("__SEED__", seed_json).replace("__SCRIPT__", script_json)


def _extract_pending_from_error(exc: BaseException) -> str | None:
    marker = "__MINIREADER_LEGADO_RPC__"
    text = str(exc)
    index = text.find(marker)
    if index < 0:
        return None
    fragment = text[index + len(marker) :].splitlines()[0].strip()
    if fragment.startswith("{") and fragment.endswith("}"):
        return fragment
    # Some V8 errors append a source caret; find the balanced JSON prefix.
    depth = 0
    in_string = False
    escaped = False
    for pos, char in enumerate(fragment):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return fragment[: pos + 1]
    return None


def _read_pending(engine: Any, exc: BaseException | None = None) -> str | None:
    try:
        value = engine.eval("globalThis.__minireader_rpc_pending")
    except Exception:  # noqa: BLE001
        value = None
    if isinstance(value, str) and value.strip():
        return value
    if exc is not None:
        return _extract_pending_from_error(exc)
    return None


def _is_timeout_error(exc: BaseException) -> bool:
    name = exc.__class__.__name__.lower()
    text = str(exc).lower()
    return "timeout" in name or "timeout" in text or "terminated by timeout" in text


_RESULT_DOM_USE = re.compile(
    r"\bresult\s*\??\.\s*(?:select|selectFirst|getElements\w*|text|ownText|html|"
    r"outerHtml|attr|hasAttr|hasClass|eachText|val|hasText|data|size|isEmpty|"
    r"first|last|get|eq|toArray|nextElementSibling|previousElementSibling|"
    r"parent|children|sort|attributes)\b"
)

# Rules frequently pass the element to a helper or iterate it with forEach /
# a loop variable (``result.forEach(e => e.attr("href"))`` or
# ``$ = result; for (i in $) $[i].select(...)``).  In those forms there is no
# literal ``result.<method>`` call to match above, but the HTML result still
# has to be exposed as a Jsoup element collection.
_ANY_DOM_METHOD_USE = re.compile(
    r"\.\s*(?:select|selectFirst|getElements\w*|getAllElements|outerHtml|ownText|eachText|"
    r"hasAttr|hasClass|nextElementSibling|previousElementSibling|attributes|"
    r"attr|val|text|html|data)\s*\("
)


def _js_result_needs_dom(result: Any, script: str) -> bool:
    """Expose an HTML rule result as a Jsoup element when its JS uses DOM APIs."""
    script_text = str(script)
    # A script that explicitly parses ``result`` with Jsoup is asking for the
    # original HTML string (or raw collection entries), not a pre-wrapped
    # Jsoup element.  Auto-wrapping here also changes BeautifulSoup's
    # serialization order (attributes get sorted on re-parse), which breaks
    # positional attribute APIs such as ``attributes()[0]``.
    if re.search(r"Jsoup\s*\.\s*parse\s*\(\s*result\b", script_text):
        return False
    if (
        _RESULT_DOM_USE.search(script_text) is None
        and _ANY_DOM_METHOD_USE.search(script_text) is None
    ):
        return False
    if isinstance(result, str):
        return "<" in result and ">" in result
    if isinstance(result, (list, tuple)):
        if not result:
            # Empty Jsoup/Java list results still expose ``size()``,
            # ``isEmpty()`` and ``toArray()`` in Legado rule scripts.
            return True
        return any(
            isinstance(item, str) and "<" in item and ">" in item
            for item in result
        )
    return False


def _materialize_js_handles(value: Any, state: JSState) -> Any:
    """Turn element handles returned by Jsoup wrappers back into HTML."""
    if isinstance(value, str):
        element = state.elements.get(value)
        return _element_html(element) if element is not None else value
    if isinstance(value, list):
        return [_materialize_js_handles(item, state) for item in value]
    if isinstance(value, dict):
        return {key: _materialize_js_handles(item, state) for key, item in value.items()}
    return value


def _inline_js_library(source: Mapping[str, Any]) -> str:
    """Return executable source for the legacy inline ``jsLib`` field.

    Legado also stores declarative library manifests there (for example
    ``{"crypto": "https://cdn.../crypto-js.min.js"}``) or a ``<script src>``
    tag.  Those are descriptions of external assets, not JavaScript.  Feeding
    them to V8 turns every rule call into a syntax error before the rule even
    runs, so only real inline code is prepended.
    """
    for key in ("jsLib", "js"):
        value = source.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        text = value.strip()
        if text.startswith("{"):
            try:
                manifest = json.loads(text)
            except (ValueError, TypeError):
                manifest = None
            if isinstance(manifest, Mapping):
                continue
        if text.startswith("<"):
            bodies = re.findall(
                r"<script(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script\s*>",
                text,
                flags=re.IGNORECASE | re.DOTALL,
            )
            if not bodies:
                continue
            return "\n".join(bodies)
        if text.lower().startswith(("http://", "https://")) and "\n" not in text:
            continue
        return value
    return ""


def eval_js(
    script: str,
    *,
    result: Any = "",
    base_url: str = "",
    baseUrl: str | None = None,
    key: str = "",
    page: int = 1,
    src: str = "",
    variables: Mapping[str, Any] | None = None,
    source: Mapping[str, Any] | None = None,
    state: JSState | None = None,
    http_client: Any = None,
    timeout_sec: float = JS_TIMEOUT_SECONDS,
    engine_factory: Any = _AUTO_FACTORY,
    _login_initializing: bool = False,
) -> Any:
    """Execute *script* in an isolated V8 context with Legado JS bindings.

    The return value is JSON-converted to Python (``undefined`` becomes
    ``None``).  Host-side helpers route through *http_client* and *state*; no
    filesystem, process, ``require`` or Java reflection APIs are exposed.
    """
    actual_factory = _resolve_engine_factory(engine_factory)
    if not js_engine_available(actual_factory):
        raise ChannelError(
            JS_RUNTIME_UNAVAILABLE_MESSAGE, "unsupported_js", "legado"
        )
    try:
        timeout = float(timeout_sec)
    except (TypeError, ValueError):
        timeout = JS_TIMEOUT_SECONDS
    if not math.isfinite(timeout) or timeout <= 0:
        raise ChannelError("JS 执行超时时间无效", "js_error", "legado")
    try:
        page_value: Any = int(page)
    except (TypeError, ValueError):
        page_value = page
    js_state = build_js_state(source, state)
    effective_base = base_url if baseUrl is None else baseUrl
    if not _login_initializing and not js_state.login_bootstrapped and isinstance(source, Mapping):
        login_code = str(source.get("loginCheckJs") or "")
        # Only run initializers that explicitly publish a reusable JS helper;
        # ordinary login-check scripts may hit the network and belong to an
        # explicit login flow, not to every rule evaluation.
        publishes_helper = any(
            marker in login_code
            for marker in ('java.put("util"', "java.put('util'", "java.put(`util`")
        )
        if publishes_helper and login_code.strip():
            js_state.login_bootstrapped = True
            try:
                eval_js(
                    login_code,
                    base_url=str(effective_base or ""),
                    source=source,
                    state=js_state,
                    http_client=http_client,
                    timeout_sec=timeout,
                    engine_factory=actual_factory,
                    _login_initializing=True,
                )
            except Exception as exc:  # noqa: BLE001 - rule call reports its own error
                logger.debug("Legado 登录脚本初始化失败：%s", exc)
    vars_seed: dict[str, Any] = {
        "result": _jsonable(result),
        "baseUrl": str(effective_base or ""),
        "key": str(key or ""),
        "page": page_value,
        "src": str(src or ""),
    }
    if isinstance(variables, Mapping):
        for name, value in variables.items():
            if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", str(name)):
                vars_seed[str(name)] = _jsonable(value)
    if isinstance(js_state.book, Mapping) and js_state.book:
        vars_seed["book"] = _jsonable(js_state.book)
    if isinstance(js_state.chapter, Mapping) and js_state.chapter:
        vars_seed["chapter"] = _jsonable(js_state.chapter)
        # Legado's rule runtime exposes the current chapter title directly as
        # ``title`` in addition to ``chapter.title``.  Older sources use it in
        # cache keys inside ruleContent JS.
        if "title" in js_state.chapter:
            vars_seed["title"] = _jsonable(js_state.chapter.get("title"))
    if isinstance(js_state.book, Mapping) and js_state.book:
        if "title" not in vars_seed and "name" in js_state.book:
            vars_seed["title"] = _jsonable(js_state.book.get("name"))
        if "author" in js_state.book:
            vars_seed["author"] = _jsonable(js_state.book.get("author"))
    script_text = "" if script is None else str(script)
    # Book sources keep shared helpers (signing, decoding, URL builders...)
    # in ``jsLib``.  Legado evaluates the library once in the same global
    # scope, so rule scripts may call its functions directly.  Each sandbox
    # evaluation starts a fresh isolate here; prepend the library to the
    # evaluated program so declarations are visible to the rule script.
    if isinstance(source, Mapping):
        library_text = _inline_js_library(source)
    else:
        library_text = ""
    combined_script = (
        f"{library_text}\n;\n{script_text}" if library_text.strip() else script_text
    )
    # Rhino (Legado's JS runtime) tolerates source scripts that shadow an
    # injected rule variable with ``let key = ...key``.  V8 puts the RHS in
    # the temporal dead zone and throws.  Keeping these declarations
    # function-scoped restores the legacy behaviour without touching ordinary
    # block-local variables with other names.
    combined_script = re.sub(
        r"(?m)^([ \t]*)(?:let|const)(\s+)(key|iv|page|result|baseUrl|source|book)(\s*=)",
        r"\1var\2\3\4",
        combined_script,
    )
    rpc_log: list[dict[str, Any]] = []
    frozen_now_ms = int(time.time() * 1000)
    random_seed = ((time.time_ns() ^ frozen_now_ms) & 0xFFFFFFFF) or 1
    for cache_key, expires_at in list(js_state.cache_expiry.items()):
        if expires_at <= time.time() or cache_key not in js_state.cache:
            js_state.cache_expiry.pop(cache_key, None)
            if expires_at <= time.time():
                js_state.cache.pop(cache_key, None)
    # State-mutating RPCs (source.putVariable / replaceVariable, cache, ...)
    # must not leak from one replay round into the next while the engine is
    # still discovering pending host calls.  Otherwise a script that skips or
    # adds calls after mutating state replays a different call sequence and
    # trips the deterministic RPC log.  Every round starts from the same
    # snapshot; effects are committed to the JSState once evaluation succeeds.
    replay_state_fields = (
        "java_values", "source_variables", "source_info",
        "book_variables", "cookies", "cache", "files", "logs",
    )
    replay_state_base = {
        name: copy.deepcopy(getattr(js_state, name)) for name in replay_state_fields
    }
    replay_mutating_kinds = frozenset({
        "java.put", "java.log", "java.toast", "java.openUrl",
        "java.downloadFile", "source.put", "source.putVariable",
        "source.replaceVariable", "source.putLoginHeader",
        "source.putLoginInfo", "source.removeLoginHeader",
        "source.removeLoginInfo", "book.putVariable", "cookie.set",
        "cookie.remove", "cookie.replace", "cache.put", "cache.remove",
    })

    with js_state.lock:
        js_state.elements.clear()
        js_state.next_element_id = 0
        js_state.element_index.clear()
        dom_result_handles: list[str] | None = None
        if _js_result_needs_dom(result, script):
            if isinstance(result, (list, tuple)):
                dom_result_handles = _rpc_jsoup("jsoup.parse_many", [result], js_state)
            else:
                dom_result_handles = _rpc_jsoup("jsoup.parse", [result], js_state)
        for _round in range(_MAX_ROUNDS):
            for name, value in replay_state_base.items():
                setattr(js_state, name, copy.deepcopy(value))
            seed = {
                "vars": vars_seed,
                "rpcLog": rpc_log,
                "javaVars": _jsonable(js_state.java_values),
                "sourceVariables": _jsonable(js_state.source_variables),
                "sourceKey": str(js_state.source_key or ""),
                "sourceInfo": _jsonable(js_state.source_info),
                "bookVariables": _jsonable(js_state.book_variables),
                "nowMs": frozen_now_ms,
                "randomSeed": random_seed,
                "cookies": _jsonable(js_state.cookies),
                "files": _jsonable(js_state.files),
                "cache": _jsonable(js_state.cache),
                "cacheExpiry": {
                    str(cache_key): int(expires_at * 1000)
                    for cache_key, expires_at in js_state.cache_expiry.items()
                },
                "domResultHandles": dom_result_handles,
                "loginInit": _login_initializing,
            }
            code = _build_code(combined_script, seed)
            _ENGINE_LOCK.acquire()
            engine = None
            try:
                try:
                    engine = _new_engine(actual_factory)
                except ChannelError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise ChannelError(
                        f"无法初始化 JS 运行时：{exc}", "js_error", "legado"
                    ) from exc
                raw: Any = None
                pending: str | None = None
                caught: BaseException | None = None
                try:
                    try:
                        raw = engine.eval(code, timeout_sec=timeout)
                    except TypeError as exc:
                        if "timeout" not in str(exc).lower():
                            raise
                        raw = engine.eval(code)
                except Exception as exc:  # noqa: BLE001
                    caught = exc
                    pending = _read_pending(engine, exc)
                    if not pending:
                        if isinstance(exc, ChannelError):
                            raise
                        if _is_timeout_error(exc):
                            raise ChannelError(
                                f"JS 执行超时（超过 {timeout:g} 秒）",
                                "js_error",
                                "legado",
                            ) from exc
                        text = str(exc) or exc.__class__.__name__
                        raise ChannelError(
                            f"JS 执行失败：{text[:400]}", "js_error", "legado"
                        ) from exc
                if pending is None and caught is None:
                    pending = _read_pending(engine)
                if pending:
                    try:
                        request = json.loads(pending)
                    except (ValueError, TypeError) as exc:
                        raise ChannelError(
                            "JS 宿主调用格式无效", "js_error", "legado"
                        ) from exc
                    if not isinstance(request, Mapping):
                        raise ChannelError("JS 宿主调用格式无效", "js_error", "legado")
                    kind = str(request.get("kind") or "")
                    request_args = request.get("args")
                    if not isinstance(request_args, list):
                        request_args = []
                    try:
                        outcome = _handle_rpc(
                            kind,
                            request_args,
                            http_client=http_client,
                            state=js_state,
                            base_url=str(effective_base or ""),
                        )
                    except ChannelError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        raise ChannelError(
                            f"JS 宿主调用失败：{exc}", "js_error", "legado"
                        ) from exc
                    rpc_log.append(
                        {
                            "kind": kind,
                            "args": request_args,
                            "result": _jsonable(outcome),
                        }
                    )
                    continue
                try:
                    envelope = json.loads(str(raw))
                except (ValueError, TypeError) as exc:
                    raise ChannelError(
                        "JS 返回值无法序列化", "js_error", "legado"
                    ) from exc
                if not isinstance(envelope, Mapping):
                    raise ChannelError("JS 返回值格式无效", "js_error", "legado")
                for entry in rpc_log:
                    if entry.get("kind") in replay_mutating_kinds:
                        _handle_rpc(
                            str(entry.get("kind")),
                            list(entry.get("args") or []),
                            http_client=http_client,
                            state=js_state,
                            base_url=str(effective_base or ""),
                        )
                if envelope.get("type") == "undefined":
                    return None
                book_state = envelope.get("book")
                if isinstance(book_state, Mapping) and isinstance(js_state.book, dict):
                    js_state.book.update(_jsonable(book_state))
                chapter_state = envelope.get("chapter")
                if isinstance(chapter_state, Mapping) and isinstance(js_state.chapter, dict):
                    js_state.chapter.update(_jsonable(chapter_state))
                return _materialize_js_handles(envelope.get("value"), js_state)
            finally:
                try:
                    if engine is not None:
                        _close_engine(engine)
                finally:
                    _ENGINE_LOCK.release()
        raise ChannelError("JS 脚本宿主调用次数过多", "js_error", "legado")


__all__ = [
    "JS_RUNTIME_UNAVAILABLE_MESSAGE",
    "JSState",
    "JS_TIMEOUT_SECONDS",
    "build_js_state",
    "eval_js",
    "js_engine_available",
    "js_engine_override",
]
