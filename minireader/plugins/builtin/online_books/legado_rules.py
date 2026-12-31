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
import ast
import json
import re
import threading
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Mapping

from .channels.base import ChannelError
from .models import OnlineBookMeta, OnlineChapter
from . import legado_js as _legado_js

# HTML dependencies are optional and expensive to import (especially lxml via
# BeautifulSoup).  Keep the module import lightweight and resolve them only
# when a rule actually needs to parse or inspect HTML.
BeautifulSoup: Any = None
NavigableString: Any = ()
Tag: Any = ()
_LEGADO_HTML_FORMATTER: Any = None
_soupsieve: Any = None
_HTML_DEPS_LOCK = threading.RLock()
_HTML_DEPS_LOADED = False


def _ensure_html_dependencies() -> None:
    """Import optional HTML/selector dependencies on first actual use."""
    global BeautifulSoup, NavigableString, Tag
    global _LEGADO_HTML_FORMATTER, _soupsieve, _HTML_DEPS_LOADED
    if _HTML_DEPS_LOADED:
        return
    with _HTML_DEPS_LOCK:
        if _HTML_DEPS_LOADED:
            return
        soup_cls: Any = None
        text_cls: Any = ()
        tag_cls: Any = ()
        formatter: Any = None
        selector_module: Any = None
        try:
            from bs4 import BeautifulSoup as _BeautifulSoup
            from bs4 import NavigableString as _NavigableString
            from bs4 import Tag as _Tag
            from bs4.formatter import HTMLFormatter as _HTMLFormatter

            class _LegadoHtmlFormatter(_HTMLFormatter):  # type: ignore[misc]
                """Serialize attributes in source order like Jsoup instead of sorting."""

                def attributes(self, tag: Any) -> Any:
                    if tag.attrs is None:
                        return []
                    return [
                        (
                            key,
                            None
                            if self.empty_attributes_are_booleans and value == ""
                            else value,
                        )
                        for key, value in tag.attrs.items()
                    ]

            soup_cls = _BeautifulSoup
            text_cls = _NavigableString
            tag_cls = _Tag
            formatter = _LegadoHtmlFormatter()
            try:
                import soupsieve as _selector_module

                selector_module = _selector_module
            except Exception:  # pragma: no cover - optional dependency
                selector_module = None
        except Exception:  # pragma: no cover - graceful alternative
            soup_cls = None
        BeautifulSoup = soup_cls
        NavigableString = text_cls
        Tag = tag_cls
        _LEGADO_HTML_FORMATTER = formatter
        _soupsieve = selector_module
        _HTML_DEPS_LOADED = True

_JS_RE = re.compile(r"@js\s*:|<js(?:\s|>)", re.IGNORECASE)
_JS_TAG_RE = re.compile(r"<js(?:\s[^>]*)?>(.*?)</js\s*>", re.IGNORECASE | re.DOTALL)
_JS_OPEN_RE = re.compile(r"<js(?:\s[^>]*)?>", re.IGNORECASE)
_INLINE_TEMPLATE_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_INLINE_JS_CHAIN_RE = re.compile(r"^(.*?)\{\{\s*([^{}]+?)\s*\}\}$", re.DOTALL)
_INLINE_RULE_RE = re.compile(r"^\s*@@\s*(.+?)\s*$", re.DOTALL)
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


def _iter_inline_templates(text: str):
    """Yield ``(start, end, inner)`` for balanced ``{{ ... }}`` templates.

    Legado scripts frequently contain object literals or function bodies
    inside a template (``{{(function(){ return {a: 1}; })()}}``).  A plain
    non-greedy regular expression stops at the first inner ``}`` and leaves
    fragments of JavaScript to be parsed as a CSS selector.  Track nested
    braces (and quoted strings) instead.
    """
    source = str(text or "")
    cursor = 0
    while True:
        start = source.find("{{", cursor)
        if start < 0:
            return
        inner_depth = 0
        quote = ""
        escaped = False
        index = start + 2
        while index < len(source):
            ch = source[index]
            if quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = ""
                index += 1
                continue
            if ch in ("'", '"', "`"):
                quote = ch
            elif ch == "{":
                inner_depth += 1
            elif ch == "}":
                if inner_depth:
                    inner_depth -= 1
                elif index + 1 < len(source) and source[index + 1] == "}":
                    yield start, index + 2, source[start + 2 : index]
                    cursor = index + 2
                    break
            index += 1
        else:
            return


def _replace_inline_templates(text: str, replacer: Any) -> str:
    """Substitute balanced inline templates, preserving unmatched text."""
    source = str(text or "")
    pieces: list[str] = []
    cursor = 0
    for start, end, inner in _iter_inline_templates(source):
        pieces.append(source[cursor:start])
        pieces.append(replacer(inner))
        cursor = end
    pieces.append(source[cursor:])
    return "".join(pieces)


def _inline_template_has_js(text: str) -> bool:
    for _start, _end, inner in _iter_inline_templates(text):
        expression = inner.strip()
        if expression in _SIMPLE_TEMPLATE_NAMES:
            continue
        if expression.startswith(("@@", "$")):
            continue
        if expression.startswith("@") and not expression.lower().startswith("@js"):
            # Legacy inline rule shorthand: {{@selector@attr##regex}}.
            continue
        return True
    return False


def _inline_template_has_rule(text: str) -> bool:
    for _start, _end, inner in _iter_inline_templates(text):
        expression = inner.strip()
        if expression.startswith(("@@", "$")):
            return True
        if expression.startswith("@") and not expression.lower().startswith("@js"):
            return True
    return False


def _inline_template_rule_only(text: str) -> bool:
    """True when *text* consists of ``{{@@rule}}`` templates (+ optional cleanup)."""
    if not _inline_template_has_rule(text):
        return False
    rest = _replace_inline_templates(text, lambda _inner: "").strip()
    return not rest or rest.startswith("##")


def _inline_template_attached_to_rule(text: str) -> bool:
    """True for value-rule chains such as ``class.kind@text@{{ ... }}``.

    Those templates receive the preceding rule's value as ``result`` and must
    go through the rule evaluator instead of being rendered as literal URL /
    text templates with an empty ``result``.
    """
    source = str(text or "")
    for start, _end, _inner in _iter_inline_templates(source):
        if source[:start].rstrip().endswith("@"):
            return True
    return False


def _inline_js_chain_parts(core: str) -> tuple[str, str] | None:
    """Split a value-producing ``prefix@{{ expression }}`` rule chain.

    A template embedded in a selector (for example ``a[href="{{id}}"]``) is
    not a value chain and returns ``None`` so the selector-expansion path can
    handle it.
    """
    source = core.strip()
    templates = list(_iter_inline_templates(source))
    if len(templates) != 1:
        return None
    start, end, inner = templates[0]
    if end != len(source) or start == 0:
        return None
    prefix = source[:start].strip()
    if prefix.endswith("@"):
        prefix = prefix[:-1].rstrip()
    return prefix, inner.strip()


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


def _prepare_book_context(
    state: Any,
    source: Mapping[str, Any],
    *,
    book_url: str = "",
    title: str = "",
    author: str = "",
) -> None:
    """Publish the current Legado ``book`` bean for JS rule scripts."""
    if state is None:
        return
    context = getattr(state, "book", None)
    if not isinstance(context, dict):
        context = {}
        state.book = context
    if book_url:
        context["bookUrl"] = str(book_url)
    if title:
        context["title"] = str(title)
    if author:
        context["author"] = str(author)
    context.setdefault("title", "")
    context.setdefault("author", "")
    context.setdefault("name", context.get("title") or "")
    context.setdefault(
        "origin",
        str(getattr(state, "source_key", "") or source.get("bookSourceUrl") or ""),
    )
    context.setdefault("originName", str(source.get("bookSourceName") or ""))
    if context.get("name") != context.get("title"):
        context["name"] = context.get("title") or context.get("name") or ""


def _prepare_chapter_context(state: Any, chapter_url: str, book_url: str = "") -> None:
    """Publish the chapter bean for JS rules (title/index from cached TOC)."""
    if state is None:
        return
    mapping = getattr(state, "chapter_map", None)
    mapped = mapping.get(str(chapter_url)) if isinstance(mapping, dict) else None
    if isinstance(mapped, dict):
        chapter = dict(mapped)
    else:
        chapter = {"url": str(chapter_url), "title": "", "index": 0}
    chapter.setdefault("url", str(chapter_url))
    if book_url:
        chapter.setdefault("bookUrl", str(book_url))
    state.chapter = chapter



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
    src: str = "",
) -> Any:
    _ensure_js_runtime()
    return eval_js(
        script,
        result=result,
        base_url=base_url,
        key=str(key or ""),
        page=int(page),
        src=src,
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
    return _html_outer(value)


def _html_outer(value: Any) -> str:
    """Stringify a parsed node with Jsoup-style source attribute order."""
    _ensure_html_dependencies()
    if (
        BeautifulSoup is not None
        and _LEGADO_HTML_FORMATTER is not None
        and isinstance(value, Tag)
    ):
        try:
            return value.decode(formatter=_LEGADO_HTML_FORMATTER)
        except Exception:
            pass
    return str(value)


def _js_value_values(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _parse_js_collection_item(value: Any) -> Any:
    """Decode JSON-object strings returned in JS arrays.

    Legado source scripts frequently build chapter lists as
    ``arr.push(JSON.stringify({name: ..., url: ...}))``; downstream JSONPath
    field rules then address each array entry as an object.
    """
    if isinstance(value, str):
        text = value.strip()
        if len(text) >= 2 and text[0] in "[{" and text[-1] in "]}":
            try:
                return json.loads(text)
            except (ValueError, TypeError):
                pass
    return value


_AT_PUT_RE = re.compile(r"@put\s*:\s*", re.IGNORECASE)
_AT_GET_RE = re.compile(r"@get\s*:\s*", re.IGNORECASE)


def _rule_variables(state: Any) -> dict[str, list[str]]:
    """Variable table shared by ``@put`` / ``@get`` for one request."""
    if state is None:
        return {}
    table = getattr(state, "rule_vars", None)
    if not isinstance(table, dict):
        table = {}
        try:
            setattr(state, "rule_vars", table)
        except Exception:  # noqa: BLE001
            return {}
    return table


def _first_explicit_js(text: str) -> int:
    """Index of the first JS marker outside ``{{...}}`` placeholders."""
    spans = [(start, end) for start, end, _inner in _iter_inline_templates(text)]
    best = len(text)
    for match in _JS_RE.finditer(text):
        if any(start <= match.start() < end for start, end in spans):
            continue
        best = min(best, match.start())
        break
    return best


def _inside_inline_template(text: str, position: int) -> bool:
    return any(
        start < position < end
        for start, end, _inner in _iter_inline_templates(text)
    )


def _read_balanced_braces(text: str, start: int) -> tuple[str, int] | None:
    """Return ``(inner, end_exclusive)`` for a balanced ``{...}`` block."""
    if start >= len(text) or text[start] != "{":
        return None
    depth = 0
    quote = ""
    escaped = False
    for index in range(start, len(text)):
        ch = text[index]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1 : index], index + 1
    return None


def _split_top_level(text: str, separator: str) -> list[str]:
    """Split on *separator* outside quotes and bracket nesting."""
    parts: list[str] = []
    start = 0
    depth = 0
    quote = ""
    escaped = False
    for index, ch in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == separator and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def _top_level_colon(text: str) -> int:
    depth = 0
    quote = ""
    escaped = False
    for index, ch in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0:
            return index
    return -1


def _unquote_directive(text: str) -> str:
    raw = text.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        try:
            value = json.loads(raw) if raw[0] == '"' else ast.literal_eval(raw)
            if isinstance(value, str):
                return value
        except (ValueError, SyntaxError):
            return raw[1:-1]
    return raw


def _parse_put_entries(body: str) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for part in _split_top_level(body, ","):
        part = part.strip()
        if not part:
            continue
        colon = _top_level_colon(part)
        if colon < 0:
            continue
        key_raw = part[:colon].strip()
        value_raw = part[colon + 1 :].strip()
        if not key_raw:
            continue
        key = _unquote_directive(key_raw)
        entries.append((key, _unquote_directive(value_raw)))
    return entries


def _parse_get_keys(body: str) -> list[str]:
    keys: list[str] = []
    for part in re.split(r"[,:\s]+", body.strip()):
        part = part.strip().strip("'\"")
        if part and part not in keys:
            keys.append(part)
    return keys


def _process_put_directives(
    rule: str,
    root: Any,
    *,
    base_url: str,
    source: Mapping[str, Any] | None,
    js_state: Any,
    http_client: Any,
    key: str = "",
    page: int = 1,
) -> str:
    """Evaluate and strip ``@put:{...}`` directives outside JS/template code."""
    text = str(rule or "")
    if "@put" not in text.lower():
        return text
    variables = _rule_variables(js_state)
    js_start = _first_explicit_js(text)
    out: list[str] = []
    cursor = 0
    pos = 0
    while True:
        match = _AT_PUT_RE.search(text, pos)
        if match is None or match.start() >= js_start:
            break
        if _inside_inline_template(text, match.start()):
            pos = match.end()
            continue
        body_start = match.end()
        if body_start < len(text) and text[body_start] == "{":
            parsed = _read_balanced_braces(text, body_start)
            if parsed is None:
                pos = match.end()
                continue
            body, end = parsed
        else:
            token = re.match(r"[^\s@]+", text[body_start:])
            if token is None:
                pos = match.end()
                continue
            body, end = token.group(0), body_start + token.end()
        for var_name, value_rule in _parse_put_entries(body):
            value = ""
            if value_rule.strip():
                value = extract_text(
                    root,
                    value_rule,
                    base_url=base_url,
                    source=source,
                    js_state=js_state,
                    http_client=http_client,
                    key=key,
                    page=page,
                )
            variables[var_name] = [value]
        out.append(text[cursor : match.start()])
        cursor = end
        pos = end
    if cursor == 0:
        return text
    out.append(text[cursor:])
    return "".join(out)


def _substitute_get_values(text: str, js_state: Any) -> str:
    """Replace embedded ``@get:{name}`` placeholders with saved text."""
    if "@get" not in str(text or "").lower():
        return str(text or "")
    variables = _rule_variables(js_state)
    js_start = _first_explicit_js(text)
    out: list[str] = []
    cursor = 0
    pos = 0
    while True:
        match = _AT_GET_RE.search(text, pos)
        if match is None or match.start() >= js_start:
            break
        if _inside_inline_template(text, match.start()):
            pos = match.end()
            continue
        body_start = match.end()
        if body_start < len(text) and text[body_start] == "{":
            parsed = _read_balanced_braces(text, body_start)
            if parsed is None:
                pos = match.end()
                continue
            body, end = parsed
        else:
            token = re.match(r"[^\s@,;]+", text[body_start:])
            if token is None:
                pos = match.end()
                continue
            body, end = token.group(0), body_start + token.end()
        values: list[str] = []
        for var_name in _parse_get_keys(body):
            values.extend(str(item) for item in variables.get(var_name, []))
        out.append(text[cursor : match.start()])
        out.append("\n".join(item for item in values if item))
        cursor = end
        pos = end
    if cursor == 0:
        return text
    out.append(text[cursor:])
    return "".join(out)


def _process_get_directives(
    rule: str,
    *,
    js_state: Any,
) -> tuple[str, list[str] | None]:
    """Expand ``@get`` and return direct values when the rule is only a get."""
    text = str(rule or "")
    if "@get" not in text.lower():
        return text, None
    variables = _rule_variables(js_state)
    js_start = _first_explicit_js(text)
    head, tail = text[:js_start], text[js_start:]
    spans: list[tuple[re.Match[str], str, int]] = []
    pos = 0
    while True:
        match = _AT_GET_RE.search(head, pos)
        if match is None:
            break
        if _inside_inline_template(head, match.start()):
            pos = match.end()
            continue
        body_start = match.end()
        if body_start < len(head) and head[body_start] == "{":
            parsed = _read_balanced_braces(head, body_start)
            if parsed is None:
                pos = match.end()
                continue
            body, end = parsed
        else:
            token = re.match(r"[^\s@,;]+", head[body_start:])
            if token is None:
                pos = match.end()
                continue
            body, end = token.group(0), body_start + token.end()
        spans.append((match, body, end))
        pos = end
    if not spans:
        return text, None
    remainder = head
    for match, _body, end in reversed(spans):
        remainder = remainder[: match.start()] + remainder[end:]
    pure_single = len(spans) == 1 and not remainder.strip() and not tail
    if pure_single:
        _match, body, _end = spans[0]
        values: list[str] = []
        for var_name in _parse_get_keys(body):
            values.extend(str(item) for item in variables.get(var_name, []))
        return "", values
    substituted = _substitute_get_values(head, js_state) + tail
    if not tail and ("@js" not in substituted.lower()) and ("<js" not in substituted.lower()):
        return "", [substituted]
    return substituted, None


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


def _strip_rule_plus(rule: str) -> str:
    """Strip Legado's optional leading ``+`` list-order marker.

    Sources commonly spell rules as ``+@css:.item`` or ``+@js:...``.  A
    leading plus requests normal source order (also our default), so it must
    not become part of a selector or script handed to evaluators.
    """
    text = str(rule or "").strip()
    while text.startswith("+"):
        text = text[1:].lstrip()
    return text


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
    follow_redirects: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "method": self.method,
            "body": self.body,
            "headers": dict(self.headers),
            "charset": self.charset,
            "follow_redirects": self.follow_redirects,
        }


def _split_template_options(template: str) -> tuple[str, dict[str, Any]]:
    """Split ``url,{"method":...}`` safely.

    Legado sources write options either as JSON or as a JavaScript-style
    object literal (single quotes / unquoted keys).  Only a comma at the top
    level whose object *ends the template* is an option separator.  A comma
    inside ``buildRequestUrl(1203, {...})`` or ``java.get(url, {})`` belongs
    to JavaScript and must never truncate a script.  A malformed trailing
    options object is ignored instead of being sent as part of the URL.
    """
    text = template.strip()
    quote = ""
    escaped = False
    round_depth = square_depth = curly_depth = 0
    for comma, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in ("'", '"', "`"):
            quote = char
            continue
        if char == "(":
            round_depth += 1
            continue
        if char == ")":
            round_depth = max(0, round_depth - 1)
            continue
        if char == "[":
            square_depth += 1
            continue
        if char == "]":
            square_depth = max(0, square_depth - 1)
            continue
        if char == "{":
            curly_depth += 1
            continue
        if char == "}":
            curly_depth = max(0, curly_depth - 1)
            continue
        if char != "," or round_depth or square_depth or curly_depth:
            continue
        rest = text[comma + 1 :].lstrip()
        if not rest.startswith("{"):
            continue
        start = len(text) - len(rest)
        depth = 0
        inner_quote = ""
        inner_escaped = False
        end = -1
        for pos in range(start, len(text)):
            current = text[pos]
            if inner_quote:
                if inner_escaped:
                    inner_escaped = False
                elif current == "\\":
                    inner_escaped = True
                elif current == inner_quote:
                    inner_quote = ""
                continue
            if current in ("'", '"'):
                inner_quote = current
            elif current == "{":
                depth += 1
            elif current == "}":
                depth -= 1
                if depth == 0:
                    end = pos + 1
                    break
        # Options are a suffix.  Anything after the balanced object (such as
        # the closing parenthesis of a JS call) proves this is code, not an
        # options block.
        if end < 0:
            if round_depth == 0 and square_depth == 0:
                return text[:comma].strip(), {}
            continue
        trailing = text[end:].strip()
        if trailing not in ("", ";"):
            continue
        options = _parse_legacy_options(text[start:end])
        if isinstance(options, dict):
            return text[:comma].strip(), options
        # The trailing object looked like request options but was malformed.
        # Keep the URL usable and do not leak the object into the request URL.
        return text[:comma].strip(), {}
    return text, {}


def _parse_legacy_options(text: str) -> Any:
    """Parse JSON or the common JavaScript-style literal used by book sources."""
    raw = str(text or "").strip().rstrip(",;")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        pass
    try:
        import ast

        candidate = raw
        candidate = re.sub(
            r"([{,]\s*)([A-Za-z_$][\w$]*)(\s*:)",
            lambda m: f'{m.group(1)}"{m.group(2)}"{m.group(3)}',
            candidate,
        )
        candidate = re.sub(r"\btrue\b", "True", candidate, flags=re.I)
        candidate = re.sub(r"\bfalse\b", "False", candidate, flags=re.I)
        candidate = re.sub(r"\bnull\b", "None", candidate, flags=re.I)
        return ast.literal_eval(candidate)
    except Exception:
        return None


def _evaluate_js_template(
    text: str,
    *,
    key: str,
    page: int,
    base_url: str,
    source: Mapping[str, Any] | None,
    js_state: Any,
    http_client: Any,
    node: Any = None,
) -> str:
    state = _js_state_for(source, js_state)

    def call(script: str) -> str:
        initial = _js_initial_result(node, "text", script) if node is not None else ""
        value = _js_call(
            script,
            result=initial,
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
        updated = _replace_inline_templates(
            updated,
            lambda inner: (
                inner if inner.strip() in _SIMPLE_TEMPLATE_NAMES else call(inner)
            ),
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
    node: Any = None,
) -> str:
    try:
        enc = charset or "utf-8"
        encoded_key = urllib.parse.quote(str(key), safe="", encoding=enc, errors="strict")
        # Validate encoding early even when key is empty.
        "".encode(enc)
    except (LookupError, UnicodeEncodeError) as exc:
        raise ChannelError(f"书源字符集无效：{exc}", "invalid_source") from exc
    page_text = str(int(page))

    def replace(name: str) -> str:
        name = name.strip()
        if name == "key":
            return encoded_key
        if name == "page":
            return page_text
        if name == "page-1":
            return str(max(0, int(page) - 1))
        return "{{" + name + "}}"

    rendered = _replace_inline_templates(text or "", replace)
    if "@put" in rendered.lower():
        rendered = _process_put_directives(
            rendered,
            node,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=int(page),
        )
    if "@get" in rendered.lower():
        rendered = _substitute_get_values(rendered, js_state)
    if _inline_template_has_rule(rendered):
        state = _js_state_for(source, js_state)

        def replace_rule(inner: str) -> str:
            expression = inner.strip()
            if expression.startswith("@@"):
                expression = expression[2:].strip()
            elif expression.startswith("@") and not expression.lower().startswith("@js"):
                expression = expression[1:].strip()
            elif not expression.startswith("$"):
                return "{{" + inner + "}}"
            if node is None:
                return ""
            return extract_text(
                node,
                expression,
                base_url=base_url,
                source=source,
                js_state=state,
                http_client=http_client,
                key=key,
                page=int(page),
            )

        rendered = _replace_inline_templates(rendered, replace_rule)
    if _JS_RE.search(rendered) or _inline_template_has_js(rendered):
        return _evaluate_js_template(
            rendered,
            key=key,
            page=int(page),
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            node=node,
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
    # Legado performs the equivalent of Android Uri.encode on the rendered URL:
    # literal spaces / non-ASCII characters (for example an unquoted Chinese
    # query value from a POST-style search template) must be percent-encoded
    # before urllib parses the request.  Existing %XX escapes are preserved.
    try:
        rendered_url = urllib.parse.quote(
            rendered_url,
            safe=":/?&=#%+@!$'()*,;~[]-._",
            encoding="utf-8",
            errors="strict",
        )
    except (UnicodeError, ValueError) as exc:
        raise ChannelError(f"无效的 URL 编码：{exc}", "invalid_url") from exc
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
    follow_raw = options.get("followRedirect", options.get("followRedirects", True))
    if isinstance(follow_raw, str):
        follow_redirects = follow_raw.strip().lower() not in ("false", "0", "no", "off", "")
    else:
        follow_redirects = bool(follow_raw)
    return RequestSpec(
        url=rendered_url,
        method=method,
        body=body,
        headers=headers,
        charset=charset,
        follow_redirects=follow_redirects,
    )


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
    # ``##`` may belong to a rule embedded inside a template placeholder, e.g.
    # ``{{@@.tab@text##prefix##}}``. Only treat delimiters outside templates
    # as the beginning of the rule's own cleanup regex.
    masked_chars = list(text)
    for start, end, _inner in _iter_inline_templates(text):
        for position in range(start, end):
            masked_chars[position] = "\x00"
    masked = "".join(masked_chars)
    idx = masked.find("##")
    if idx < 0:
        # Older Legado sources used ``rule#regex#replacement#@js:...``
        # (single-hash delimiters) instead of today's ``##regex##replacement##``
        # form.  Keep CSS id selectors (``#main #alistbox``) intact by requiring
        # a third delimiter before a JS stage or end of rule and rejecting
        # CSS bracket/suffix contexts.
        legacy = re.match(
            r"^(?P<prefix>.+?)#(?P<pattern>[^#\n]+)#(?P<replacement>[^#\n]*)#"
            r"(?P<suffix>@js\s*:.*|<js>.*|)$",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if legacy is not None and not legacy.group("prefix").endswith(
            ("=", "^", "$", "*", "~", "[", ",")
        ):
            return (
                legacy.group("prefix"),
                legacy.group("pattern"),
                legacy.group("replacement"),
                False,
            )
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
    normalized = _normalize_java_inline_flags(pattern)
    try:
        # Legado applies content cleanup regexes line by line (Java's ``.``
        # does not cross line terminators unless the rule opts into ``(?s)``).
        regex = re.compile(normalized)
    except re.error:
        # A malformed or unsupported cleanup regex should not abort the
        # whole extraction rule; leave the text for the next cleanup step.
        return text

    def repl(match: re.Match[str]) -> str:
        if not replacement:
            return ""
        # Legado / Java regex replacements use $1 / ${1}; translate them to
        # Python's group syntax while leaving escaped dollars untouched.
        expanded = re.sub(r"\$\{(\d+)\}", r"\\g<\1>", replacement)
        expanded = re.sub(r"(?<!\\)\$(\d+)", r"\\g<\1>", expanded)
        try:
            return match.expand(expanded)
        except (re.error, IndexError):
            return replacement

    return regex.sub(repl, text, count=1 if first_only else 0)


def _normalize_java_inline_flags(pattern: str) -> str:
    """Rewrite Java-style global inline flags as Python scoped flag groups."""
    supported = set("imsx")
    token_re = re.compile(r"\(\?([A-Za-z]*)(?:-([A-Za-z]*))?\)")

    def difference(target: set[str], parent: set[str]) -> str:
        enabled = "".join(sorted(target - parent))
        disabled = "".join(sorted(parent - target))
        if enabled and disabled:
            return f"?{enabled}-{disabled}:"
        if enabled:
            return f"?{enabled}:"
        return f"?-{disabled}:"

    def parse(index: int, active: set[str], stop_at_close: bool) -> tuple[str, int]:
        out: list[str] = []
        while index < len(pattern):
            char = pattern[index]
            if char == "\\" and index + 1 < len(pattern):
                out.append(pattern[index : index + 2])
                index += 2
                continue
            if char == "[":
                # Copy a character class verbatim, honouring escapes and a
                # leading ``]``/``^]`` literal.
                start = index
                index += 1
                if index < len(pattern) and pattern[index] == "^":
                    index += 1
                if index < len(pattern) and pattern[index] == "]":
                    index += 1
                while index < len(pattern):
                    if pattern[index] == "\\" and index + 1 < len(pattern):
                        index += 2
                        continue
                    if pattern[index] == "]":
                        index += 1
                        break
                    index += 1
                out.append(pattern[start:index])
                continue
            if char == "(" and pattern.startswith("(?", index):
                match = token_re.match(pattern, index)
                if match:
                    raw_on, raw_off = match.group(1) or "", match.group(2) or ""
                    target = set(active)
                    target.update(ch for ch in raw_on if ch in supported)
                    target.difference_update(ch for ch in raw_off if ch in supported)
                    inner, next_index = parse(match.end(), target, stop_at_close)
                    if target != active:
                        prefix = difference(target, active)
                        inner = f"({prefix}{inner})"
                    out.append(inner)
                    return "".join(out), next_index
                out.append(char)
                index += 1
                continue
            if char == "(":
                inner, index = parse(index + 1, active, True)
                out.append("(" + inner + ")")
                continue
            if char == ")" and stop_at_close:
                return "".join(out), index + 1
            out.append(char)
            index += 1
        return "".join(out), index

    result, _end = parse(0, set(), False)
    return result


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


def _html_content_to_text(value: str) -> str:
    """Turn an HTML chapter body into readable text before cleanup.

    Legado content rules very often end in ``@html`` and pair that with
    ``replaceRegex`` patterns such as ``.*广告.*``.  Those patterns are
    authored against rendered text lines, not against the raw one-line HTML
    markup; running them on markup lets ``.*`` swallow the whole chapter.
    """
    if not value or not re.search(r"<[a-zA-Z!/][^>]*>", value):
        return value
    soup = _parse_html(value)
    for tag in soup.find_all(["br", "hr"]):
        tag.replace_with("\n")
    for tag in soup.find_all(
        ["p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article"]
    ):
        tag.insert_after("\n")
    return _clean_text(soup.get_text())


# ---------------------------------------------------------------------------
# DOM / JSON extraction
# ---------------------------------------------------------------------------

def _parse_html(text: str) -> Any:
    _ensure_html_dependencies()
    if BeautifulSoup is None:
        raise ChannelError("缺少 HTML 解析依赖（beautifulsoup4）", "parse_error")
    try:
        raw_text = text or ""
        soup = BeautifulSoup(raw_text, "html.parser")
        # Legado exposes the original response body to rule scripts as ``src``
        # (distinct from the current per-field ``result``).  Keep it on the
        # document so field rules evaluated on descendant nodes can recover it.
        try:
            object.__setattr__(soup, "_legado_raw_source", raw_text)
        except Exception:
            pass
        return soup
    except Exception as exc:  # noqa: BLE001
        raise ChannelError(f"HTML 解析失败：{exc}", "parse_error") from exc


def _raw_source_for_node(node: Any) -> str:
    """Return the original HTML/JSON page text owning *node*, if known."""
    if node is None or isinstance(node, (str, bytes, int, float, bool)):
        return ""
    seen: set[int] = set()
    current = node
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        raw = getattr(current, "_legado_raw_source", None)
        if isinstance(raw, str):
            return raw
        parent = getattr(current, "parent", None)
        if parent is None:
            break
        current = parent
    return ""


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
    _ensure_html_dependencies()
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
    _ensure_html_dependencies()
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
            return _html_outer(node)
        value = node.get(modifier)
        return "" if value is None else value
    return ""


def _split_suffix(
    segment: str,
) -> tuple[str, list[str], int | tuple[int, ...] | slice | None, list[tuple[str, int]]]:
    core = segment
    exclusions: list[str] = []
    indices: int | tuple[int, ...] | slice | None = None
    filters: list[tuple[str, int]] = []
    while True:
        jquery = re.search(r":(lt|gt|eq)\(\s*(-?\d+)\s*\)$", core, re.IGNORECASE)
        if jquery:
            filters.insert(0, (jquery.group(1).lower(), int(jquery.group(2))))
            core = core[: jquery.start()]
            continue
        bracket_range = re.search(r"\[\s*(-?\d*)\s*:\s*(-?\d*)\s*(?::\s*(-?\d+)\s*)?\]$", core)
        if bracket_range and indices is None:
            def bound(value: str) -> int | None:
                return int(value) if value not in ("", "-") else None
            indices = slice(bound(bracket_range.group(1)), bound(bracket_range.group(2)), bound(bracket_range.group(3) or ""))
            core = core[: bracket_range.start()]
            continue
        bracket_index = re.search(r"\[\s*(-?\d+)\s*\]$", core)
        if bracket_index and indices is None:
            indices = (int(bracket_index.group(1)),)
            core = core[: bracket_index.start()]
            continue
        bracket_multi = re.search(r"\[\s*(-?\d+(?:\s*,\s*-?\d+)+)\s*\]$", core)
        if bracket_multi and indices is None:
            indices = tuple(int(part.strip()) for part in bracket_multi.group(1).split(","))
            core = core[: bracket_multi.start()]
            continue
        bracket_exclusion = re.search(r"\[\s*!([-\d:]+)\s*\]$", core)
        if bracket_exclusion:
            exclusions.insert(0, bracket_exclusion.group(1))
            core = core[: bracket_exclusion.start()]
            continue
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
        return core, exclusions, indices, filters
    single = re.search(r"^(.+?)\.([+-]?\d+)$", core)
    if single:
        core = single.group(1)
        indices = (int(single.group(2)),)
    if core.endswith(".") and not core.endswith(".."):
        core = core[:-1]
    return core, exclusions, indices, filters


def _apply_slice(
    values: list[Any],
    exclusions: list[str],
    index: int | tuple[int, ...] | list[int] | slice | None,
    filters: list[tuple[str, int]] | None = None,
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
    if filters:
        original = result
        total = len(original)
        keep: set[int] = set(range(total))
        for kind, number in filters:
            position = number if number >= 0 else total + number
            if kind == "lt":
                keep &= {i for i in range(total) if i < position}
            elif kind == "gt":
                keep &= {i for i in range(total) if i > position}
            elif kind == "eq":
                keep &= {position} if 0 <= position < total else set()
        result = [value for i, value in enumerate(original) if i in keep]
    if index is None:
        return result
    if isinstance(index, slice):
        return result[index]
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


_ATTR_REGEX_SELECTOR = re.compile(
    r"\[\s*([A-Za-z_:][\w:.-]*)\s*~\s*=\s*"
    r"(?:\"((?:\\.|[^\"])*)\"|'((?:\\.|[^'])*)'|([^\]]*?))\s*\]"
)


_CSS_UNQUOTED_ATTR = re.compile(
    r'\[\s*([A-Za-z_:][\w:.-]*)\s*([~|^$*!]?=)\s*([^\]"\'\s]+)\s*\]'
)


def _quote_css_attr_values(selector: str) -> str:
    """Accept Jsoup-style unquoted attribute values before handing to SoupSieve.

    Jsoup permits values containing spaces without quotes (for example
    ``[class=s6 wid6]``), which SoupSieve cannot parse.  Quote every unquoted
    comparison value inside an attribute bracket.
    """
    def replace(match: re.Match[str]) -> str:
        body = match.group(1)
        parsed = re.match(
            r"^\s*([A-Za-z_:][\w:.-]*)\s*([~|^$*!]?=)\s*(.*?)\s*$", body, re.DOTALL
        )
        if not parsed:
            return match.group(0)
        name, operator, value = parsed.groups()
        if not value or value[0] in ('"', "'"):
            return match.group(0)
        value = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'[{name}{operator}"{value}"]'

    return re.sub(r"\[([^\[\]]+)\]", replace, selector)


def _quote_pseudo_arguments(css: str) -> str:
    """Quote unquoted Jsoup pseudo arguments such as ``:contains(作者:)``."""
    def replace(match: re.Match[str]) -> str:
        pseudo, argument = match.group(1), match.group(2).strip()
        if not argument or argument[0] in ('"', "'"):
            return match.group(0)
        escaped = argument.replace("\\", "\\\\").replace('"', '\\"')
        return f':{pseudo}("{escaped}")'

    return re.sub(
        r":(containsOwn|contains)\s*\(([^()]*)\)", replace, css, flags=re.IGNORECASE
    )


def _translate_css(core: str) -> tuple[str, list[tuple[str, re.Pattern[str]]]]:
    """Translate the small Jsoup CSS dialect used by Legado sources."""
    regex_filters: list[tuple[str, re.Pattern[str]]] = []

    def replace(match: re.Match[str]) -> str:
        attribute = match.group(1)
        raw = match.group(2)
        if raw is None:
            raw = match.group(3) if match.group(3) is not None else match.group(4) or ""
        raw = raw.replace('\\"', '"').replace("\\'", "'").replace("\\\\", "\\")
        try:
            pattern = re.compile(raw)
        except re.error as exc:
            raise ChannelError(f"书源选择器正则无效：{raw!r} ({exc})", "invalid_rule") from exc
        regex_filters.append((attribute, pattern))
        return f"[{attribute}]"

    translated = _ATTR_REGEX_SELECTOR.sub(replace, core)
    # Template concatenation can leave an empty comparison value (for example
    # ``img[alt*=]`` when ``book.name`` is still blank in a book-info script).
    # Jsoup itself rejects that syntax; treating the empty substring/prefix/
    # suffix as plain attribute presence keeps the rest of the rule usable.
    translated = re.sub(
        r"\[\s*([A-Za-z_:][\w:.-]*)\s*([*^$|~]?=)\s*\]",
        lambda m: (
            f'[{m.group(1)}=""]' if m.group(2) == "=" else f"[{m.group(1)}]"
        ),
        translated,
    )
    def replace_text_regex(match: re.Match[str]) -> str:
        raw = match.group(2)
        try:
            pattern = re.compile(raw)
        except re.error as exc:
            raise ChannelError(f"书源选择器正则无效：{raw!r} ({exc})", "invalid_rule") from exc
        regex_filters.append(("\x00text", pattern))
        return ""

    translated = re.sub(
        r":(?:regex|matches)\s*\(\s*(['\"])(.*?)\1\s*\)",
        replace_text_regex,
        translated,
        flags=re.IGNORECASE | re.DOTALL,
    )
    # SoupSieve requires CSS attribute values to be quoted, while Jsoup and
    # many Legado sources accept ``[property=og:novel:book_name]`` verbatim.
    translated = _quote_css_attr_values(translated)
    translated = _quote_pseudo_arguments(translated).replace(
        ":containsOwn(", ":-soup-contains-own("
    ).replace(":contains(", ":-soup-contains(")
    # Jsoup's index pseudo-classes operate on the current match list.  In the
    # common selector position (``li:eq(1)>a``, ``tr:not(:eq(0))``) sources
    # mean the Nth element in document order, which nth-child expresses in
    # standard CSS without the unsupported :eq syntax.
    def replace_index_pseudo(match: re.Match[str]) -> str:
        kind, raw_number = match.group(1).lower(), match.group(2)
        number = int(raw_number)
        if kind == "eq":
            return f":nth-child({number + 1})" if number >= 0 else f":nth-last-child({-number})"
        if kind == "lt" and number > 0:
            return f":nth-child(-n+{number})"
        if kind == "gt" and number >= 0:
            return f":nth-child(n+{number + 2})"
        return match.group(0)

    translated = re.sub(
        r":(eq|lt|gt)\(\s*(-?\d+)\s*\)", replace_index_pseudo, translated, flags=re.IGNORECASE
    )
    return translated, regex_filters


def _select_nodes(current: list[Any], core: str) -> list[Any]:
    _ensure_html_dependencies()
    core = core.strip()
    # Legado supports an explicit ``css:`` / ``@css:`` prefix (any case).
    if core[:4].lower() == "css:":
        core = core[4:].strip()
    if core[:5].lower() == "@css:":
        core = core[5:].strip()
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
    if css.startswith((">", "+", "~")):
        css = ":scope " + css
    regex_filters: list[tuple[str, re.Pattern[str]]] = []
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
    css, regex_filters = _translate_css(css)
    if not css:
        return list(current)
    result = []
    for root in current:
        select = getattr(root, "select", None)
        if not callable(select):
            continue
        try:
            # Jsoup's ``Element.select`` matches the context element itself when
            # it satisfies the query, while BeautifulSoup only searches
            # descendants.  Default rules such as ``class.list@li`` applied to
            # the ``li`` nodes themselves rely on the Jsoup behaviour.
            if _soupsieve is not None and isinstance(root, Tag):
                try:
                    if _soupsieve.match(css, root):
                        result.append(root)
                except Exception:
                    pass
            result.extend(select(css))
        except Exception as exc:  # noqa: BLE001
            raise ChannelError(f"书源选择器无效：{core!r} ({exc})", "invalid_rule") from exc
    for attribute, pattern in regex_filters:
        result = [
            node for node in result
            if (
                pattern.search(_tag_text(node)) is not None
                if attribute == "\x00text"
                else hasattr(node, "get")
                and node.get(attribute) is not None
                and pattern.search(str(node.get(attribute))) is not None
            )
        ]
    return result


_LEGACY_MID_INDEX = re.compile(r"\.([+-]?\d+(?::[+-]?\d+)?)(?=\s|[>+~])")


def _select_default_rule(current: list[Any], selector: str) -> list[Any]:
    """Evaluate Legado default-rule shorthand with an index before a combinator.

    ``.book_last.0 dl`` means "take the first ``.book_last``, then its ``dl``
    descendants"; ``dd.book_other.3>a`` takes the fourth matching ``dd`` and
    its direct ``a`` children.  Standard CSS has no syntax for an index on a
    selection prefix, so apply each indexed prefix then continue from there.
    """
    nodes = list(current)
    remaining = selector.strip()
    while remaining:
        match = _LEGACY_MID_INDEX.search(remaining)
        if match is None:
            return _select_nodes(nodes, remaining)
        head = remaining[: match.start()].strip()
        if head:
            nodes = _select_nodes(nodes, head)
        raw_index = match.group(1)
        indices = tuple(int(part) for part in raw_index.split(":"))
        nodes = _apply_slice(nodes, [], indices, None)
        remaining = remaining[match.end() :].strip()
        if remaining.startswith((">", "+", "~")):
            remaining = ":scope " + remaining
    return nodes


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
    def find_bracket_end(source: str, start: int) -> int:
        quote = ""
        escaped = False
        parens = 0
        nested = 0
        for index in range(start + 1, len(source)):
            ch = source[index]
            if quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = ""
                continue
            if ch in ("'", '"'):
                quote = ch
            elif ch in "([":
                nested += 1
            elif ch in ")]":
                if ch == "]" and nested == 0:
                    return index
                if ch == ")":
                    parens = max(0, parens - 1)
                nested = max(0, nested - 1)
            elif ch == "]" and nested == 0:
                return index
        return -1

    tokens: list[tuple[str, Any]] = []
    i = 1
    length = len(text)
    while i < length:
        ch = text[i]
        if ch == ".":
            if i + 1 < length and text[i + 1] == ".":
                i += 2
                if i < length and text[i] == "[":
                    tokens.append(("recursive_all", None))
                    continue
                if i < length and text[i] == "*":
                    tokens.append(("recursive_all", None))
                    i += 1
                    continue
                start = i
                while i < length and (text[i].isalnum() or text[i] in "_-"):
                    i += 1
                key = text[start:i]
                if not key:
                    raise ChannelError(f"JSONPath 表达式无效：{expr}", "invalid_rule")
                tokens.append(("recursive", key))
                continue
            i += 1
            if i >= length:
                break
            if text[i] == "[":
                # ``$.[0]`` / ``$.[*]`` are commonly emitted by Legado rules.
                continue
            if text[i] == "*":
                tokens.append(("wildcard", None))
                i += 1
                continue
            start = i
            while i < length and (text[i].isalnum() or text[i] in "_ -"):
                i += 1
            key = text[start:i].strip()
            if not key:
                raise ChannelError(f"JSONPath 表达式无效：{expr}", "invalid_rule")
            tokens.append(("key", key))
        elif ch == "[":
            end = find_bracket_end(text, i)
            if end < 0:
                raise ChannelError(f"JSONPath 表达式无效：{expr}", "invalid_rule")
            inner = text[i + 1 : end].strip()
            i = end + 1
            if inner == "*":
                if not tokens or tokens[-1][0] != "recursive_all":
                    tokens.append(("wildcard", None))
            elif inner.startswith("?(") and inner.endswith(")"):
                tokens.append(("filter", inner[2:-1].strip()))
            elif inner.startswith("(") and inner.endswith(")"):
                tokens.append(("filter", inner[1:-1].strip()))
            elif inner.startswith(("'", '"')) and inner.endswith(inner[0]):
                tokens.append(("key", _unquote_directive(inner)))
            elif ":" in inner and re.fullmatch(r"-?\d*\s*:\s*-?\d*(?:\s*:\s*-?\d*)?", inner):
                bounds = [part.strip() for part in inner.split(":")]
                values = [int(part) if part not in ("", "-") else None for part in bounds]
                while len(values) < 3:
                    values.append(None)
                tokens.append(("slice", slice(values[0], values[1], values[2])))
            else:
                try:
                    tokens.append(("index", int(inner)))
                except ValueError:
                    raise ChannelError(
                        f"JSONPath 表达式无效：{expr}", "invalid_rule"
                    ) from None
        elif ch.isspace():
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

    def split_condition(condition: str, operator: str) -> list[str]:
        parts: list[str] = []
        depth = 0
        quote = ""
        escaped = False
        start = 0
        index = 0
        while index < len(condition):
            ch = condition[index]
            if quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = ""
                index += 1
                continue
            if ch in ("'", '"'):
                quote = ch
            elif ch in "([":
                depth += 1
            elif ch in ")]":
                depth = max(0, depth - 1)
            elif depth == 0 and condition.startswith(operator, index):
                parts.append(condition[start:index])
                index += len(operator)
                start = index
                continue
            index += 1
        parts.append(condition[start:])
        return parts

    def evaluate_path(item: Any, path: str) -> list[Any]:
        path = path.strip()
        if not path:
            return []
        if path == "@":
            return [item]
        if path.startswith("@"):
            path = "$" + path[1:]
        if not path.startswith("$"):
            return []
        try:
            return _jsonpath_values(item, path)
        except ChannelError:
            return []

    def parse_literal(raw: str) -> Any:
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            try:
                return json.loads(value) if value[0] == '"' else ast.literal_eval(value)
            except (ValueError, SyntaxError):
                return value[1:-1]
        lower = value.lower()
        if lower in ("true", "false"):
            return lower == "true"
        if lower in ("null", "nil", "none"):
            return None
        try:
            return int(value)
        except ValueError:
            try:
                return float(value)
            except ValueError:
                return value

    def compare(left: Any, operator: str, right: Any) -> bool:
        if operator == "=~":
            if not isinstance(right, re.Pattern):
                return False
            return right.search(_tag_text(left)) is not None
        if isinstance(left, str) and isinstance(right, str):
            pass
        elif isinstance(left, (int, float)) and isinstance(right, (int, float)):
            pass
        elif operator in ("==", "!=") and left is None or right is None:
            pass
        else:
            left = _tag_text(left)
            right = _tag_text(right)
        try:
            if operator == "==":
                return left == right
            if operator == "!=":
                return left != right
            if operator == ">":
                return left > right
            if operator == "<":
                return left < right
            if operator == ">=":
                return left >= right
            if operator == "<=":
                return left <= right
            if operator == "in":
                return left in right
        except TypeError:
            return False
        return False

    def evaluate_atom(item: Any, atom: str) -> bool:
        atom = atom.strip()
        while atom.startswith("(") and atom.endswith(")"):
            atom = atom[1:-1].strip()
        if not atom:
            return True
        match = re.match(r"^(.+?)\s*(==|!=|>=|<=|>|<|=~)\s*(.+)$", atom)
        if match is None:
            return any(_tag_text(value) not in ("", "0", "false", "False", "None") for value in evaluate_path(item, atom))
        path, operator, raw_right = match.group(1).strip(), match.group(2), match.group(3).strip()
        if operator == "=~":
            regex_match = re.match(r"^/(.*)/([a-z]*)$", raw_right, re.DOTALL)
            if regex_match is None:
                right_value: Any = None
            else:
                flags = re.IGNORECASE if "i" in regex_match.group(2) else 0
                try:
                    right_value = re.compile(regex_match.group(1), flags)
                except re.error:
                    right_value = None
        else:
            right_value = parse_literal(raw_right)
        values = evaluate_path(item, path)
        if not values:
            return operator == "!="
        return any(compare(value, operator, right_value) for value in values)

    def evaluate_condition(item: Any, condition: str) -> bool:
        condition = condition.strip()
        for disjunct in split_condition(condition, "||"):
            if all(evaluate_atom(item, part) for part in split_condition(disjunct, "&&")):
                return True
        return False

    for kind, arg in tokens:
        nxt: list[Any] = []
        if kind == "key":
            for node in current:
                if arg == "length":
                    if isinstance(node, (list, tuple, Mapping, str)):
                        nxt.append(len(node))
                    continue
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
        elif kind == "recursive_all":
            for node in current:
                nxt.append(node)
                if isinstance(node, Mapping):
                    for value in node.values():
                        nxt.extend(_jsonpath_values(value, "$..*"))
                elif isinstance(node, (list, tuple)):
                    for value in node:
                        nxt.extend(_jsonpath_values(value, "$..*"))
        elif kind == "filter":
            for node in current:
                candidates = node if isinstance(node, (list, tuple)) else [node]
                for candidate in candidates:
                    if evaluate_condition(candidate, str(arg)):
                        nxt.append(candidate)
        elif kind == "slice":
            for node in current:
                if isinstance(node, (list, tuple)):
                    nxt.extend(node[arg])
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


def _xpath_rule_values(root: Any, expr: str) -> list[Any]:
    """Evaluate an XPath rule, accepting a trailing Legado value modifier.

    Legado permits ``//div[@class='intro']@text`` (and ``@html`` etc.) as a
    shorthand for selecting nodes and applying a value modifier.  Standard
    XPath attributes always use ``/@href``, so an ``@`` not preceded by a
    slash at the end of the expression is the Legado modifier rather than a
    node-selection step.
    """
    expression = str(expr or "").strip()
    modifier_match = re.match(
        r"^(.*?)(?<!/)@(textNodes|ownText|text|html|all)$", expression, re.S
    )
    if modifier_match is None:
        return _xpath_values(root, expression)
    nodes = _xpath_values(root, modifier_match.group(1).strip())
    modifier = modifier_match.group(2)
    return [_node_value(node, modifier) for node in nodes]


def _eval_rule_values(
    root: Any,
    rule: str,
    *,
    base_url: str = "",
    source: Mapping[str, Any] | None = None,
    js_state: Any = None,
    http_client: Any = None,
    key: str = "",
    page: int = 1,
) -> list[Any]:
    if "@put" in str(rule or "").lower():
        rule = _process_put_directives(
            rule,
            root,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
    if "@get" in str(rule or "").lower():
        rule, direct = _process_get_directives(rule, js_state=js_state)
        if direct is not None:
            return list(direct)
    core, _pattern, _replacement, _first = _split_cleanup(str(rule or ""))
    core = core.strip()
    if not core:
        return []
    lower_core = core.lower()
    if lower_core.startswith(("@json:", "json:")):
        core = core.split(":", 1)[1].strip()
        lower_core = core.lower()
    if lower_core.startswith(("@xpath:", "xpath:")):
        return _xpath_rule_values(root, core.split(":", 1)[1].strip())
    if "%%" in core:
        groups = [
            _eval_rule_values(
                root,
                piece,
                base_url=base_url,
                source=source,
                js_state=js_state,
                http_client=http_client,
                key=key,
                page=page,
            )
            for piece in core.split("%%")
            if piece.strip()
        ]
        merged: list[Any] = []
        for index in range(max((len(group) for group in groups), default=0)):
            for group in groups:
                if index < len(group):
                    merged.append(group[index])
        return merged
    if core.startswith("//") or core.startswith("(//"):
        return _xpath_rule_values(root, core)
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
        core_seg, exclusions, index, filters = _split_suffix(segment)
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
        seg_lower = core_seg.lower()
        if seg_lower.startswith(("@xpath:", "xpath:")) or core_seg.startswith("//"):
            expr = (
                core_seg.split(":", 1)[1].strip()
                if seg_lower.startswith(("@xpath:", "xpath:"))
                else core_seg
            )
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
            selected = _select_default_rule(current, core_seg if core_seg else "")
        current = _apply_slice(selected, exclusions, index, filters)
    return current


def _js_initial_result(node: Any, mode: str = "text", script: str = "") -> Any:
    """The value of ``result`` before the first rule segment has run.

    Legado hands a JSON object/list item to scripts as an object, so rules
    such as ``result.chapterId`` work directly.  A number of sources instead
    expect the parsed JSON text (``JSON.parse(result)``); keep the historical
    serialized form only for those scripts.
    """
    if isinstance(node, Mapping) and mode == "text" and not re.search(
        r"JSON\.parse\s*\(\s*(?:String\s*\(\s*)?result", script or ""
    ):
        try:
            return json.loads(json.dumps(dict(node), ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            return dict(node)
    if isinstance(node, Mapping) or isinstance(node, (list, tuple)):
        try:
            return json.dumps(node, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(node)
    if node is None:
        return ""
    return _html_outer(node)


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
    script: str = "",
) -> Any:
    if not prefix:
        return _js_initial_result(node, mode, script=script)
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
            converted.append(_html_outer(value))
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

    def replace(inner: str) -> str:
        expression = inner.strip()
        if expression == "key":
            return str(key or "")
        if expression == "page":
            return str(int(page))
        if expression == "page-1":
            return str(max(0, int(page) - 1))
        if expression.startswith("@@") or expression.startswith("$"):
            actual = expression[2:].strip() if expression.startswith("@@") else expression
            return extract_text(
                node,
                actual,
                base_url=base_url,
                source=source,
                js_state=state,
                http_client=http_client,
                key=key,
                page=page,
            )
        value = _js_call(
            expression,
            result=initial,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
            src=_raw_source_for_node(node),
        )
        return _js_value_text(value)

    return _replace_inline_templates(rule, replace)


def _expand_rule_placeholders_in_js(
    text: str,
    *,
    node: Any,
    base_url: str,
    source: Mapping[str, Any] | None,
    js_state: Any,
    http_client: Any,
    key: str = "",
    page: int = 1,
) -> str:
    """Expand Legado ``{{@@rule}}`` / ``{{$path}}`` placeholders in JS code.

    Explicit rule placeholders are resolved before JavaScript runs; other
    ``{{ expr }}`` segments remain JavaScript and are evaluated by the engine.
    """
    def replace(inner: str) -> str:
        expression = inner.strip()
        if not (expression.startswith("@@") or expression.startswith("$")):
            return "{{" + inner + "}}"
        actual = expression[2:].strip() if expression.startswith("@@") else expression
        return extract_text(
            node,
            actual,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )

    return _replace_inline_templates(text, replace)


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
        # A JS stage commonly returns an HTML string (``java.get("html")``) or
        # a JSON string that a following CSS/JSONPath rule walks.  Only the JS
        # engine itself consumes a raw string; the rule evaluators expect a
        # parsed DOM/JSON root, so parse once here before chaining.
        suffix_node: Any = raw_text
        if not next_rule.strip().lower().startswith(("@js", "<js")):
            try:
                suffix_node = _parse_root(raw_text)
            except ChannelError:
                suffix_node = raw_text
        if mode == "text":
            value_text = extract_text(suffix_node, next_rule, **context)
            if pattern:
                value_text = _clean_text(
                    _apply_cleanup(value_text, pattern, replacement, first_only)
                )
            return _clean_text(value_text)
        if mode == "texts":
            out = extract_texts(suffix_node, next_rule, **context)
            if pattern:
                out = [
                    _clean_text(_apply_cleanup(item, pattern, replacement, first_only))
                    for item in out
                ]
            return [item for item in out if item]
        if mode == "list":
            out_values = extract_list(suffix_node, next_rule, **context)
        else:
            out_values = extract_elements(suffix_node, next_rule, **context)
        if mode in ("elements", "list"):
            out_values = [_parse_js_collection_item(item) for item in out_values]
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
    if mode in ("elements", "list"):
        values = [_parse_js_collection_item(item) for item in values]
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
        whole = core.strip()
        whole_templates = list(_iter_inline_templates(whole))
        if (
            len(whole_templates) == 1
            and whole_templates[0][0] == 0
            and whole_templates[0][1] == len(whole)
            and _inline_template_has_js(whole)
        ):
            initial = _js_initial_result(node, mode)
            js_value = _js_call(
                whole_templates[0][2].strip(),
                result=initial,
                base_url=base_url,
                source=source,
                js_state=state,
                http_client=http_client,
                key=key,
                page=page,
                src=_raw_source_for_node(node),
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
            script=expression,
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
            src=_raw_source_for_node(node),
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
        expanded_script = _expand_rule_placeholders_in_js(
            core[at_match.end() :], node=node, base_url=base_url, source=source,
            js_state=state, http_client=http_client, key=key, page=page,
        )
        if "{{" in prefix and _inline_template_has_rule(prefix):
            initial = _expand_rule_placeholders_in_js(
                prefix, node=node, base_url=base_url, source=source,
                js_state=state, http_client=http_client, key=key, page=page,
            )
        else:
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
                script=expanded_script,
            )
        js_value = _js_call(
            expanded_script,
            result=initial,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
            src=_raw_source_for_node(node),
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
        expanded_script = _expand_rule_placeholders_in_js(
            tag_match.group(1), node=node, base_url=base_url, source=source,
            js_state=state, http_client=http_client, key=key, page=page,
        )
        if "{{" in prefix and _inline_template_has_rule(prefix):
            initial = _expand_rule_placeholders_in_js(
                prefix, node=node, base_url=base_url, source=source,
                js_state=state, http_client=http_client, key=key, page=page,
            )
        else:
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
                script=expanded_script,
            )
        js_value = _js_call(
            expanded_script,
            result=initial,
            base_url=base_url,
            source=source,
            js_state=state,
            http_client=http_client,
            key=key,
            page=page,
            src=_raw_source_for_node(node),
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
    _ensure_html_dependencies()
    if not isinstance(rule, str) or not rule.strip():
        return []
    rule = _strip_rule_plus(rule)
    if not rule:
        return []
    if "@put" in rule.lower():
        rule = _process_put_directives(
            rule,
            node,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
        if not rule.strip():
            return []
    if _inline_template_rule_only(rule):
        expanded = _expand_inline_rule(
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
        core, pattern, replacement, first_only = _split_cleanup(expanded)
        text = _clean_text(core)
        if pattern:
            text = _clean_text(_apply_cleanup(text, pattern, replacement, first_only))
        return [text] if text else []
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
        values = _eval_rule_values(
            node,
            alt,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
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
    _ensure_html_dependencies()
    if not isinstance(rule, str) or not rule.strip():
        return []
    text = _strip_rule_plus(rule)
    reverse = text.startswith("-")
    if reverse:
        text = text[1:].strip()
    if "@put" in text.lower():
        text = _process_put_directives(
            text,
            node,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
        if not text.strip():
            return []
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
    rule = _strip_rule_plus(rule)
    if not rule:
        return ""
    if "@put" in rule.lower():
        rule = _process_put_directives(
            rule,
            node,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
        if not rule.strip():
            return ""
    # Legacy sources use bare numeric literals as fixed field values (for
    # example ``"kind": "0"``), not as invalid CSS selectors.
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", rule.strip()):
        return rule.strip()
    if _inline_template_rule_only(rule):
        expanded = _expand_inline_rule(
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
        core, pattern, replacement, first_only = _split_cleanup(expanded)
        value = _clean_text(core)
        if pattern:
            value = _clean_text(_apply_cleanup(value, pattern, replacement, first_only))
        return value
    if (
        _inline_template_has_rule(rule)
        and not _inline_template_attached_to_rule(rule)
        and not _JS_RE.search(rule)
    ):
        # URL/value templates mixing literal text with rule placeholders, e.g.
        # ``https://host/chapter?id={{$.chapterId}}&book={{$.bookId}}``.
        # These are common in JSON-backed chapter lists; they are rendered
        # against the current item rather than fed to a CSS/JSONPath selector.
        return _render_template(
            rule,
            key=key,
            page=page,
            charset="",
            is_url=False,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            node=node,
        ).strip()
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
                values = (
                    _eval_rule_values(
                        node,
                        piece,
                        base_url=base_url,
                        source=source,
                        js_state=js_state,
                        http_client=http_client,
                        key=key,
                        page=page,
                    )
                    if piece.strip()
                    else []
                )
                text = ""
                for value in values:
                    text = _tag_text(value)
                    if text.strip():
                        break
                pieces.append(text)
            raw = "".join(pieces)
            value_text = _clean_text(raw)
        else:
            values = _eval_rule_values(
                node,
                core,
                base_url=base_url,
                source=source,
                js_state=js_state,
                http_client=http_client,
                key=key,
                page=page,
            )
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
    rule = _strip_rule_plus(rule)
    if not rule:
        return []
    if "@put" in rule.lower():
        rule = _process_put_directives(
            rule,
            node,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            key=key,
            page=page,
        )
        if not rule.strip():
            return []
    if _inline_template_rule_only(rule):
        expanded = _expand_inline_rule(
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
        core, pattern, replacement, first_only = _split_cleanup(expanded)
        value = _clean_text(core)
        if pattern:
            value = _clean_text(_apply_cleanup(value, pattern, replacement, first_only))
        return [value] if value else []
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
            values = _eval_rule_values(
                node,
                core,
                base_url=base_url,
                source=source,
                js_state=js_state,
                http_client=http_client,
                key=key,
                page=page,
            )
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
        call_kwargs: dict[str, Any] = {
            "method": spec.method,
            "body": spec.body,
            "headers": headers or None,
            "encoding": spec.charset or None,
            "channel_id": "legado",
        }
        if not spec.follow_redirects:
            call_kwargs["follow_redirects"] = False
        try:
            return http_client.request_text_with_url(spec.url, **call_kwargs)
        except TypeError:
            if not spec.follow_redirects:
                raise ChannelError(
                    "HTTP 客户端不支持 followRedirect 选项", "network_error", "legado"
                ) from None
            # Custom test double with a narrower signature.
            pass
    if spec.method == "GET" and not spec.body and hasattr(http_client, "get_text"):
        text = http_client.get_text(
            spec.url,
            headers=headers or None,
            encoding=spec.charset or None,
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
    lower = rule.lower()
    template_field = (
        "@get" in lower
        or "@put" in lower
        or _inline_template_has_rule(rule)
        or (
            _inline_template_has_js(rule)
            and not _inline_template_attached_to_rule(rule)
        )
    )
    if template_field and not _JS_RE.search(rule):
        text = _render_template(
            rule,
            key=key,
            page=page,
            charset="",
            is_url=for_url,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
            node=root,
        ).strip()
    else:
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
    _ensure_html_dependencies()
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
            # Auxiliary ruleSearch fields (wordCount, other, ...) are often
            # used only for side effects such as ``@put:{bid:$.bookId}`` or
            # ``java.put(...)``.  They must run even though the search result
            # model does not store those columns, otherwise later detail/TOC
            # URL templates expand the saved variable as empty.
            consumed = {
                "name", "title", "author", "kind", "category",
                "lastchapter", "latestchapter", "intro", "coverurl",
                "cover", "bookurl",
            }
            for extra_key, extra_rule in rule_search.items():
                if str(extra_key).lower() in consumed or not isinstance(extra_rule, str):
                    continue
                lower_extra = extra_rule.lower()
                if any(
                    marker in lower_extra
                    for marker in (
                        "@put", "java.put", "source.put", "putvariable",
                        "setvariable",
                    )
                ):
                    try:
                        _resolve_field(
                            item, extra_rule, final_url,
                            **field_context
                        )
                    except Exception:
                        pass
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
    _ensure_html_dependencies()
    if not isinstance(source, Mapping):
        raise ChannelError("Legado 书源格式无效", "invalid_source")
    state = _js_state_for(source, js_state)
    base = _source_base(source)
    target = _abs_url(book_url, base)
    if not target:
        raise ChannelError(f"无效的书籍地址：{book_url}", "invalid_url")
    _prepare_book_context(
        state,
        source,
        book_url=target,
        title=meta.title if meta is not None else "",
        author=meta.author if meta is not None else "",
    )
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
            if isinstance(candidate, Mapping):
                # JS ``init`` commonly returns the normalized book object and
                # sets ``book.tocUrl`` as a side effect.  Field rules in such
                # sources address object properties (``title``, ``author``,
                # ``catalogUrl``), not markup.
                detail_root = dict(candidate)
                break
            if isinstance(candidate, Tag) or (
                isinstance(candidate, str) and candidate.strip()
            ):
                detail_root = candidate
                break
        if isinstance(detail_root, str):
            detail_root = _parse_html(detail_root)
        if isinstance(detail_root, Mapping) and isinstance(getattr(state, "book", None), dict):
            normalized = detail_root
            state.book["name"] = str(normalized.get("title") or normalized.get("name") or state.book.get("name") or "")
            state.book["author"] = str(normalized.get("author") or state.book.get("author") or "")
            state.book["intro"] = str(normalized.get("desc") or normalized.get("intro") or state.book.get("intro") or "")
            state.book["bookUrl"] = str(normalized.get("detailedUrl") or state.book.get("bookUrl") or target)
            toc_value = normalized.get("catalogUrl") or normalized.get("tocUrl")
            if toc_value:
                state.book["tocUrl"] = str(toc_value)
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
    _prepare_book_context(
        state,
        source,
        book_url=target,
        title=result.title,
        author=result.author,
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
    try:
        values = extract_elements(
            root,
            rule,
            base_url=base_url,
            source=source,
            js_state=js_state,
            http_client=http_client,
        )
    except Exception:
        # Legado sources commonly assume a "next page" field exists and throw
        # a JS/null error on the final page.  A failed optional next-page
        # probe simply means there is no continuation.
        return []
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
    _ensure_html_dependencies()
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
    list_rule = _strip_rule_plus(list_rule_raw)
    reverse = list_rule.startswith("-")
    list_rule = list_rule[1:].strip() if reverse else list_rule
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
        for raw_item in items:
            item = raw_item
            # JS chapterList rules return Jsoup Elements as markup strings
            # (direct legacy Element collections are materialized by the JS
            # bridge).  Field rules such as ``@text``/``@href`` still need a
            # Tag node to read attributes from.
            if isinstance(item, str) and "<" in item and ">" in item:
                soup = _parse_html(item)
                parsed_item = soup.find()
                if parsed_item is not None:
                    item = parsed_item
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
            chapter_map = getattr(state, "chapter_map", None)
            if isinstance(chapter_map, dict):
                book_ctx = getattr(state, "book", None)
                chapter_map[str(chapter_url)] = {
                    "url": str(chapter_url),
                    "title": str(title or ""),
                    "index": len(chapters) - 1,
                    "bookUrl": str(book_ctx.get("bookUrl") or "") if isinstance(book_ctx, dict) else "",
                }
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
    book_ctx = getattr(state, "book", None)
    if isinstance(book_ctx, dict) and _truthy(book_ctx.get("reverseToc")) and chapters:
        chapters.reverse()
        chapter_map = getattr(state, "chapter_map", None)
        for index, chapter in enumerate(chapters):
            chapter.index = index
            if isinstance(chapter_map, dict):
                entry = chapter_map.get(str(chapter.chapter_id))
                if isinstance(entry, dict):
                    entry["index"] = index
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
    book_ctx = getattr(state, "book", None)
    _prepare_chapter_context(
        state, start, str(book_ctx.get("bookUrl") or "") if isinstance(book_ctx, dict) else ""
    )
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
        if body:
            body = _html_content_to_text(body)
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


def _whole_js_directive(text: str) -> tuple[bool, str]:
    """Return ``(is_js, script)`` when the whole rule is an @js/<js> block."""
    stripped = str(text or "").lstrip("\ufeff").strip()
    match = re.match(r"(?is)^@js\s*:\s*(.*)$", stripped)
    if match:
        return True, match.group(1)
    match = re.match(r"(?is)^<js\b[^>]*>(.*)</js>\s*$", stripped)
    if match:
        return True, match.group(1)
    return False, ""


def _explore_style(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def _normalize_explore_entry(entry: Any, base_url: str) -> dict[str, Any] | None:
    if isinstance(entry, Mapping):
        title = str(
            entry.get("title")
            or entry.get("name")
            or entry.get("label")
            or ""
        ).strip()
        raw_url = str(
            entry.get("url")
            or entry.get("href")
            or entry.get("link")
            or ""
        ).strip()
        explicit_header = bool(
            entry.get("is_header")
            or entry.get("isHeader")
            or entry.get("header")
            or entry.get("isGroup")
        )
        style = _explore_style(entry.get("style"))
    elif isinstance(entry, str):
        text = entry.strip()
        if not text:
            return None
        explicit_header = False
        if "::" in text:
            title, raw_url = text.split("::", 1)
            title, raw_url = title.strip(), raw_url.strip()
        else:
            title, raw_url = text, ""
            if title.startswith("##"):
                title = title[2:].strip()
                explicit_header = True
        style = {}
    else:
        return None
    if not title and not raw_url:
        return None
    is_header = explicit_header or not raw_url or raw_url == "#"
    url = ""
    if not is_header:
        url = _abs_url(raw_url, base_url) if base_url else raw_url
        if not url:
            # Keep the template when the caller supplied relative categories
            # without a base URL; discovery must not silently discard them.
            url = raw_url
    return {
        "title": title or raw_url,
        "url": url,
        "is_header": bool(is_header),
        "style": style,
    }


def _normalize_explore_entry_list(value: Any, base_url: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for entry in value:
        normalized = _normalize_explore_entry(entry, base_url)
        if normalized is not None:
            result.append(normalized)
    return result


def parse_explore_categories(
    source: Mapping[str, Any],
    *,
    base_url: str = "",
    http_client: Any = None,
    js_state: Any = None,
) -> list[dict[str, Any]]:
    """Parse Legado ``exploreUrl`` line, JSON, or script forms.

    Every result has exactly ``title``, ``url``, ``is_header`` and ``style``.
    Header entries carry an empty URL and are never fetched.
    """
    if not isinstance(source, Mapping):
        raise ChannelError("Legado 书源格式无效", "invalid_source")
    raw = source.get("exploreUrl")
    if raw is None or raw == "":
        return []
    base = str(base_url or "").strip() or _source_base(source)
    state = _js_state_for(source, js_state)
    value: Any = raw
    if isinstance(raw, str):
        is_js, script = _whole_js_directive(raw)
        if is_js:
            value = _js_call(
                script,
                result="",
                base_url=base,
                source=source,
                js_state=state,
                http_client=http_client,
                key="",
                page=1,
            )
        elif _JS_RE.search(raw) or _inline_template_has_js(raw):
            value = _evaluate_js_template(
                raw,
                key="",
                page=1,
                base_url=base,
                source=source,
                js_state=state,
                http_client=http_client,
            )
    if isinstance(value, Mapping):
        for key in ("list", "data", "categories", "items"):
            nested = value.get(key)
            if isinstance(nested, (list, tuple, Mapping)):
                value = nested
                break
        else:
            value = [value]
    if isinstance(value, (list, tuple)):
        entries: list[Any] = []
        for item in value:
            if isinstance(item, str) and not str(item).strip().startswith(("{", "[")):
                entries.extend(
                    part.strip()
                    for part in re.split(r"&&|\r?\n", item)
                    if part.strip()
                )
            else:
                entries.append(item)
        return _normalize_explore_entry_list(entries, base)
    text = str(value or "").lstrip("\ufeff").strip()
    if not text:
        return []
    if text.startswith(("[", "{")):
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise ChannelError(
                f"exploreUrl 返回的 JSON 无效：{exc}", "invalid_json", "legado"
            ) from exc
        if isinstance(parsed, Mapping):
            for key in ("list", "data", "categories", "items"):
                if key in parsed:
                    parsed = parsed[key]
                    break
            else:
                parsed = [parsed]
        if isinstance(parsed, (list, tuple)):
            return _normalize_explore_entry_list(parsed, base)
    parts = [
        part.strip() for part in re.split(r"&&|\r?\n", text) if part.strip()
    ]
    return _normalize_explore_entry_list(parts, base)


def _extract_explore_results(
    rule: Mapping[str, Any],
    root: Any,
    final_url: str,
    *,
    source: Mapping[str, Any],
    js_state: Any,
    http_client: Any,
    page: int,
) -> list[tuple[OnlineBookMeta, str]]:
    _ensure_html_dependencies()
    list_rule = _field_rule(rule, "bookList", "list")
    if not list_rule:
        return []
    items = extract_list(
        root,
        list_rule,
        base_url=final_url,
        source=source,
        js_state=js_state,
        http_client=http_client,
        key="",
        page=int(page),
    )
    name_rule = _field_rule(rule, "name", "title")
    author_rule = _field_rule(rule, "author")
    kind_rule = _field_rule(rule, "kind", "category")
    last_rule = _field_rule(rule, "lastChapter", "latestChapter")
    intro_rule = _field_rule(rule, "intro")
    cover_rule = _field_rule(rule, "coverUrl", "cover")
    book_url_rule = _field_rule(rule, "bookUrl")
    context = dict(
        source=source,
        js_state=js_state,
        http_client=http_client,
        key="",
        page=int(page),
    )
    results: list[tuple[OnlineBookMeta, str]] = []
    for item in items:
        if not isinstance(item, (Mapping, Tag)) and BeautifulSoup is None:
            continue
        title = (
            _resolve_field(item, name_rule, final_url, **context)
            if name_rule
            else (_tag_text(item).strip() if isinstance(item, Tag) else "")
        )
        raw_book_url = (
            _resolve_field(item, book_url_rule, final_url, **context)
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
        meta = OnlineBookMeta(
            channel_id="legado",
            remote_id=legado_source_id_for_flow(_source_base(source)),
            title=title,
            author=_resolve_field(item, author_rule, final_url, **context),
            cover_url=_resolve_field(
                item, cover_rule, final_url, for_url=True, **context
            ),
            category=_resolve_field(item, kind_rule, final_url, **context),
            intro=_resolve_field(item, intro_rule, final_url, **context),
            latest_chapter=_resolve_field(item, last_rule, final_url, **context),
        )
        consumed = {
            "name", "title", "author", "kind", "category", "lastchapter",
            "latestchapter", "intro", "coverurl", "cover", "bookurl",
            "booklist", "list",
        }
        for extra_key, extra_rule in rule.items():
            if (
                str(extra_key).lower() in consumed
                or not isinstance(extra_rule, str)
            ):
                continue
            lower_extra = extra_rule.lower()
            if any(
                marker in lower_extra
                for marker in (
                    "@put", "java.put", "source.put", "putvariable",
                    "setvariable",
                )
            ):
                try:
                    _resolve_field(item, extra_rule, final_url, **context)
                except Exception:
                    pass
        results.append((meta, book_url))
    return results


def legado_explore(
    source: Mapping[str, Any],
    category_url: str,
    http_client: Any,
    *,
    page: int = 1,
    js_state: Any = None,
) -> list[tuple[OnlineBookMeta, str]]:
    """Run a Legado discovery category, preferring ruleExplore over ruleSearch."""
    if not isinstance(source, Mapping):
        raise ChannelError("Legado 书源格式无效", "invalid_source")
    state = _js_state_for(source, js_state)
    base = _source_base(source)
    page = int(page)
    candidates: list[Mapping[str, Any]] = []
    rule_explore = source.get("ruleExplore")
    if isinstance(rule_explore, Mapping) and any(
        isinstance(value, str) and value.strip()
        for value in rule_explore.values()
    ):
        candidates.append(rule_explore)
    rule_search = source.get("ruleSearch")
    if isinstance(rule_search, Mapping) and any(
        isinstance(value, str) and value.strip()
        for value in rule_search.values()
    ):
        candidates.append(rule_search)
    if not candidates:
        raise ChannelError("书源缺少发现规则和搜索规则", "invalid_source")
    url = str(category_url or "").strip()
    if not url:
        url = str(source.get("searchUrl") or "").strip()
    if not url:
        raise ChannelError("缺少发现分类地址", "invalid_argument", "legado")
    # A category generated by parse_explore_categories already carries the
    # source base; using it as the request base also preserves relative rules.
    text, final_url = _fetch(
        http_client,
        url,
        base,
        key="",
        page=page,
        source=source,
        js_state=state,
    )
    root = _parse_root(text)
    results = _extract_explore_results(
        candidates[0],
        root,
        final_url,
        source=source,
        js_state=state,
        http_client=http_client,
        page=page,
    )
    return results


def parse_login_ui(
    source: Mapping[str, Any],
    *,
    http_client: Any = None,
    js_state: Any = None,
) -> list[dict[str, Any]]:
    """Parse a Legado ``loginUi`` JSON array or @js/<js> dynamic form."""
    if not isinstance(source, Mapping):
        return []
    raw = source.get("loginUi")
    if raw is None or raw == "":
        return []
    base = _source_base(source)
    state = _js_state_for(source, js_state)
    value: Any = raw
    if isinstance(raw, str):
        is_js, script = _whole_js_directive(raw)
        if is_js:
            value = _js_call(
                script,
                result="",
                base_url=base,
                source=source,
                js_state=state,
                http_client=http_client,
                key="",
                page=1,
            )
        elif _JS_RE.search(raw) or _inline_template_has_js(raw):
            value = _evaluate_js_template(
                raw,
                key="",
                page=1,
                base_url=base,
                source=source,
                js_state=state,
                http_client=http_client,
            )
    if isinstance(value, str):
        text = value.lstrip("\ufeff").strip()
        if not text:
            return []
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return []
    if isinstance(value, Mapping):
        for key in ("fields", "items", "list", "ui"):
            if isinstance(value.get(key), (list, tuple)):
                value = value[key]
                break
        else:
            value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    aliases = {
        "input": "text",
        "textinput": "text",
        "edittext": "text",
        "passwd": "password",
        "pass": "password",
        "submit": "button",
        "btn": "button",
        "header": "title",
        "heading": "title",
        "textview": "title",
        "label": "title",
    }
    fields: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, str):
            stripped = item.strip()
            if not stripped:
                continue
            # Tolerate a JSON-encoded item inside the array.
            if stripped.startswith("{"):
                try:
                    item = json.loads(stripped)
                except (TypeError, ValueError):
                    item = {"type": "title", "name": stripped, "title": stripped}
            else:
                item = {"type": "title", "name": stripped, "title": stripped}
        if not isinstance(item, Mapping):
            continue
        kind_raw = str(item.get("type") or item.get("viewType") or "text").strip().lower()
        kind = aliases.get(kind_raw, kind_raw)
        if kind not in ("text", "password", "button", "title"):
            kind = "text"
        name = str(
            item.get("name") or item.get("key") or item.get("id") or ""
        ).strip()
        label = str(
            item.get("title")
            or item.get("label")
            or item.get("viewName")
            or item.get("hint")
            or item.get("name")
            or ("登录" if kind == "button" else "")
        ).strip()
        if not name:
            name = label
        action = str(item.get("action") or item.get("onClick") or "").strip()
        placeholder = str(
            item.get("placeholder") or item.get("hint") or ""
        ).strip()
        default_value = ""
        if kind != "password":
            raw_value = item.get("value")
            if raw_value is not None and not isinstance(raw_value, Mapping):
                default_value = str(raw_value)
        fields.append(
            {
                "name": name,
                "type": kind,
                "label": label or name,
                "title": label or name,
                "action": action,
                "value": default_value,
                "placeholder": placeholder,
                "style": _explore_style(item.get("style")),
            }
        )
    return fields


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
    "legado_explore",
    "legado_search",
    "legado_toc",
    "parse_explore_categories",
    "parse_login_ui",
    "source_uses_js",
]
