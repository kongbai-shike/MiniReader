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
import hashlib
import json
import logging
import math
import re
import threading
import time
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Mapping

from .channels.base import ChannelError

logger = logging.getLogger(__name__)

JS_RUNTIME_UNAVAILABLE_MESSAGE = "含 JS 脚本（当前环境缺少 JS 运行时）"
JS_TIMEOUT_SECONDS = 5.0
_MAX_ROUNDS = 512
_AUTO_FACTORY = object()
_factory_override: Any = _AUTO_FACTORY
_factory_lock = threading.RLock()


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
    java_values: dict[str, Any] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)
    cache: dict[str, Any] = field(default_factory=dict)
    logs: list[str] = field(default_factory=list)
    source_key: str = ""
    lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False
    )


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


def _http_call(
    http_client: Any,
    method: str,
    url: Any,
    *,
    base_url: str = "",
    body: Any = None,
    headers: Any = None,
) -> str:
    if http_client is None:
        raise ChannelError("缺少 HTTP 客户端", "network_error", "legado")
    target = _validate_http_url(url, base_url)
    header_map = _headers(headers)
    upper = str(method or "GET").upper()
    if upper not in ("GET", "POST"):
        raise ChannelError(f"不支持的请求方法：{upper}", "invalid_method", "legado")
    body_text: str | None = None
    if body is not None:
        if isinstance(body, (Mapping, list, tuple)):
            body_text = json.dumps(body, ensure_ascii=False)
        else:
            body_text = str(body)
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


def _rule_root(content: Any) -> Any:
    from . import legado_rules as rules

    if isinstance(content, str):
        return rules._parse_root(content)
    return content


def _element_html(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return json.dumps(value, ensure_ascii=False)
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
        _rule_root(content),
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
    root = _rule_root(content)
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
    root = _rule_root(content)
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
    padding = "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text + padding, validate=False)
    except Exception as exc:  # noqa: BLE001
        raise ChannelError(f"Base64 解码失败：{exc}", "js_error", "legado") from exc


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


def _handle_rpc(
    kind: str,
    args: list[Any],
    *,
    http_client: Any,
    state: JSState,
    base_url: str,
) -> Any:
    if kind in ("http.ajax", "http.connect"):
        return _http_call(
            http_client, "GET", args[0] if args else "", base_url=base_url
        )
    if kind == "http.get":
        return _http_call(
            http_client,
            "GET",
            args[0] if args else "",
            base_url=base_url,
            headers=args[1] if len(args) > 1 else None,
        )
    if kind == "http.post":
        return _http_call(
            http_client,
            "POST",
            args[0] if args else "",
            base_url=base_url,
            body=args[1] if len(args) > 1 else None,
            headers=args[2] if len(args) > 2 else None,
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
    if kind == "java.md5Encode":
        return hashlib.md5(str(args[0] if args else "").encode("utf-8")).hexdigest()
    if kind == "java.md5Encode16":
        digest = hashlib.md5(str(args[0] if args else "").encode("utf-8")).hexdigest()
        return digest[8:24]
    if kind == "java.base64Encode":
        return base64.b64encode(str(args[0] if args else "").encode("utf-8")).decode("ascii")
    if kind == "java.base64Decode":
        return _decode_base64(args[0] if args else "").decode("utf-8", errors="replace")
    if kind == "java.hexDecodeToString":
        text = str(args[0] if args else "").strip()
        try:
            return bytes.fromhex(text).decode("utf-8", errors="replace")
        except ValueError as exc:
            raise ChannelError(f"十六进制解码失败：{exc}", "js_error", "legado") from exc
    if kind == "java.timeFormat":
        return _time_format(args[0] if args else 0)
    if kind == "java.put":
        key = str(args[0]) if args else ""
        value = _jsonable(args[1] if len(args) > 1 else None)
        state.java_values[key] = value
        return None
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
    if kind == "cookie.set":
        url = str(args[0] if args else "")
        value = str(args[1] if len(args) > 1 else "")
        state.cookies[url] = value
        return None
    if kind == "cookie.remove":
        state.cookies.pop(str(args[0] if args else ""), None)
        return None
    if kind == "cache.put":
        key = str(args[0]) if args else ""
        state.cache[key] = _jsonable(args[1] if len(args) > 1 else None)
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
        throw new Error("Legado JS 重放请求不一致");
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
  function __var(name) { return globalThis[name]; }
  function __arg(args, idx) { return idx < args.length ? args[idx] : undefined; }
  function __nullable(value) { return value === undefined ? null : value; }

  globalThis.java = {
    ajax: function (url) { return __rpc("http.ajax", [String(url)]); },
    connect: function (url) { return __rpc("http.connect", [String(url)]); },
    get: function (first, headers) {
      if (arguments.length >= 2) {
        return __rpc("http.get", [String(first), __nullable(headers)]);
      }
      var key = String(first);
      if (/^https?:\/\//i.test(key)) {
        return __rpc("http.get", [key, null]);
      }
      if (!Object.prototype.hasOwnProperty.call(__seed.javaVars, key)) { return null; }
      return __clone(__seed.javaVars[key]);
    },
    post: function (url, body, headers) {
      return __rpc("http.post", [String(url), __nullable(body), __nullable(headers)]);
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
      return __rpc("java.getStringList", [
        String(rule), __nullable(c === undefined ? globalThis.result : c), Boolean(u)
      ]);
    },
    getElements: function (rule) {
      return __rpc("java.getElements", [String(rule), __nullable(globalThis.result)]);
    },
    md5Encode: function (s) { return __rpc("java.md5Encode", [String(s)]); },
    md5Encode16: function (s) { return __rpc("java.md5Encode16", [String(s)]); },
    base64Encode: function (s) { return __rpc("java.base64Encode", [String(s)]); },
    base64Decode: function (s) { return __rpc("java.base64Decode", [String(s)]); },
    hexDecodeToString: function (s) { return __rpc("java.hexDecodeToString", [String(s)]); },
    encodeURI: function (s) { return encodeURI(String(s)); },
    timeFormat: function (ts) { return __rpc("java.timeFormat", [ts]); },
    put: function (k, v) { return __rpc("java.put", [String(k), __nullable(v)]); },
    log: function (msg) { return __rpc("java.log", [String(msg)]); },
    toast: function (msg) { return __rpc("java.toast", [String(msg)]); }
  };
  // Legado book sources use both ``java.xxx`` and the unprefixed helper names.
  globalThis.md5Encode = java.md5Encode;
  globalThis.md5Encode16 = java.md5Encode16;
  globalThis.base64Encode = java.base64Encode;
  globalThis.base64Decode = java.base64Decode;
  globalThis.hexDecodeToString = java.hexDecodeToString;
  globalThis.timeFormat = java.timeFormat;
  globalThis.getString = java.getString;
  globalThis.getStringList = java.getStringList;
  globalThis.getElements = java.getElements;

  globalThis.source = {
    getVariable: function () { return __clone(__seed.sourceVariables); },
    putVariable: function (k, v) {
      if (k && typeof k === "object" && v === undefined) {
        return __rpc("source.putVariable", [null, k]);
      }
      return __rpc("source.putVariable", [String(k), __nullable(v)]);
    },
    getKey: function () { return __seed.sourceKey; }
  };

  globalThis.cookie = {
    getCookie: function (url, key) {
      var raw = __seed.cookies[String(url)] || "";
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
      return __rpc("cookie.set", [String(url), String(val)]);
    },
    removeCookie: function (url) { return __rpc("cookie.remove", [String(url)]); }
  };

  globalThis.cache = {
    get: function (key) {
      var k = String(key);
      if (!Object.prototype.hasOwnProperty.call(__seed.cache, k)) { return null; }
      return __clone(__seed.cache[k]);
    },
    put: function (key, val, saveTime) {
      return __rpc("cache.put", [String(key), __nullable(val), __nullable(saveTime)]);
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
  return JSON.stringify({type: "value", value: __value});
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
    script_text = "" if script is None else str(script)
    rpc_log: list[dict[str, Any]] = []

    with js_state.lock:
        for _round in range(_MAX_ROUNDS):
            seed = {
                "vars": vars_seed,
                "rpcLog": rpc_log,
                "javaVars": _jsonable(js_state.java_values),
                "sourceVariables": _jsonable(js_state.source_variables),
                "sourceKey": str(js_state.source_key or ""),
                "cookies": _jsonable(js_state.cookies),
                "cache": _jsonable(js_state.cache),
            }
            code = _build_code(script_text, seed)
            try:
                engine = _new_engine(actual_factory)
            except ChannelError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ChannelError(
                    f"无法初始化 JS 运行时：{exc}", "js_error", "legado"
                ) from exc
            try:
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
                if envelope.get("type") == "undefined":
                    return None
                return envelope.get("value")
            finally:
                _close_engine(engine)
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
