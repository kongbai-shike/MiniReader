"""Legado-compatible book source rule engine (pure Python with optional V8 JS).

Supported subset
----------------
* URL templates with ``{{key}}`` / ``{{page}}`` and trailing request options
  (method, body, headers, charset).
* Default ``class.xxx@a@href`` style rules with index / exclusion suffixes,
  attribute and text modifiers, ``||`` fallbacks and ``&&`` concatenation.
* Standard CSS selectors, a practical XPath subset (via lxml), JSONPath rules
  starting with ``$`` and ``##regex##replacement`` cleanup.
* Search, book info, table of contents pagination and chapter content pages.

Rules using ``@js:`` / ``<js>`` / complex ``{{ ... }}`` expressions are run in
the sandboxed bridge in :mod:`.legado_js`.  When the optional JS runtime is
missing those rules fail with a clear ``unsupported_js`` error.
"""

from __future__ import annotations

import copy
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Mapping

from .channels.base import ChannelError
from .models import OnlineBookMeta, OnlineChapter
from . import legado_js as _legado_js

try:  # BeautifulSoup is available in the bundled environment; keep a clear error otherwise.
    from bs4 import BeautifulSoup, NavigableString, Tag
except Exception:  # pragma: no cover - graceful alternative
    BeautifulSoup = None  # type: ignore[assignment]
    NavigableString = ()  # type: ignore[assignment]
    Tag = ()  # type: ignore[assignment]

_JS_RE = re.compile(r"@js\s*:|<js(?:\s|>)", re.IGNORECASE)
_JS_TAG_RE = re.compile(r"<js(?:\s[^>]*)?>(.*?)</js\s*>", re.IGNORECASE | re.DOTALL)
_JS_OPEN_RE = re.compile(r"<js(?:\s[^>]*)?>", re.IGNORECASE)
_INLINE_TEMPLATE_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_INLINE_JS_CHAIN_RE = re.compile(r"^(.*?)\{\{\s*([^{}]+?)\s*\}\}$", re.DOTALL)
_SIMPLE_TEMPLATE_NAMES = frozenset({"key", "page", "page-1"})
_RULE_FIELDS = (
    "searchUrl", "ruleSearch", "ruleBookInfo", "ruleToc", "ruleContent",
)
_ATTRS = {"text", "textNodes", "ownText", "html", "href", "src", "content", "value"}


def js_engine_available() -> bool:
    """Return whether the optional JS engine can execute source scripts now."""
    return bool(_legado_js.js_engine_available())


def eval_js(script: str, **kwargs: Any) -> Any:
    """Module-level delegation seam used by rule evaluation and tests."""
    return _legado_js.eval_js(script, **kwargs)


def _inline_template_has_js(text: str) -> bool:
    return any(
        match.group(1).strip() not in _SIMPLE_TEMPLATE_NAMES
        for match in _INLINE_TEMPLATE_RE.finditer(str(text or ""))
    )


def _inline_js_chain_parts(core: str) -> tuple[str, str] | None:
    """Split a value-producing ``prefix@{{ expression }}`` rule chain.

    A template embedded in a selector (for example ``a[href="{{id}}"]``) is
    not a value chain and returns ``None`` so the selector-expansion path can
    handle it.
    """
    match = _INLINE_JS_CHAIN_RE.match(core.strip())
    if match is None:
        return None
    prefix = match.group(1).strip()
    if prefix.endswith("@"):
        prefix = prefix[:-1].rstrip()
    return prefix, match.group(2).strip()


def _text_has_js(value: str) -> bool:
    return bool(_JS_RE.search(value) or _inline_template_has_js(value))


def _ensure_js_runtime() -> None:
    if not js_engine_available():
        raise ChannelError(
            _legado_js.JS_RUNTIME_UNAVAILABLE_MESSAGE, "unsupported_js", "legado"
        )


def _js_state_for(
    source: Mapping[str, Any] | None, js_state: Any = None
) -> Any:
    return _legado_js.build_js_state(source, js_state)


def _js_call(
    script: str,
    *,
    result: Any,
    base_url: str,
    source: Mapping[str, Any] | None,
    js_state: Any,
    http_client: Any,
    key: str = "",
    page: int = 1,
) -> Any:
    _ensure_js_runtime()
    return eval_js(
        script,
        result=result,
        base_url=base_url,
        key=str(key or ""),
        page=int(page),
        source=source,
        state=js_state,
        http_client=http_client,
    )


def _js_value_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return "\n".join(part for part in (_js_value_text(item) for item in value) if part)
    if isinstance(value, Mapping):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _js_value_values(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _fallback_precedes_js(rule: str) -> bool:
    """True for ``python_part || @js:...`` style fallbacks.

    A ``||`` before the first JS marker separates ordinary rule alternatives;
    only the alternative containing JS should be sent to the JS bridge.
    ``||`` inside a JS expression is not affected because the JS marker comes
    first there.
    """
    marker = _JS_RE.search(rule)
    if marker is None:
        return False
    return rule.find("||", 0, marker.start()) != -1


def source_uses_js(source: Mapping[str, Any]) -> bool:
    """Return True if any executable rule field of *source* uses JavaScript."""
    if not isinstance(source, Mapping):
        return False
    for key in _RULE_FIELDS:
        if key in source and _contains_js(source.get(key)):
            return True
    return False


def _contains_js(value: Any) -> bool:
    # Capability detection follows explicit executable JS markers only.  Plain
    # ``{{...}}`` templates are common for URL placeholders (including JSON
    # path lookups) and are not a reliable signal that a script runtime is
    # required; they are still evaluated by the JS path at runtime when a
    # complex expression is present.
    if isinstance(value, str):
        return bool(_JS_RE.search(value))
    if isinstance(value, Mapping):
        return any(_contains_js(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_js(v) for v in value)
    return False


def _source_base(source: Mapping[str, Any]) -> str:
    return str(source.get("bookSourceUrl") or "").strip()


def _is_http_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def _abs_url(raw: Any, base_url: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("//"):
        scheme = urllib.parse.urlsplit(base_url).scheme or "https"
        text = f"{scheme}:{text}"
    resolved = urllib.parse.urljoin(base_url or "", text)
    return resolved if _is_http_url(resolved) else ""


@dataclass
class RequestSpec:
    url: str
    method: str = "GET"
    body: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    charset: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "method": self.method,
            "body": self.body,
            "headers": dict(self.headers),
            "charset": self.charset,
        }


def _split_template_options(template: str) -> tuple[str, dict[str, Any]]:
    """Split ``url,{"method":...}`` safely (JSON options must parse)."""
    text = template.strip()
    positions = [m.start() for m in re.finditer(r",\s*\{", text)]
    for pos in positions:
        comma = text.find(",", pos)
        option_text = text[comma + 1 :].strip()
        try:
            options = json.loads(option_text)
        except Exception:
            continue
        if isinstance(options, dict):
            return text[:comma].strip(), options
    return text, {}


def _evaluate_js_template(
    text: str,
    *,
    key: str,
    page: int,
    base_url: str,
    source: Mapping[str, Any] | None,
    js_state: Any,
    http_client: Any,
) -> str:
    state = _js_state_for(source, js_state)

    def call(script: str) -> str:
        value = _js_call(
            script,
            result="",
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
        )
        return _js_value_text(value)

    stripped = text.strip()
    directive = re.match(r"(?is)^@js\s*:\s*(.*)$", stripped)
    if directive:
        return call(directive.group(1))
    updated = _JS_TAG_RE.sub(lambda match: call(match.group(1)), text)
    if _inline_template_has_js(updated):
        updated = _INLINE_TEMPLATE_RE.sub(
            lambda match: call(match.group(1))
            if match.group(1).strip() not in _SIMPLE_TEMPLATE_NAMES
            else match.group(0),
            updated,
        )
    return updated


def _render_template(
    text: str,
    *,
    key: str,
    page: int,
    charset: str,
    is_url: bool,
    base_url: str = "",
    source: Mapping[str, Any] | None = None,
    js_state: Any = None,
    http_client: Any = None,
) -> str:
    try:
        enc = charset or "utf-8"
        encoded_key = urllib.parse.quote(str(key), safe="", encoding=enc, errors="strict")
        # Validate encoding early even when key is empty.
        "".encode(enc)
    except (LookupError, UnicodeEncodeError) as exc:
        raise ChannelError(f"书源字符集无效：{exc}", "invalid_source") from exc
    page_text = str(int(page))

    def replace(match: re.Match[str]) -> str:
        name = match.group(1).strip()
        if name == "key":
            return encoded_key
        if name == "page":
            return page_text
        if name == "page-1":
            return str(max(0, int(page) - 1))
        return match.group(0)

    rendered = re.sub(r"\{\{\s*([^{}]+?)\s*\}\}", replace, text or "")
    if _JS_RE.search(rendered) or _inline_template_has_js(rendered):
        return _evaluate_js_template(
            rendered,
            key=key,
            page=int(page),
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
        )
    return rendered


def build_request(
    template_url: str,
    base_url: str,
    *,
    key: str = "",
    page: int = 1,
    source: Mapping[str, Any] | None = None,
    js_state: Any = None,
    http_client: Any = None,
) -> RequestSpec:
    """Build an HTTP request from a Legado URL template.

    The template may carry trailing JSON options such as
    ``{"method":"POST","body":"q={{key}}","headers":{...},"charset":"gbk"}``.
    Relative URLs are resolved against *base_url* and only http/https are kept.
    """
    url_template, options = _split_template_options(str(template_url or ""))
    if not url_template:
        raise ChannelError("书源请求地址为空", "invalid_url")
    charset = str(options.get("charset") or "").strip()
    rendered_url = _render_template(
        url_template,
        key=key,
        page=page,
        charset=charset,
        is_url=True,
        base_url=base_url,
        source=source,
        js_state=js_state,
        http_client=http_client,
    ).strip()
    if rendered_url.startswith("//"):
        scheme = urllib.parse.urlsplit(base_url).scheme or "https"
        rendered_url = f"{scheme}:{rendered_url}"
    rendered_url = urllib.parse.urljoin(base_url or "", rendered_url)
    if not _is_http_url(rendered_url):
        raise ChannelError(f"不支持的请求地址：{rendered_url}", "invalid_url")
    method = str(options.get("method") or "GET").upper()
    if method not in ("GET", "POST"):
        raise ChannelError(f"不支持的请求方法：{method}", "invalid_method")
    body_raw = options.get("body")
    body = None
    if body_raw is not None:
        body = _render_template(
            str(body_raw),
            key=key,
            page=page,
            charset=charset,
            is_url=False,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
        )
    raw_headers = options.get("headers")
    headers: dict[str, str] = {}
    if isinstance(raw_headers, Mapping):
        headers = {}
        for header_key, header_value in raw_headers.items():
            value_text = str(header_value)
            if _JS_RE.search(value_text) or "{{" in value_text:
                value_text = _render_template(
                    value_text,
                    key=key,
                    page=page,
                    charset=charset,
                    is_url=False,
                    base_url=base_url,
                    source=source,
                    js_state=js_state,
                    http_client=http_client,
                )
            headers[str(header_key)] = value_text
    if method == "POST" and body is not None and not any(k.lower() == "content-type" for k in headers):
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    return RequestSpec(url=rendered_url, method=method, body=body, headers=headers, charset=charset)


# ---------------------------------------------------------------------------
# text and regex helpers
# ---------------------------------------------------------------------------

def _clean_text(text: str) -> str:
    value = str(text or "").replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t\f\v]+", " ", line).strip() for line in value.split("\n")]
    result = "\n".join(lines)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()


def _split_cleanup(rule: str) -> tuple[str, str, str, bool]:
    """Return ``(core, pattern, replacement, first_only)``."""
    text = rule.strip()
    idx = text.find("##")
    if idx < 0:
        return text, "", "", False
    core = text[:idx]
    cleanup = text[idx + 2 :]
    first_only = cleanup.endswith("###")
    if first_only:
        cleanup = cleanup[:-3]
    elif cleanup.endswith("##"):
        # Legado's canonical form is ``##pattern##replacement##`` (the final
        # delimiter is optional for a pattern-only rule as well).
        cleanup = cleanup[:-2]
    if "##" in cleanup:
        pattern, replacement = cleanup.split("##", 1)
    else:
        pattern, replacement = cleanup, ""
    return core, pattern, replacement, first_only


def _apply_cleanup(text: str, pattern: str, replacement: str, first_only: bool) -> str:
    if not pattern:
        return text
    try:
        regex = re.compile(pattern, re.DOTALL)
    except re.error as exc:
        raise ChannelError(f"书源清理正则无效：{exc}", "invalid_rule") from exc

    def repl(match: re.Match[str]) -> str:
        if not replacement:
            return ""
        try:
            return match.expand(replacement)
        except (re.error, IndexError):
            return replacement

    return regex.sub(repl, text, count=1 if first_only else 0)


def apply_replace_regex(text: str, spec: Any) -> str:
    """Apply Legado ``replaceRegex`` rules.

    Rules may be separated by newlines or by ``|`` when the next rule starts
    with ``##``.  A single rule is written as ``##pattern##replacement##``;
    a trailing ``###`` on a pattern-only rule limits it to the first match.
    """
    if not isinstance(spec, str) or not spec.strip():
        return text
    result = text
    items: list[str] = []
    for line in spec.splitlines():
        items.extend(re.split(r"\|\s*(?=##)", line))
    for item in items:
        item = item.strip()
        if not item or "##" not in item:
            continue
        _core, pattern, replacement, first_only = _split_cleanup(item)
        if pattern:
            result = _apply_cleanup(result, pattern, replacement, first_only)
    return result


# ---------------------------------------------------------------------------
# DOM / JSON extraction
# ---------------------------------------------------------------------------

def _parse_html(text: str) -> Any:
    if BeautifulSoup is None:
        raise ChannelError("缺少 HTML 解析依赖（beautifulsoup4）", "parse_error")
    try:
        return BeautifulSoup(text or "", "html.parser")
    except Exception as exc:  # noqa: BLE001
        raise ChannelError(f"HTML 解析失败：{exc}", "parse_error") from exc


def _parse_root(text: str, *, prefer_json: bool = False) -> Any:
    if prefer_json:
        try:
            return json.loads(text.lstrip("\ufeff").strip())
        except (ValueError, TypeError) as exc:
            raise ChannelError(f"响应不是合法 JSON：{exc}", "invalid_json") from exc
    stripped = (text or "").lstrip("\ufeff").strip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            return json.loads(stripped)
        except Exception as exc:
            raise ChannelError(f"响应不是合法 JSON：{exc}", "invalid_json") from exc
    return _parse_html(text)


def _tag_text(node: Any) -> str:
    if isinstance(node, str):
        return node
    if BeautifulSoup is not None and isinstance(node, NavigableString):
        return str(node)
    if hasattr(node, "get_text"):
        try:
            return str(node.get_text())
        except Exception:
            return str(node)
    if isinstance(node, Mapping):
        return json.dumps(node, ensure_ascii=False)
    if node is None:
        return ""
    return str(node)


def _node_value(node: Any, modifier: str | None) -> Any:
    if modifier is None:
        return node
    if isinstance(node, Mapping):
        if modifier == "text":
            for key in ("text", "name", "title", "content"):
                value = node.get(key)
                if value is not None and str(value) != "":
                    return value
            return ""
        if modifier in ("textNodes", "ownText"):
            return "\n".join(str(value) for value in node.values() if value is not None)
        if modifier == "html":
            return json.dumps(node, ensure_ascii=False)
        return node.get(modifier, "")
    if isinstance(node, str):
        return node if modifier in ("text", "textNodes") else node if modifier == "html" else ""
    if BeautifulSoup is not None and isinstance(node, NavigableString):
        return str(node)
    if hasattr(node, "get"):
        if modifier == "text":
            return node.get_text()
        if modifier == "textNodes":
            # ``Tag.strings`` recursively yields every descendant text node
            # without separators.  Legado keeps text nodes line-separated so
            # that paragraphs joined with ``<br>`` do not run together.
            find_all = getattr(node, "find_all", None)
            if callable(find_all):
                parts = [str(s).strip() for s in find_all(string=True)]
            else:
                parts = [str(s).strip() for s in getattr(node, "strings", [])]
            return "\n".join(part for part in parts if part)
        if modifier == "ownText":
            return "".join(
                str(child) for child in getattr(node, "children", [])
                if BeautifulSoup is not None and isinstance(child, NavigableString)
            )
        if modifier == "html":
            return str(node)
        value = node.get(modifier)
        return "" if value is None else value
    return ""


def _split_suffix(segment: str) -> tuple[str, list[str], tuple[int, ...] | None]:
    core = segment
    exclusions: list[str] = []
    indices: tuple[int, ...] | None = None
    while True:
        match = re.search(r"!([-\d:]+)$", core)
        if not match:
            break
        exclusions.insert(0, match.group(1))
        core = core[: match.start()]
    # Legado's default-rule suffix supports a single index (``.0`` /
    # ``.-1``) and a colon-separated sequence of signed indices
    # (``.1:2:3`` / ``.0:-1``).  Multiple dots belong to real class selectors
    # such as ``class.book.top`` and must not be consumed here.
    multi = re.search(r"^(.+?)\.([+-]?\d+(?::[+-]?\d+)+)$", core)
    if multi:
        core = multi.group(1)
        indices = tuple(int(part) for part in multi.group(2).split(":"))
        return core, exclusions, indices
    single = re.search(r"^(.+?)\.([+-]?\d+)$", core)
    if single:
        core = single.group(1)
        indices = (int(single.group(2)),)
    return core, exclusions, indices


def _apply_slice(
    values: list[Any],
    exclusions: list[str],
    index: int | tuple[int, ...] | list[int] | None,
) -> list[Any]:
    total = len(values)
    excluded: set[int] = set()
    for token in exclusions:
        # In the default (JSOUP) syntax ``!`` is followed by individual
        # indexes separated by colons: ``li!0:1:2`` excludes indexes 0, 1, 2.
        for part in token.split(":"):
            try:
                number = int(part)
            except ValueError:
                continue
            resolved = number if number >= 0 else total + number
            if 0 <= resolved < total:
                excluded.add(resolved)
    result = [value for i, value in enumerate(values) if i not in excluded]
    if index is None:
        return result
    if isinstance(index, int):
        requested = (index,)
    else:
        requested = tuple(index)
    selected: list[Any] = []
    for raw in requested:
        try:
            position = int(raw)
        except (TypeError, ValueError):
            continue
        if -len(result) <= position < len(result):
            selected.append(result[position])
    return selected


def _select_nodes(current: list[Any], core: str) -> list[Any]:
    if not core or core == "children":
        if core == "children":
            result: list[Any] = []
            for node in current:
                children = getattr(node, "children", None)
                if children is None:
                    continue
                result.extend(child for child in children if isinstance(child, Tag))
            return result
        return list(current)
    if core.startswith("text."):
        needle = core[5:]
        collected: list[Any] = []
        for root in current:
            found_before = len(collected)
            get_all = getattr(root, "find_all", None)
            if callable(get_all):
                try:
                    for text_node in get_all(string=True):
                        if needle not in str(text_node):
                            continue
                        parent = getattr(text_node, "parent", None)
                        if isinstance(parent, Tag) and parent not in collected:
                            collected.append(parent)
                except Exception:
                    pass
            if (
                len(collected) == found_before
                and isinstance(root, Tag)
                and needle in root.get_text()
            ):
                collected.append(root)
        return collected
    css = core
    if core.startswith("class."):
        classes = [part for part in re.split(r"[.\s]+", core[6:]) if part]
        if not classes:
            css = ""
        else:
            # Default-rule chains such as ``class.book.tag.a`` combine a
            # class selector with an explicit descendant tag selector.  A
            # plain ``class.foo.bar`` still means the two classes on one tag.
            parts = [f".{classes[0]}"]
            pos = 1
            while pos < len(classes):
                token = classes[pos]
                if token in ("tag", "class", "id") and pos + 1 < len(classes):
                    value = classes[pos + 1]
                    parts.append(f" {value}" if token == "tag" else (f".{value}" if token == "class" else f"#{value}"))
                    pos += 2
                    continue
                parts.append(f".{token}")
                pos += 1
            css = "".join(parts)
    elif core.startswith("id."):
        parts = [part for part in re.split(r"[.\s]+", core[3:]) if part]
        if parts:
            out = [f"#{parts[0]}"]
            pos = 1
            while pos < len(parts):
                token = parts[pos]
                if token in ("tag", "class", "id") and pos + 1 < len(parts):
                    value = parts[pos + 1]
                    out.append(f" {value}" if token == "tag" else (f".{value}" if token == "class" else f"#{value}"))
                    pos += 2
                    continue
                out.append(f".{token}")
                pos += 1
            css = "".join(out)
        else:
            css = ""
    elif core.startswith("tag."):
        parts = [part for part in core[4:].split() if part]
        css = parts[0] + "".join("." + p for p in parts[1:]) if parts else ""
    if not css:
        return list(current)
    result = []
    for root in current:
        select = getattr(root, "select", None)
        if not callable(select):
            continue
        try:
            result.extend(select(css))
        except Exception as exc:  # noqa: BLE001
            raise ChannelError(f"书源选择器无效：{core!r} ({exc})", "invalid_rule") from exc
    return result


def _jsonpath_values(root: Any, expr: str) -> list[Any]:
    """Small JSONPath evaluator covering common Legado expressions."""
    text = expr.strip()
    if not text.startswith("$"):
        return []
    if isinstance(root, str):
        try:
            root = json.loads(root)
        except Exception:
            return []
    tokens: list[tuple[str, Any]] = []
    i = 1
    length = len(text)
    while i < length:
        if text[i] == ".":
            if i + 1 < length and text[i + 1] == ".":
                i += 2
                start = i
                while i < length and (text[i].isalnum() or text[i] in "_-"):
                    i += 1
                key = text[start:i]
                if not key:
                    raise ChannelError(f"JSONPath 表达式无效：{expr}", "invalid_rule")
                tokens.append(("recursive", key))
            else:
                i += 1
                if i < length and text[i] == "*":
                    tokens.append(("wildcard", None))
                    i += 1
                else:
                    start = i
                    while i < length and (text[i].isalnum() or text[i] in "_-"):
                        i += 1
                    key = text[start:i]
                    if not key:
                        raise ChannelError(f"JSONPath 表达式无效：{expr}", "invalid_rule")
                    tokens.append(("key", key))
        elif text[i] == "[":
            end = text.find("]", i)
            if end < 0:
                raise ChannelError(f"JSONPath 表达式无效：{expr}", "invalid_rule")
            inner = text[i + 1 : end].strip()
            i = end + 1
            if inner == "*":
                tokens.append(("wildcard", None))
            elif inner.startswith(("'", '"')) and inner.endswith(inner[0]):
                tokens.append(("key", inner[1:-1]))
            else:
                try:
                    tokens.append(("index", int(inner)))
                except ValueError as exc:
                    raise ChannelError(f"JSONPath 表达式无效：{expr}", "invalid_rule") from exc
        elif text[i].isspace():
            i += 1
        else:
            raise ChannelError(f"JSONPath 表达式无效：{expr}", "invalid_rule")

    current: list[Any] = [root]

    def descend(node: Any, key: str, output: list[Any]) -> None:
        if isinstance(node, Mapping):
            for k, value in node.items():
                if str(k) == key:
                    output.append(value)
                descend(value, key, output)
        elif isinstance(node, list):
            for value in node:
                descend(value, key, output)

    for kind, arg in tokens:
        nxt: list[Any] = []
        if kind == "key":
            for node in current:
                if isinstance(node, Mapping) and arg in node:
                    nxt.append(node[arg])
                elif isinstance(node, list):
                    for item in node:
                        if isinstance(item, Mapping) and arg in item:
                            nxt.append(item[arg])
        elif kind == "wildcard":
            for node in current:
                if isinstance(node, Mapping):
                    nxt.extend(node.values())
                elif isinstance(node, (list, tuple)):
                    nxt.extend(node)
        elif kind == "index":
            for node in current:
                if isinstance(node, (list, tuple)):
                    try:
                        nxt.append(node[arg])
                    except IndexError:
                        pass
        elif kind == "recursive":
            for node in current:
                descend(node, str(arg), nxt)
        current = nxt
    return current


def _xpath_values(root: Any, expr: str) -> list[Any]:
    try:
        from lxml import html as lxml_html  # type: ignore
    except Exception as exc:  # pragma: no cover
        raise ChannelError("缺少 XPath 解析依赖（lxml）", "parse_error") from exc
    markup = str(root) if not isinstance(root, str) else root
    if markup.lstrip().startswith("<!DOCTYPE") or "<html" in markup[:500].lower():
        try:
            tree = lxml_html.fromstring(markup)
        except Exception:
            try:
                tree = lxml_html.document_fromstring(markup)
            except Exception as exc:  # noqa: BLE001
                raise ChannelError(f"XPath HTML 解析失败：{exc}", "parse_error") from exc
    else:
        try:
            tree = lxml_html.fragment_fromstring(markup, create_parent="div")
        except Exception:
            try:
                tree = lxml_html.document_fromstring(markup)
            except Exception as exc:  # noqa: BLE001
                raise ChannelError(f"XPath HTML 解析失败：{exc}", "parse_error") from exc
    try:
        result = tree.xpath(expr)
    except Exception as exc:  # noqa: BLE001
        raise ChannelError(f"XPath 表达式无效：{expr} ({exc})", "invalid_rule") from exc
    if not isinstance(result, list):
        return [result]
    values: list[Any] = []
    for item in result:
        if hasattr(item, "text_content"):
            values.append(item.text_content())
        else:
            values.append(str(item))
    return values


def _eval_rule_values(root: Any, rule: str) -> list[Any]:
    core, _pattern, _replacement, _first = _split_cleanup(str(rule or ""))
    core = core.strip()
    if not core:
        return []
    if core.startswith("@XPath:"):
        return _xpath_values(root, core[len("@XPath:") :].strip())
    if core.startswith("//") or core.startswith("(//"):
        return _xpath_values(root, core)
    if core.startswith("$"):
        return _jsonpath_values(root, core)

    # '%' in some default rules separates alternative attributes; treat as harmless separator.
    segments = core.split("@")
    current: list[Any] = [root]
    for pos, raw_segment in enumerate(segments):
        segment = raw_segment.strip()
        if not segment:
            continue
        final = pos == len(segments) - 1
        if final and segment in _ATTRS:
            current = [_node_value(node, segment) for node in current]
            break
        # An attribute extraction can be final in any segment; a plain token such as
        # 'href' should not be re-interpreted as a CSS tag.
        core_seg, exclusions, index = _split_suffix(segment)
        if core_seg in _ATTRS:
            current = _apply_slice(
                [_node_value(node, core_seg) for node in current], exclusions, index
            )
            continue
        if core_seg.startswith("$"):
            next_current: list[Any] = []
            for node in current:
                next_current.extend(_jsonpath_values(node, core_seg))
            current = _apply_slice(next_current, exclusions, index)
            continue
        if core_seg.startswith("@XPath:") or core_seg.startswith("//"):
            expr = core_seg[len("@XPath:") :].strip() if core_seg.startswith("@XPath:") else core_seg
            next_current = []
            for node in current:
                next_current.extend(_xpath_values(node, expr))
            current = _apply_slice(next_current, exclusions, index)
            continue
        if core_seg in ("", "children"):
            selected = _select_nodes(current, core_seg)
        elif core_seg.startswith("text."):
            selected = _select_nodes(current, core_seg)
        else:
            # A final bare identifier that is not a known modifier may be an arbitrary
            # attribute name (title, alt, data-src, ...). If the current nodes carry that
            # attribute, extract it; otherwise keep treating the token as a CSS selector.
            plain_attr = final and bool(
                re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]*", core_seg)
            )
            if plain_attr:
                attr_values: list[Any] = []
                for node in current:
                    if hasattr(node, "get") and node.get(core_seg) is not None:
                        attr_values.append(node.get(core_seg))
                if attr_values or core_seg.startswith(("data-", "aria-")):
                    current = _apply_slice(attr_values, exclusions, index)
                    continue
            selected = _select_nodes(current, core_seg if core_seg else "")
        current = _apply_slice(selected, exclusions, index)
    return current


def _js_initial_result(node: Any, mode: str = "text") -> Any:
    """The value of ``result`` before the first rule segment has run."""
    if isinstance(node, Mapping) or isinstance(node, (list, tuple)):
        try:
            return json.dumps(node, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(node)
    if node is None:
        return ""
    return str(node)


def _js_prefix_value(
    node: Any,
    prefix: str,
    *,
    mode: str,
    base_url: str,
    source: Mapping[str, Any] | None,
    js_state: Any,
    http_client: Any,
    key: str = "",
    page: int = 1,
) -> Any:
    if not prefix:
        return _js_initial_result(node, mode)
    context = dict(
        base_url=base_url,
        source=source,
        js_state=js_state,
        http_client=http_client,
        key=key,
        page=page,
    )
    if mode == "text":
        return extract_text(node, prefix, **context)
    if mode == "texts":
        return extract_texts(node, prefix, **context)
    if mode == "list":
        values = extract_list(node, prefix, **context)
    else:
        values = extract_elements(node, prefix, **context)
    converted: list[Any] = []
    for value in values:
        if isinstance(value, Mapping):
            converted.append(dict(value))
        elif isinstance(value, (list, tuple)):
            converted.append([str(item) for item in value])
        elif isinstance(value, (str, int, float, bool)) or value is None:
            converted.append(value)
        else:
            converted.append(str(value))
    return converted


def _expand_inline_rule(
    rule: str,
    *,
    node: Any,
    mode: str,
    base_url: str,
    source: Mapping[str, Any] | None,
    js_state: Any,
    http_client: Any,
    key: str = "",
    page: int = 1,
) -> str:
    state = _js_state_for(source, js_state)
    initial = _js_initial_result(node, mode)

    def replace(match: re.Match[str]) -> str:
        expression = match.group(1).strip()
        if expression == "key":
            return str(key or "")
        if expression == "page":
            return str(int(page))
        if expression == "page-1":
            return str(max(0, int(page) - 1))
        value = _js_call(
            expression,
            result=initial,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
        )
        return _js_value_text(value)

    return _INLINE_TEMPLATE_RE.sub(replace, rule)


def _finish_js_result(
    js_value: Any,
    *,
    mode: str,
    suffix: str,
    pattern: str,
    replacement: str,
    first_only: bool,
    base_url: str,
    source: Mapping[str, Any] | None,
    js_state: Any,
    http_client: Any,
    key: str = "",
    page: int = 1,
) -> Any:
    context = dict(
        base_url=base_url,
        source=source,
        js_state=js_state,
        http_client=http_client,
        key=key,
        page=page,
    )
    raw_text = _js_value_text(js_value)
    if suffix:
        next_rule = suffix if suffix.lower().startswith("@js") else suffix.lstrip("@")
        if mode == "text":
            value_text = extract_text(raw_text, next_rule, **context)
            if pattern:
                value_text = _clean_text(
                    _apply_cleanup(value_text, pattern, replacement, first_only)
                )
            return _clean_text(value_text)
        if mode == "texts":
            out = extract_texts(raw_text, next_rule, **context)
            if pattern:
                out = [
                    _clean_text(_apply_cleanup(item, pattern, replacement, first_only))
                    for item in out
                ]
            return [item for item in out if item]
        if mode == "list":
            out_values = extract_list(raw_text, next_rule, **context)
        else:
            out_values = extract_elements(raw_text, next_rule, **context)
        if pattern:
            out_values = [
                _clean_text(
                    _apply_cleanup(_js_value_text(item), pattern, replacement, first_only)
                )
                for item in out_values
            ]
        return out_values
    if mode == "text":
        value_text = raw_text
        if pattern:
            value_text = _apply_cleanup(value_text, pattern, replacement, first_only)
        return _clean_text(value_text)
    if mode == "texts":
        values = [_js_value_text(item) for item in _js_value_values(js_value)]
        if pattern:
            values = [_apply_cleanup(item, pattern, replacement, first_only) for item in values]
        return [_clean_text(item) for item in values if _clean_text(item)]
    values = _js_value_values(js_value)
    if pattern:
        values = [
            _apply_cleanup(_js_value_text(item), pattern, replacement, first_only)
            for item in values
        ]
    return values


def _extract_js_chain(
    node: Any,
    rule: str,
    *,
    mode: str,
    base_url: str,
    source: Mapping[str, Any] | None,
    js_state: Any,
    http_client: Any,
    key: str = "",
    page: int = 1,
) -> Any:
    """Evaluate a rule chain containing ``@js:`` / ``<js>...</js>``.

    Returns ``None`` when the rule actually has no JS segment (for example an
    ``@js:`` text appears only inside a cleanup regex).
    """
    core, pattern, replacement, first_only = _split_cleanup(rule.strip())
    state = _js_state_for(source, js_state)
    at_match = re.search(r"@js\s*:", core, re.IGNORECASE)
    tag_match = _JS_TAG_RE.search(core)
    if at_match is None and tag_match is None:
        inline_parts = _inline_js_chain_parts(core)
        if inline_parts is None:
            return None
        prefix, expression = inline_parts
        initial = _js_prefix_value(
            node,
            prefix,
            mode=mode,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
        )
        js_value = _js_call(
            expression,
            result=initial,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
        )
        return _finish_js_result(
            js_value,
            mode=mode,
            suffix="",
            pattern=pattern,
            replacement=replacement,
            first_only=first_only,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
        )
    if at_match is not None and (tag_match is None or at_match.start() < tag_match.start()):
        prefix = core[: at_match.start()].strip()
        if prefix.endswith("@"):
            prefix = prefix[:-1].rstrip()
        initial = _js_prefix_value(
            node,
            prefix,
            mode=mode,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
        )
        js_value = _js_call(
            core[at_match.end() :],
            result=initial,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
        )
        return _finish_js_result(
            js_value,
            mode=mode,
            suffix="",
            pattern=pattern,
            replacement=replacement,
            first_only=first_only,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
        )
    if tag_match is not None:
        prefix = core[: tag_match.start()].strip()
        if prefix.endswith("@"):
            prefix = prefix[:-1].rstrip()
        initial = _js_prefix_value(
            node,
            prefix,
            mode=mode,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
        )
        js_value = _js_call(
            tag_match.group(1),
            result=initial,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
        )
        suffix = core[tag_match.end() :].strip()
        return _finish_js_result(
            js_value,
            mode=mode,
            suffix=suffix,
            pattern=pattern,
            replacement=replacement,
            first_only=first_only,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
        )
    return None


def extract_elements(
    node: Any,
    rule: str,
    *,
    base_url: str = "",
    source: Mapping[str, Any] | None = None,
    js_state: Any = None,
    http_client: Any = None,
    key: str = "",
    page: int = 1,
) -> list[Any]:
    """Evaluate a field rule on a node and return raw values / Tags."""
    if not isinstance(rule, str) or not rule.strip():
        return []
    if _fallback_precedes_js(rule):
        last_values: list[Any] = []
        for alt in rule.split("||"):
            alt = alt.strip()
            if not alt:
                continue
            values = extract_elements(
                node,
                alt,
                base_url=base_url,
                source=source,
                js_state=js_state,
                http_client=http_client,
                key=key,
                page=page,
            )
            if any(_tag_text(value).strip() for value in values):
                return values
            last_values = values
        return last_values
    if _JS_RE.search(rule) or _inline_template_has_js(rule):
        js_result = _extract_js_chain(
            node,
            rule,
            mode="elements",
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
        if js_result is not None:
            return list(js_result)
    if _inline_template_has_js(rule):
        rule = _expand_inline_rule(
            rule,
            node=node,
            mode="elements",
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
    alternatives = rule.split("||")
    last_values: list[Any] = []
    for alt in alternatives:
        alt = alt.strip()
        if not alt:
            continue
        if "&&" in alt:
            values: list[Any] = []
            for piece in alt.split("&&"):
                values.extend(
                    extract_elements(
                        node,
                        piece,
                        base_url=base_url,
                        source=source,
                        js_state=js_state,
                        http_client=http_client,
                        key=key,
                        page=page,
                    )
                )
            if any(_tag_text(v).strip() for v in values):
                return values
            last_values = values
            continue
        values = _eval_rule_values(node, alt)
        if any(_tag_text(v).strip() for v in values):
            return values
        last_values = values
    return last_values


def extract_list(
    node: Any,
    rule: str,
    *,
    base_url: str = "",
    source: Mapping[str, Any] | None = None,
    js_state: Any = None,
    http_client: Any = None,
    key: str = "",
    page: int = 1,
) -> list[Any]:
    """Evaluate a Legado list rule and return the selected nodes/values.

    A leading ``-`` reverses the resulting list, matching Legado's list-rule
    syntax (``-class.item@tag.a``).  ``extract_elements`` remains the raw
    lower-level helper; this wrapper is the public list entry point.
    """
    if not isinstance(rule, str) or not rule.strip():
        return []
    text = rule.strip()
    reverse = text.startswith("-")
    if reverse:
        text = text[1:].strip()
    if (_JS_RE.search(text) or _inline_template_has_js(text)) and not _fallback_precedes_js(text):
        js_result = _extract_js_chain(
            node,
            text,
            mode="list",
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
        values = list(js_result) if js_result is not None else []
    else:
        values = extract_elements(
            node,
            text,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
    return list(reversed(values)) if reverse else values


def extract_text(
    node: Any,
    rule: str,
    *,
    base_url: str = "",
    source: Mapping[str, Any] | None = None,
    js_state: Any = None,
    http_client: Any = None,
    key: str = "",
    page: int = 1,
) -> str:
    """Evaluate a field rule and return a cleaned text value."""
    if not isinstance(rule, str) or not rule.strip():
        return ""
    if _fallback_precedes_js(rule):
        last_text = ""
        for alt in rule.split("||"):
            alt = alt.strip()
            if not alt:
                continue
            value = extract_text(
                node,
                alt,
                base_url=base_url,
                source=source,
                js_state=js_state,
                http_client=http_client,
                key=key,
                page=page,
            )
            if value:
                return value
            last_text = value
        return last_text
    if _JS_RE.search(rule) or _inline_template_has_js(rule):
        js_result = _extract_js_chain(
            node,
            rule,
            mode="text",
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
        if js_result is not None:
            return str(js_result)
    if _inline_template_has_js(rule):
        rule = _expand_inline_rule(
            rule,
            node=node,
            mode="text",
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
    if isinstance(node, Mapping) and not rule.strip().startswith("$"):
        # JSON item fields are occasionally addressed by bare property name.
        name = rule.strip()
        if name in node and not name.startswith((".", "#", "[")):
            return _tag_text(node.get(name))
    alternatives = rule.split("||")
    last_text = ""
    for alt in alternatives:
        alt = alt.strip()
        if not alt:
            continue
        core, pattern, replacement, first_only = _split_cleanup(alt)
        if "&&" in core:
            pieces: list[str] = []
            # evaluate each piece before cleanup
            for piece in core.split("&&"):
                values = _eval_rule_values(node, piece) if piece.strip() else []
                text = ""
                for value in values:
                    text = _tag_text(value)
                    if text.strip():
                        break
                pieces.append(text)
            raw = "".join(pieces)
            value_text = _clean_text(raw)
        else:
            values = _eval_rule_values(node, core)
            value_text = ""
            for value in values:
                text = _tag_text(value)
                if text.strip():
                    value_text = text
                    break
            value_text = _clean_text(value_text)
        if pattern:
            value_text = _clean_text(_apply_cleanup(value_text, pattern, replacement, first_only))
        if value_text:
            return value_text
        last_text = value_text
    return last_text


def extract_texts(
    node: Any,
    rule: str,
    *,
    base_url: str = "",
    source: Mapping[str, Any] | None = None,
    js_state: Any = None,
    http_client: Any = None,
    key: str = "",
    page: int = 1,
) -> list[str]:
    """Extract every non-empty text value matching *rule*."""
    if not isinstance(rule, str) or not rule.strip():
        return []
    if _fallback_precedes_js(rule):
        last_result: list[str] = []
        for alt in rule.split("||"):
            alt = alt.strip()
            if not alt:
                continue
            values = extract_texts(
                node,
                alt,
                base_url=base_url,
                source=source,
                js_state=js_state,
                http_client=http_client,
                key=key,
                page=page,
            )
            if values:
                return values
            last_result = values
        return last_result
    if _JS_RE.search(rule) or _inline_template_has_js(rule):
        js_result = _extract_js_chain(
            node,
            rule,
            mode="texts",
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
        if js_result is not None:
            return list(js_result)
    if _inline_template_has_js(rule):
        rule = _expand_inline_rule(
            rule,
            node=node,
            mode="texts",
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
    last_result: list[str] = []
    for alt in rule.split("||"):
        alt = alt.strip()
        if not alt:
            continue
        result: list[str] = []
        pieces = alt.split("&&") if "&&" in alt else [alt]
        for piece in pieces:
            core, pattern, replacement, first_only = _split_cleanup(piece.strip())
            if not core:
                continue
            values = _eval_rule_values(node, core)
            for value in values:
                text = _clean_text(_tag_text(value))
                if pattern:
                    text = _clean_text(
                        _apply_cleanup(text, pattern, replacement, first_only)
                    )
                if text:
                    result.append(text)
        if result:
            return result
        last_result = result
    return last_result


# ---------------------------------------------------------------------------
# Network helper
# ---------------------------------------------------------------------------

def _request_text(http_client: Any, spec: RequestSpec, *, source_id: str = "") -> tuple[str, str]:
    if http_client is None:
        raise ChannelError("缺少 HTTP 客户端", "network_error", "legado")
    headers = dict(spec.headers)
    if hasattr(http_client, "request_text_with_url"):
        try:
            return http_client.request_text_with_url(
                spec.url,
                method=spec.method,
                body=spec.body,
                headers=headers or None,
                encoding=spec.charset or None,
                channel_id="legado",
            )
        except TypeError:
            # Custom test double with a narrower signature.
            pass
    if spec.method == "GET" and not spec.body and hasattr(http_client, "get_text"):
        text = http_client.get_text(
            spec.url, headers=headers or None, encoding=spec.charset or None
        )
        return str(text), spec.url
    raise ChannelError("HTTP 客户端不支持当前请求方法", "network_error", "legado")


def _fetch(
    http_client: Any,
    template: str,
    base_url: str,
    *,
    key: str = "",
    page: int = 1,
    source: Mapping[str, Any] | None = None,
    js_state: Any = None,
) -> tuple[str, str]:
    spec = build_request(
        template,
        base_url,
        key=key,
        page=page,
        source=source,
        js_state=js_state,
        http_client=http_client,
    )
    return _request_text(http_client, spec)


def _field_rule(holder: Any, *names: str) -> str:
    if not isinstance(holder, Mapping):
        return ""
    for name in names:
        value = holder.get(name)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _resolve_field(
    root: Any,
    rule: str,
    base_url: str,
    *,
    for_url: bool = False,
    source: Mapping[str, Any] | None = None,
    js_state: Any = None,
    http_client: Any = None,
    key: str = "",
    page: int = 1,
) -> str:
    if not rule:
        return ""
    text = extract_text(
        root,
        rule,
        base_url=base_url,
        source=source,
        js_state=js_state,
        http_client=http_client,
        key=key,
        page=page,
    )
    if for_url:
        return _abs_url(text, base_url)
    return text


def _truthy(text: Any) -> bool:
    value = str(text or "").strip().lower()
    return bool(value) and value not in ("0", "false", "no", "否", "免费", "free")


# ---------------------------------------------------------------------------
# High level Legado flows
# ---------------------------------------------------------------------------

def legado_search(
    source: Mapping[str, Any],
    query: str,
    http_client: Any,
    *,
    page: int = 1,
    js_state: Any = None,
) -> list[tuple[OnlineBookMeta, str]]:
    """Run a Legado search and return ``(meta, absolute_book_url)`` pairs."""
    if not isinstance(source, Mapping):
        raise ChannelError("Legado 书源格式无效", "invalid_source")
    state = _js_state_for(source, js_state)
    base = _source_base(source)
    search_url = str(source.get("searchUrl") or "").strip()
    if not search_url:
        raise ChannelError("书源缺少 searchUrl", "invalid_source")
    rule_search = source.get("ruleSearch")
    if not isinstance(rule_search, Mapping):
        raise ChannelError("书源缺少 ruleSearch", "invalid_source")
    text, final_url = _fetch(
        http_client,
        search_url,
        base,
        key=str(query or ""),
        page=int(page),
        source=source,
        js_state=state,
    )
    root = _parse_root(text)
    list_rule = _field_rule(rule_search, "bookList")
    items = (
        extract_list(
            root,
            list_rule,
            base_url=final_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=str(query or ""),
            page=int(page),
        )
        if list_rule
        else []
    )
    results: list[tuple[OnlineBookMeta, str]] = []
    name_rule = _field_rule(rule_search, "name")
    author_rule = _field_rule(rule_search, "author")
    kind_rule = _field_rule(rule_search, "kind", "category")
    last_rule = _field_rule(rule_search, "lastChapter", "latestChapter")
    intro_rule = _field_rule(rule_search, "intro")
    cover_rule = _field_rule(rule_search, "coverUrl", "cover")
    book_url_rule = _field_rule(rule_search, "bookUrl")
    for item in items:
        if isinstance(item, Mapping) or isinstance(item, Tag):
            title = (
                _resolve_field(
                    item,
                    name_rule,
                    final_url,
                    source=source,
                    js_state=state,
                    http_client=http_client,
                    key=str(query or ""),
                    page=int(page),
                )
                if name_rule
                else ""
            )
            raw_book_url = (
                _resolve_field(
                    item,
                    book_url_rule,
                    final_url,
                    source=source,
                    js_state=state,
                    http_client=http_client,
                    key=str(query or ""),
                    page=int(page),
                )
                if book_url_rule
                else ""
            )
            if not raw_book_url and isinstance(item, Tag):
                link = item if getattr(item, "name", "") == "a" else item.find("a", href=True)
                if link is not None:
                    raw_book_url = _abs_url(link.get("href"), final_url)
            book_url = _abs_url(raw_book_url, final_url)
            if not title or not book_url:
                continue
            field_context = dict(
                source=source,
                js_state=state,
                http_client=http_client,
                key=str(query or ""),
                page=int(page),
            )
            author = _resolve_field(item, author_rule, final_url, **field_context)
            category = _resolve_field(item, kind_rule, final_url, **field_context)
            latest = _resolve_field(item, last_rule, final_url, **field_context)
            intro = _resolve_field(item, intro_rule, final_url, **field_context)
            cover = _resolve_field(item, cover_rule, final_url, for_url=True, **field_context)
            meta = OnlineBookMeta(
                channel_id="legado",
                remote_id=legado_source_id_for_flow(base),
                title=title,
                author=author,
                cover_url=cover,
                category=category,
                intro=intro,
                latest_chapter=latest,
            )
            results.append((meta, book_url))
    return results


def legado_source_id_for_flow(source_url: str) -> str:
    import hashlib

    normalized = str(source_url or "").strip()
    return "lg_" + hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:12]


def legado_book_info(
    source: Mapping[str, Any],
    book_url: str,
    http_client: Any,
    *,
    meta: OnlineBookMeta | None = None,
    js_state: Any = None,
) -> tuple[OnlineBookMeta, str]:
    """Fetch book detail and return ``(meta, absolute_toc_url)``."""
    if not isinstance(source, Mapping):
        raise ChannelError("Legado 书源格式无效", "invalid_source")
    state = _js_state_for(source, js_state)
    base = _source_base(source)
    target = _abs_url(book_url, base)
    if not target:
        raise ChannelError(f"无效的书籍地址：{book_url}", "invalid_url")
    text, final_url = _fetch(
        http_client, target, base, source=source, js_state=state
    )
    root = _parse_root(text)
    rule_info = source.get("ruleBookInfo") if isinstance(source.get("ruleBookInfo"), Mapping) else {}
    rule_toc = source.get("ruleToc") if isinstance(source.get("ruleToc"), Mapping) else {}
    # ``ruleBookInfo.init`` selects a sub-root (often the info box) before
    # the individual fields are evaluated.  A rule such as ``class.info@html``
    # yields markup, so parse that back into a DOM fragment.
    init_rule = _field_rule(rule_info, "init")
    if init_rule:
        candidates = extract_elements(
            root,
            init_rule,
            base_url=final_url,
            source=source,
            js_state=state,
            http_client=http_client,
        )
        detail_root: Any = None
        for candidate in candidates:
            if isinstance(candidate, Tag) or (
                isinstance(candidate, str) and candidate.strip()
            ):
                detail_root = candidate
                break
        if isinstance(detail_root, str):
            detail_root = _parse_html(detail_root)
        if detail_root is not None:
            root = detail_root
    field_context = dict(source=source, js_state=state, http_client=http_client)
    title = _resolve_field(
        root, _field_rule(rule_info, "name", "title"), final_url, **field_context
    )
    if not title and meta is not None:
        title = meta.title
    if not title and isinstance(root, Tag):
        node = root.find("title")
        title = _clean_text(node.get_text()) if node is not None else ""
    if not title:
        title = target
    author = _resolve_field(root, _field_rule(rule_info, "author"), final_url, **field_context)
    category = _resolve_field(root, _field_rule(rule_info, "kind", "category"), final_url, **field_context)
    status = _resolve_field(root, _field_rule(rule_info, "status"), final_url, **field_context)
    intro = _resolve_field(root, _field_rule(rule_info, "intro"), final_url, **field_context)
    latest = _resolve_field(root, _field_rule(rule_info, "lastChapter", "latestChapter"), final_url, **field_context)
    cover = _resolve_field(root, _field_rule(rule_info, "coverUrl", "cover"), final_url, for_url=True, **field_context)
    total_raw = _resolve_field(root, _field_rule(rule_info, "totalChapters", "chapterCount"), final_url, **field_context)
    total_match = re.search(r"\d+", total_raw)
    total = int(total_match.group(0)) if total_match else 0
    toc_rule = _field_rule(rule_info, "tocUrl")
    if not toc_rule:
        toc_rule = _field_rule(rule_toc, "tocUrl")
    raw_toc = (
        _resolve_field(root, toc_rule, final_url, for_url=True, **field_context)
        if toc_rule
        else ""
    )
    toc_url = raw_toc or final_url or target
    if not _is_http_url(toc_url):
        raise ChannelError(f"无效的目录地址：{toc_url}", "invalid_url")
    base_meta = meta if meta is not None else OnlineBookMeta(
        channel_id="legado", remote_id=legado_source_id_for_flow(base), title=title
    )
    result = OnlineBookMeta(
        channel_id="legado",
        remote_id=base_meta.remote_id,
        title=title or base_meta.title,
        author=author or base_meta.author,
        cover_url=cover or base_meta.cover_url,
        category=category or base_meta.category,
        status=status or base_meta.status,
        intro=intro or base_meta.intro,
        latest_chapter=latest or base_meta.latest_chapter,
        total_chapters=total or base_meta.total_chapters,
        updated_at=base_meta.updated_at,
    )
    return result, toc_url


def _extract_next_urls(
    root: Any,
    rule: str,
    base_url: str,
    *,
    source: Mapping[str, Any] | None = None,
    js_state: Any = None,
    http_client: Any = None,
) -> list[str]:
    if not rule:
        return []
    values = extract_elements(
        root,
        rule,
        base_url=base_url,
        source=source,
        js_state=js_state,
        http_client=http_client,
    )
    urls: list[str] = []
    for value in values:
        text = _clean_text(_tag_text(value))
        if not text:
            continue
        candidates = [text]
        if "\n" in text or "\r" in text:
            candidates = [part.strip() for part in re.split(r"[\r\n]+", text) if part.strip()]
        for candidate in candidates:
            for piece in candidate.split():
                resolved = _abs_url(piece, base_url)
                if resolved and resolved not in urls:
                    urls.append(resolved)
    return urls


def legado_toc(
    source: Mapping[str, Any],
    toc_url: str,
    http_client: Any,
    *,
    max_pages: int = 20,
    js_state: Any = None,
) -> list[OnlineChapter]:
    """Fetch a table of contents, following bounded ``nextTocUrl`` pages."""
    if not isinstance(source, Mapping):
        raise ChannelError("Legado 书源格式无效", "invalid_source")
    state = _js_state_for(source, js_state)
    base = _source_base(source)
    rule_toc = source.get("ruleToc")
    if not isinstance(rule_toc, Mapping):
        raise ChannelError("书源缺少 ruleToc", "invalid_source")
    list_rule_raw = _field_rule(rule_toc, "chapterList")
    if not list_rule_raw:
        raise ChannelError("书源缺少 chapterList 规则", "invalid_source")
    reverse = list_rule_raw.strip().startswith("-")
    list_rule = list_rule_raw.strip()[1:].strip() if reverse else list_rule_raw.strip()
    name_rule = _field_rule(rule_toc, "chapterName", "name")
    url_rule = _field_rule(rule_toc, "chapterUrl", "url")
    vip_rule = _field_rule(rule_toc, "isVip", "isVolume")
    update_rule = _field_rule(rule_toc, "updateTime", "updatedAt")
    next_rule = _field_rule(rule_toc, "nextTocUrl", "nextContentUrl")
    limit = max(1, int(max_pages if max_pages is not None else 20))
    pending: list[str] = []
    start = _abs_url(toc_url, base)
    if not start:
        raise ChannelError(f"无效的目录地址：{toc_url}", "invalid_url")
    pending.append(start)
    visited: set[str] = set()
    chapters: list[OnlineChapter] = []
    pages_fetched = 0
    while pending and pages_fetched < limit:
        current = pending.pop(0)
        if current in visited:
            continue
        visited.add(current)
        text, final_url = _fetch(
            http_client,
            current,
            base,
            source=source,
            js_state=state,
            page=pages_fetched + 1,
        )
        pages_fetched += 1
        root = _parse_root(text)
        items = extract_elements(
            root,
            list_rule,
            base_url=final_url,
            source=source,
            js_state=state,
            http_client=http_client,
            page=pages_fetched,
        )
        if reverse:
            items = list(reversed(items))
        for item in items:
            if not isinstance(item, (Mapping, Tag)):
                continue
            item_context = dict(
                base_url=final_url,
                source=source,
                js_state=state,
                http_client=http_client,
                page=pages_fetched,
            )
            title = extract_text(item, name_rule, **item_context) if name_rule else ""
            if not title and isinstance(item, Tag):
                link = item if getattr(item, "name", "") == "a" else item.find("a")
                title = _clean_text(link.get_text()) if link is not None else ""
            raw_url = extract_text(item, url_rule, **item_context) if url_rule else ""
            if not raw_url and isinstance(item, Tag):
                link = item if getattr(item, "name", "") == "a" else item.find("a", href=True)
                if link is not None:
                    raw_url = str(link.get("href") or "")
            chapter_url = _abs_url(raw_url, final_url)
            if not title or not chapter_url:
                continue
            vip_text = extract_text(item, vip_rule, **item_context) if vip_rule else ""
            update_text = extract_text(item, update_rule, **item_context) if update_rule else ""
            chapters.append(
                OnlineChapter(
                    chapter_id=chapter_url,
                    title=title,
                    index=len(chapters),
                    is_vip=_truthy(vip_text),
                    updated_at=update_text,
                )
            )
        if next_rule:
            for url in _extract_next_urls(
                root,
                next_rule,
                final_url,
                source=source,
                js_state=state,
                http_client=http_client,
            ):
                if url not in visited and url not in pending:
                    pending.append(url)
    return chapters


def legado_content(
    source: Mapping[str, Any],
    chapter_url: str,
    http_client: Any,
    *,
    max_pages: int = 20,
    js_state: Any = None,
) -> str:
    """Fetch chapter body, following bounded ``nextContentUrl`` pages."""
    if not isinstance(source, Mapping):
        raise ChannelError("Legado 书源格式无效", "invalid_source")
    state = _js_state_for(source, js_state)
    base = _source_base(source)
    rule_content = source.get("ruleContent")
    if not isinstance(rule_content, Mapping):
        raise ChannelError("书源缺少 ruleContent", "invalid_source")
    content_rule = _field_rule(rule_content, "content")
    next_rule = _field_rule(rule_content, "nextContentUrl", "nextUrl")
    replace_rule = rule_content.get("replaceRegex")
    limit = max(1, int(max_pages if max_pages is not None else 20))
    start = _abs_url(chapter_url, base)
    if not start:
        raise ChannelError(f"无效的章节地址：{chapter_url}", "invalid_url")
    pending = [start]
    visited: set[str] = set()
    pieces: list[str] = []
    pages_fetched = 0
    while pending and pages_fetched < limit:
        current = pending.pop(0)
        if current in visited:
            continue
        visited.add(current)
        text, final_url = _fetch(
            http_client,
            current,
            base,
            source=source,
            js_state=state,
            page=pages_fetched + 1,
        )
        pages_fetched += 1
        root = _parse_root(text)
        body = (
            extract_text(
                root,
                content_rule,
                base_url=final_url,
                source=source,
                js_state=state,
                http_client=http_client,
                page=pages_fetched,
            )
            if content_rule
            else ""
        )
        if not body and pages_fetched == 1:
            # Some sources leave content empty only for JS-driven sites; keep clear error.
            raise ChannelError("正文规则未匹配到内容", "empty_content")
        if body:
            pieces.append(body)
        if next_rule:
            for url in _extract_next_urls(
                root,
                next_rule,
                final_url,
                source=source,
                js_state=state,
                http_client=http_client,
            ):
                if url not in visited and url not in pending:
                    pending.append(url)
    result = "\n".join(piece for piece in pieces if piece)
    result = apply_replace_regex(result, replace_rule)
    return result.strip()


__all__ = [
    "RequestSpec",
    "apply_replace_regex",
    "build_request",
    "extract_elements",
    "extract_list",
    "extract_text",
    "extract_texts",
    "legado_book_info",
    "legado_content",
    "legado_search",
    "legado_toc",
    "source_uses_js",
]
