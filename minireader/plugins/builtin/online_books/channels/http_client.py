"""无第三方依赖的 HTTP 客户端（urllib），供在线书源统一使用。

特性：超时、对超时/连接错误/5xx 的有限重试（4xx 不重试）、只允许
http/https、响应大小上限、字符集/GB18030 回退解码、统一抛出 ChannelError。
不会记录或输出包含秘密头部的请求对象、配置或响应正文。
"""

from __future__ import annotations

import http.client
import io
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import gzip
import http.cookiejar
import zlib
from typing import Any, Mapping

from .base import ChannelError

DEFAULT_USER_AGENT = "MiniReader/1.0 (+online-books channel client)"
_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([^;\"'\s]+)", re.I)
_META_CHARSET_RE = re.compile(
    rb"<meta[^>]+charset\s*=\s*[\"']?\s*([a-zA-Z0-9._-]+)", re.I
)


def _transport_encodings() -> tuple[str, ...]:
    """Content codings this build can actually decode (optional codecs)."""
    result = ["gzip", "deflate"]
    try:
        import brotli  # type: ignore  # noqa: F401
        result.append("br")
    except Exception:
        pass
    try:
        import zstandard  # type: ignore  # noqa: F401
        result.append("zstd")
    except Exception:
        pass
    return tuple(result)


def _decompress_bounded(factory: Any, data: bytes, limit: int | None) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in factory(data):
        chunks.append(chunk)
        total += len(chunk)
        if limit is not None and total > limit:
            raise ChannelError(
                f"响应解压后超过大小上限（{limit} 字节）",
                "response_too_large",
                "",
                {"limit": limit},
            )
    return b"".join(chunks)


class _HttpOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject redirects that would leave the http/https schemes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        target = urllib.parse.urljoin(req.full_url, newurl)
        parts = urllib.parse.urlsplit(target)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                "重定向目标只允许 http/https 地址",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, target)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Expose 3xx responses to callers that need the raw ``Location`` header."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def _response_headers(headers: Any) -> dict[str, list[str]]:
    """Return a lowercase, multi-value copy of response headers."""
    result: dict[str, list[str]] = {}
    if headers is None:
        return result
    try:
        items = headers.items()
    except Exception:
        return result
    for key, value in items:
        result.setdefault(str(key).lower(), []).append(str(value))
    return result


def _short_snippet(data: bytes, limit: int = 180) -> str:
    snippet = data[:limit].decode("utf-8", errors="replace")
    return " ".join(snippet.split())[:limit]


def _decode_content_encoding(
    data: bytes, encoding: str, limit: int | None, cid: str
) -> bytes:
    """Undo HTTP transfer compression (gzip / deflate) within the size cap."""
    codings = [part.strip().lower() for part in str(encoding or "").split(",")]
    for coding in reversed(codings):
        if not coding or coding == "identity":
            continue
        try:
            if coding in ("gzip", "x-gzip"):
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                    data = stream.read(limit + 1 if limit is not None else -1)
            elif coding == "deflate":
                try:
                    decoder = zlib.decompressobj()
                    data = decoder.decompress(data, limit + 1 if limit is not None else 0)
                    data += decoder.flush()
                except zlib.error:
                    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    data = decoder.decompress(data, limit + 1 if limit is not None else 0)
                    data += decoder.flush()
            elif coding == "br":
                try:
                    import brotli  # type: ignore
                except Exception as exc:
                    raise ChannelError(
                        "当前环境缺少 Brotli 解码库", "invalid_response", cid
                    ) from exc
                data = _decompress_bounded(
                    lambda raw: [brotli.decompress(raw)], data, limit
                )
            elif coding in ("zstd", "zstandard"):
                try:
                    import zstandard  # type: ignore
                except Exception as exc:
                    raise ChannelError(
                        "当前环境缺少 Zstandard 解码库", "invalid_response", cid
                    ) from exc

                def _zstd_chunks(raw: bytes) -> Any:
                    reader = zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw))
                    with reader:
                        while True:
                            part = reader.read(65536)
                            if not part:
                                break
                            yield part

                data = _decompress_bounded(_zstd_chunks, data, limit)
            else:
                raise ChannelError(
                    f"不支持的响应压缩编码：{coding}", "invalid_response", cid
                )
        except ChannelError:
            raise
        except (OSError, EOFError, zlib.error) as exc:
            raise ChannelError(
                f"响应解压失败（{coding}）：{exc}", "invalid_response", cid
            ) from exc
        if limit is not None and len(data) > limit:
            raise ChannelError(
                f"响应解压后超过大小上限（{limit} 字节）",
                "response_too_large",
                cid,
                {"limit": limit},
            )
    return data


def _merge_headers(*sources: Mapping[str, Any] | None) -> dict[str, str]:
    """大小写不敏感地合并头部，后者覆盖前者。"""
    merged: dict[str, tuple[str, str]] = {}
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        for raw_key, raw_value in source.items():
            key = str(raw_key).strip()
            if not key:
                continue
            merged[key.lower()] = (key, str(raw_value))
    return {orig: value for orig, value in merged.values()}


class HttpClient:
    """带重试与安全校验的同步 HTTP 客户端。

    所有公开方法（``get_bytes`` / ``get_text`` / ``get_json``）在失败时只抛
    :class:`ChannelError`，并通过 ``code`` 区分 timeout / network_error /
    http_error / invalid_json / response_too_large / invalid_url。
    """

    def __init__(
        self,
        timeout: float = 10.0,
        retries: int = 1,
        backoff: float = 0.15,
        headers: Mapping[str, Any] | None = None,
        max_bytes: int | None = 4 * 1024 * 1024,
        user_agent: str = DEFAULT_USER_AGENT,
        channel_id: str = "",
    ) -> None:
        try:
            timeout_value = float(timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError("timeout 必须是大于 0 的数字") from exc
        if timeout_value <= 0:
            raise ValueError("timeout 必须是大于 0 的数字")
        if isinstance(retries, bool):
            retries_value = int(retries)
        else:
            try:
                retries_value = int(retries)
            except (TypeError, ValueError) as exc:
                raise ValueError("retries 必须是非负整数") from exc
        if retries_value < 0:
            raise ValueError("retries 必须是非负整数")
        try:
            backoff_value = float(backoff)
        except (TypeError, ValueError) as exc:
            raise ValueError("backoff 必须是非负数字") from exc
        if backoff_value < 0:
            raise ValueError("backoff 必须是非负数字")
        if max_bytes is not None:
            try:
                max_bytes = int(max_bytes)
            except (TypeError, ValueError) as exc:
                raise ValueError("max_bytes 必须是正整数或 None") from exc
            if max_bytes <= 0:
                raise ValueError("max_bytes 必须是正整数或 None")
        self.timeout = timeout_value
        self.retries = retries_value
        self.backoff = backoff_value
        self.max_bytes = max_bytes
        self.channel_id = str(channel_id or "")
        self.headers = _merge_headers(
            {"User-Agent": str(user_agent or DEFAULT_USER_AGENT), "Accept": "*/*"},
            headers,
        )
        self.cookie_jar = http.cookiejar.CookieJar()
        self._cookie_processor = urllib.request.HTTPCookieProcessor(self.cookie_jar)
        self._opener = urllib.request.build_opener(
            _HttpOnlyRedirectHandler(), self._cookie_processor
        )
        self._no_redirect_opener = urllib.request.build_opener(
            _NoRedirectHandler(), self._cookie_processor
        )

    # ---- Cookie 容器 ---------------------------------------------------
    def get_cookies_for_url(self, url: str) -> str:
        """Return the ``Cookie`` header value applicable to *url*."""
        try:
            request = urllib.request.Request(str(url))
            with self.cookie_jar._cookies_lock:  # type: ignore[attr-defined]
                self.cookie_jar.add_cookie_header(request)
            return str(request.get_header("Cookie", "") or "")
        except Exception:
            return ""

    def set_cookie(self, url: str, raw_cookie: str) -> None:
        """Store a raw ``Set-Cookie``/``name=value; ...`` header for *url*."""
        import http.cookies
        import email.message

        text = str(raw_cookie or "").strip()
        if not text:
            return
        parsed_url = urllib.parse.urlsplit(str(url))
        if parsed_url.scheme.lower() not in ("http", "https") or not parsed_url.hostname:
            raise ChannelError("Cookie 地址仅允许 http/https", "invalid_url", self.channel_id)
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(text)
        except Exception as exc:
            raise ChannelError(f"Cookie 格式无效：{exc}", "invalid_argument", self.channel_id) from exc
        message = email.message.Message()
        message["Set-Cookie"] = text
        response = urllib.request.addinfourl(
            io.BytesIO(b""), message, str(url), 200
        )
        request = urllib.request.Request(str(url))
        with self.cookie_jar._cookies_lock:  # type: ignore[attr-defined]
            self.cookie_jar.extract_cookies(response, request)

    def remove_cookies(self, url: str | None = None) -> None:
        """Clear cookies for one URL's host (or all cookies when omitted)."""
        if url is None:
            self.cookie_jar.clear()
            return
        host = (urllib.parse.urlsplit(str(url)).hostname or "").lower()
        if not host:
            return
        clear = self.cookie_jar.clear
        with self.cookie_jar._cookies_lock:  # type: ignore[attr-defined]
            for domain in list(self.cookie_jar._cookies):  # type: ignore[attr-defined]
                clean = domain.lstrip(".").lower()
                if host == clean or host.endswith("." + clean):
                    entries = self.cookie_jar._cookies[domain]  # type: ignore[attr-defined]
                    for path in list(entries):
                        bucket = entries[path]
                        for name in list(bucket):
                            if bucket[name].domain == domain:
                                # Keep the CookieJar's internal structures valid:
                                # clear() operates on domains, so remove below.
                                pass
            # CookieJar.clear() supports one domain at a time without raising
            # for absent domains.
            for domain in list(self.cookie_jar._cookies):  # type: ignore[attr-defined]
                clean = domain.lstrip(".").lower()
                if host == clean or host.endswith("." + clean):
                    clear(domain)

    def fork(self, channel_id: str = "") -> "HttpClient":
        """Create an isolated client with the same transport settings."""
        clone = object.__new__(HttpClient)
        clone.timeout = self.timeout
        clone.retries = self.retries
        clone.backoff = self.backoff
        clone.max_bytes = self.max_bytes
        clone.channel_id = str(channel_id or self.channel_id)
        clone.headers = dict(self.headers)
        clone.cookie_jar = http.cookiejar.CookieJar()
        clone._cookie_processor = urllib.request.HTTPCookieProcessor(clone.cookie_jar)
        clone._opener = urllib.request.build_opener(
            _HttpOnlyRedirectHandler(), clone._cookie_processor
        )
        clone._no_redirect_opener = urllib.request.build_opener(
            _NoRedirectHandler(), clone._cookie_processor
        )
        return clone

    # ---- 请求准备 -----------------------------------------------------
    @staticmethod
    def _encode_netloc(netloc: str, cid: str) -> str:
        """Return an ASCII netloc, IDNA-encoding the host and escaping userinfo."""
        try:
            netloc.encode("ascii")
            return netloc
        except UnicodeEncodeError:
            pass
        userinfo = ""
        hostport = netloc
        if "@" in netloc:
            userinfo, hostport = netloc.rsplit("@", 1)
            userinfo = urllib.parse.quote(
                userinfo, safe="!$&'()*+,;=-._~:%"
            ) + "@"
        if hostport.startswith("["):
            host, sep, port = hostport.partition("]")
            host += sep
        elif ":" in hostport:
            host, sep, port = hostport.rpartition(":")
            port = sep + port
        else:
            host, port = hostport, ""
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except (UnicodeError, ValueError) as exc:
            raise ChannelError(
                f"请求 URL 主机名无效：{host[:160]}", "invalid_url", cid
            ) from exc
        return userinfo + ascii_host + port

    @staticmethod
    def _encode_iri_component(value: str, safe: str) -> str:
        """Percent-encode spaces, non-ASCII and unsafe characters; keep % escapes."""
        return urllib.parse.quote(value or "", safe=safe + "%")

    def _prepare_url(self, url: str, params: Mapping[str, Any] | None = None) -> str:
        cid = self.channel_id
        if not isinstance(url, str) or not url.strip():
            raise ChannelError("请求 URL 不能为空", "invalid_url", cid)
        raw = url.strip()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            raise ChannelError("请求 URL 含有非法控制字符", "invalid_url", cid)
        parts = urllib.parse.urlsplit(raw)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            shown = scheme or "（空）"
            raise ChannelError(f"不支持的 URL 协议：{shown}，仅允许 http/https", "invalid_url", cid)
        if not parts.hostname:
            raise ChannelError("请求 URL 缺少主机名", "invalid_url", cid)
        # Legado book sources routinely put Chinese keywords or unescaped
        # braces/spaces in URLs.  urllib refuses to write a non-ASCII request
        # line, so normalise the URL (IDNA host, percent-encoded IRI parts)
        # after stripping the JSON request options that precede this path.
        parts = parts._replace(
            netloc=self._encode_netloc(parts.netloc, cid),
            path=self._encode_iri_component(
                parts.path, "/:@!$&'()*+,;=-._~"
            ),
            query=self._encode_iri_component(
                parts.query, "/?:@!$&'()*+,;=-._~[]"
            ),
            fragment=self._encode_iri_component(
                parts.fragment, "/?:@!$&'()*+,;=-._~"
            ),
        )
        if params is not None:
            if not isinstance(params, Mapping):
                raise ChannelError("查询参数必须是字典", "invalid_argument", cid)
            items = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            for key, value in params.items():
                if value is None:
                    continue
                if isinstance(value, (list, tuple)):
                    for item in value:
                        if item is not None:
                            items.append((str(key), str(item)))
                else:
                    items.append((str(key), str(value)))
            parts = parts._replace(query=urllib.parse.urlencode(items, doseq=True))
        return urllib.parse.urlunsplit(parts)

    def _resolve_options(
        self,
        timeout: float | None,
        retries: int | None,
        max_bytes: int | None,
        channel_id: str | None,
    ) -> tuple[float, int, int | None, str]:
        cid = self.channel_id if channel_id is None else str(channel_id)
        if timeout is None:
            timeout_value = self.timeout
        else:
            try:
                timeout_value = float(timeout)
            except (TypeError, ValueError) as exc:
                raise ChannelError("timeout 必须是大于 0 的数字", "invalid_argument", cid) from exc
            if timeout_value <= 0:
                raise ChannelError("timeout 必须是大于 0 的数字", "invalid_argument", cid)
        if retries is None:
            retries_value = self.retries
        else:
            try:
                if isinstance(retries, bool):
                    raise ValueError
                retries_value = int(retries)
            except (TypeError, ValueError) as exc:
                raise ChannelError("retries 必须是非负整数", "invalid_argument", cid) from exc
            if retries_value < 0:
                raise ChannelError("retries 必须是非负整数", "invalid_argument", cid)
        if max_bytes is None:
            limit = self.max_bytes
        else:
            try:
                limit = int(max_bytes)
            except (TypeError, ValueError) as exc:
                raise ChannelError("max_bytes 必须是正整数或 None", "invalid_argument", cid) from exc
            if limit <= 0:
                raise ChannelError("max_bytes 必须是正整数或 None", "invalid_argument", cid)
        return timeout_value, retries_value, limit, cid

    def _sleep_before_retry(self, attempt: int) -> None:
        delay = self.backoff * (2 ** attempt)
        if delay > 0:
            time.sleep(min(delay, 30.0))

    # ---- 底层请求 -----------------------------------------------------
    def _open(
        self,
        prepared: str,
        *,
        timeout: float,
        retries: int,
        limit: int | None,
        cid: str,
        call_headers: Mapping[str, Any] | None = None,
        method: str = "GET",
        body: bytes | None = None,
        follow_redirects: bool = True,
    ) -> tuple[bytes, str, int, str, dict[str, list[str]]]:
        attempts = retries + 1
        headers = _merge_headers(self.headers, call_headers)
        # Only advertise content codings this build can decode.  Optional
        # Brotli/Zstandard dependencies enable those paths transparently;
        # without them they are removed from the caller's Accept-Encoding.
        supported = _transport_encodings()
        for header_name in list(headers):
            if header_name.lower() != "accept-encoding":
                continue
            codings = [
                item.strip()
                for item in str(headers[header_name]).split(",")
                if item.strip()
                and item.split(";", 1)[0].strip().lower()
                in ("", "identity") + supported
            ]
            headers[header_name] = ", ".join(codings) if codings else "identity"
        host = urllib.parse.urlsplit(prepared).hostname or ""
        for attempt in range(attempts):
            request = urllib.request.Request(prepared, data=body, headers=headers, method=method)
            try:
                opener = self._opener if follow_redirects else self._no_redirect_opener
                with opener.open(request, timeout=timeout) as response:
                    status = int(getattr(response, "status", None) or response.getcode() or 0)
                    response_headers = getattr(response, "headers", None)
                    content_type = ""
                    if response_headers is not None:
                        content_type = str(response_headers.get("Content-Type", "") or "")
                    if limit is None:
                        data = response.read()
                    else:
                        data = response.read(limit + 1)
                        if len(data) > limit:
                            raise ChannelError(
                                f"响应超过大小上限（{limit} 字节）",
                                "response_too_large",
                                cid,
                                {"limit": limit},
                            )
                    content_encoding = ""
                    if response_headers is not None:
                        content_encoding = str(
                            response_headers.get("Content-Encoding", "") or ""
                        )
                    data = _decode_content_encoding(data, content_encoding, limit, cid)
                    final_url = str(getattr(response, "geturl", lambda: prepared)() or prepared)
                    final_parts = urllib.parse.urlsplit(final_url)
                    if final_parts.scheme.lower() not in ("http", "https") or not final_parts.hostname:
                        raise ChannelError(
                            "响应最终地址不是有效的 http/https URL",
                            "invalid_url",
                            cid,
                        )
                    return (
                        bytes(data),
                        content_type,
                        status,
                        final_url,
                        _response_headers(response_headers),
                    )
            except ChannelError:
                raise
            except urllib.error.HTTPError as exc:
                status = int(getattr(exc, "code", 0) or 0)
                reason = str(getattr(exc, "reason", "") or "").strip()
                body = b""
                try:
                    if 300 <= status < 400 and not follow_redirects:
                        body = exc.read() if limit is None else exc.read(limit + 1)
                        if limit is not None and len(body) > limit:
                            raise ChannelError(
                                f"响应超过大小上限（{limit} 字节）",
                                "response_too_large",
                                cid,
                            )
                    else:
                        body = exc.read(512) or b""
                except Exception:
                    body = b""
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                if 300 <= status < 400 and not follow_redirects:
                    error_headers = getattr(exc, "headers", None)
                    content_type = ""
                    if error_headers is not None:
                        content_type = str(error_headers.get("Content-Type", "") or "")
                    final_url = str(getattr(exc, "url", "") or prepared)
                    return (
                        bytes(body),
                        content_type,
                        status,
                        final_url,
                        _response_headers(error_headers),
                    )
                snippet = _short_snippet(body)  # 只取很短一段便于诊断，不记录请求头/配置
                message = f"HTTP {status} {reason}".strip()
                if snippet:
                    message += f"：{snippet}"
                if status >= 500 and attempt < attempts - 1:
                    self._sleep_before_retry(attempt)
                    continue
                err = ChannelError(message, "http_error", cid, {"status": status})
                err.status_code = status
                raise err
            except (TimeoutError, socket.timeout):
                if attempt < attempts - 1:
                    self._sleep_before_retry(attempt)
                    continue
                raise ChannelError(
                    f"请求超时（{timeout:g} 秒，共尝试 {attempts} 次）",
                    "timeout",
                    cid,
                    {"host": host, "attempts": attempts, "timeout": timeout},
                )
            except urllib.error.URLError as exc:
                reason = exc.reason
                if isinstance(reason, (TimeoutError, socket.timeout)):
                    error_code = "timeout"
                    message = f"请求超时（{timeout:g} 秒，共尝试 {attempts} 次）"
                else:
                    error_code = "network_error"
                    message = f"网络请求失败：{reason}"
                if attempt < attempts - 1:
                    self._sleep_before_retry(attempt)
                    continue
                raise ChannelError(
                    message,
                    error_code,
                    cid,
                    {"host": host, "attempts": attempts},
                )
            except (http.client.HTTPException, OSError) as exc:
                # 包括连接重置、连接被拒绝、分块读取中断等。
                if isinstance(exc, (TimeoutError, socket.timeout)):
                    error_code = "timeout"
                    message = f"请求超时（{timeout:g} 秒，共尝试 {attempts} 次）"
                else:
                    error_code = "network_error"
                    message = f"网络请求失败：{exc}"
                if attempt < attempts - 1:
                    self._sleep_before_retry(attempt)
                    continue
                raise ChannelError(
                    message,
                    error_code,
                    cid,
                    {"host": host, "attempts": attempts},
                )
            except ValueError as exc:
                raise ChannelError(f"无效的 URL：{exc}", "invalid_url", cid) from exc
        # 循环必定在 try 内 return/raise；这里仅作静态兜底。
        raise ChannelError("请求失败", "network_error", cid)

    def _request_raw(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        retries: int | None = None,
        max_bytes: int | None = None,
        channel_id: str | None = None,
        headers: Mapping[str, Any] | None = None,
        method: str = "GET",
        body: bytes | None = None,
        follow_redirects: bool = True,
    ) -> tuple[bytes, str, int, str, dict[str, list[str]]]:
        timeout_value, retries_value, limit, cid = self._resolve_options(
            timeout, retries, max_bytes, channel_id
        )
        prepared = self._prepare_url(url, params)
        return self._open(
            prepared,
            timeout=timeout_value,
            retries=retries_value,
            limit=limit,
            cid=cid,
            call_headers=headers,
            method=method,
            body=body,
            follow_redirects=follow_redirects,
        )

    # ---- 解码 ---------------------------------------------------------
    def _decode_text(
        self,
        data: bytes,
        content_type: str,
        *,
        encoding: str | None = None,
        errors: str = "strict",
    ) -> str:
        if not data:
            return ""
        candidates: list[str] = []
        if encoding:
            candidates.append(str(encoding))
        match = _CHARSET_RE.search(content_type or "")
        if match:
            candidates.append(match.group(1).strip())
        meta = _META_CHARSET_RE.search(data[:8192])
        if meta:
            try:
                candidates.append(meta.group(1).decode("ascii", errors="ignore"))
            except Exception:
                pass
        candidates.extend(["utf-8-sig", "utf-8"])
        seen: set[str] = set()
        for candidate in candidates:
            key = candidate.lower()
            if key in seen:
                continue
            seen.add(key)
            try:
                text = data.decode(candidate, errors=errors)
            except (UnicodeDecodeError, LookupError):
                continue
            return text.lstrip("\ufeff")
        # Statistical fallback for legacy Chinese pages with no declaration
        # or a wrong declaration.  Only trust a high-confidence result;
        # otherwise the deterministic gb18030/UTF-8 fallbacks above apply.
        try:
            import charset_normalizer  # type: ignore

            best = charset_normalizer.from_bytes(data).best()
            if best is not None and best.encoding:
                name = str(best.encoding)
                coherence = float(getattr(best, "percent_coherence", 0.0) or 0.0)
                chaos = float(getattr(best, "percent_chaos", 1.0) or 0.0)
                normalized_name = name.lower().replace("_", "-")
                # ``percent_coherence`` measures language-aware coherence.
                # charset-normalizer reports 0% for CJK text (including
                # Big5/GBK pages with no detected language), so requiring a
                # high coherence value here would reject perfectly valid
                # legacy Chinese pages.  Low chaos (the share of bytes that
                # look like noise) is the meaningful confidence check for
                # those encodings.
                cjk_encoding = normalized_name in (
                    "gb18030", "gbk", "gb2312", "big5", "big5hkscs", "cp950",
                )
                if chaos <= 20.0 and (coherence >= 60.0 or cjk_encoding) and normalized_name in (
                    "gb18030", "gbk", "gb2312", "big5", "big5hkscs", "cp950", "utf-8", "utf-16",
                ):
                    return str(best).lstrip("\ufeff")
        except Exception:
            pass
        try:
            return data.decode("gb18030", errors=errors).lstrip("\ufeff")
        except (UnicodeDecodeError, LookupError):
            pass
        return data.decode("utf-8", errors="replace")

    # ---- 公开接口 -----------------------------------------------------
    def get_bytes(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        retries: int | None = None,
        max_bytes: int | None = None,
        channel_id: str | None = None,
        headers: Mapping[str, Any] | None = None,
    ) -> bytes:
        data, _content_type, _status, _final_url, _headers = self._request_raw(
            url,
            params,
            timeout=timeout,
            retries=retries,
            max_bytes=max_bytes,
            channel_id=channel_id,
            headers=headers,
        )
        return data

    def get_text(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        retries: int | None = None,
        max_bytes: int | None = None,
        channel_id: str | None = None,
        headers: Mapping[str, Any] | None = None,
        encoding: str | None = None,
        errors: str = "strict",
    ) -> str:
        data, content_type, _status, _final_url, _headers = self._request_raw(
            url,
            params,
            timeout=timeout,
            retries=retries,
            max_bytes=max_bytes,
            channel_id=channel_id,
            headers=headers,
        )
        return self._decode_text(data, content_type, encoding=encoding, errors=errors)

    def get_json(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        retries: int | None = None,
        max_bytes: int | None = None,
        channel_id: str | None = None,
        headers: Mapping[str, Any] | None = None,
        encoding: str | None = None,
    ) -> Any:
        data, content_type, _status, _final_url, _headers = self._request_raw(
            url,
            params,
            timeout=timeout,
            retries=retries,
            max_bytes=max_bytes,
            channel_id=channel_id,
            headers=headers,
        )
        text = self._decode_text(data, content_type, encoding=encoding, errors="strict")
        if not text.strip():
            raise ChannelError(
                "服务器返回了空响应，无法解析为 JSON",
                "invalid_json",
                channel_id or self.channel_id,
            )
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ChannelError(
                f"服务器返回的内容不是合法 JSON：{exc}",
                "invalid_json",
                channel_id or self.channel_id,
            ) from exc

    def _body_bytes(self, body: Any, encoding: str | None) -> bytes | None:
        if body is None:
            return None
        if isinstance(body, bytes):
            return body
        if not isinstance(body, str):
            raise ChannelError("请求体必须是字符串或字节", "invalid_argument", self.channel_id)
        return body.encode(encoding or "utf-8", errors="strict")

    def request_bytes(
        self,
        url: str,
        *,
        method: str = "GET",
        body: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        retries: int | None = None,
        max_bytes: int | None = None,
        channel_id: str | None = None,
        encoding: str | None = None,
    ) -> bytes:
        data, _ct, _status, _url = self.request_bytes_with_url(
            url,
            method=method,
            body=body,
            params=params,
            headers=headers,
            timeout=timeout,
            retries=retries,
            max_bytes=max_bytes,
            channel_id=channel_id,
            encoding=encoding,
        )
        return data

    def request_bytes_with_url(
        self,
        url: str,
        *,
        method: str = "GET",
        body: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        retries: int | None = None,
        max_bytes: int | None = None,
        channel_id: str | None = None,
        encoding: str | None = None,
        follow_redirects: bool = True,
    ) -> tuple[bytes, str]:
        method = str(method or "GET").upper()
        raw_body = self._body_bytes(body, encoding)
        data, _ct, _status, final_url, _headers = self._request_raw(
            url,
            params,
            timeout=timeout,
            retries=retries,
            max_bytes=max_bytes,
            channel_id=channel_id,
            headers=headers,
            method=method,
            body=raw_body,
            follow_redirects=follow_redirects,
        )
        return data, final_url

    def request_text(
        self,
        url: str,
        *,
        method: str = "GET",
        body: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        retries: int | None = None,
        max_bytes: int | None = None,
        channel_id: str | None = None,
        encoding: str | None = None,
        errors: str = "strict",
        follow_redirects: bool = True,
    ) -> str:
        text, _final_url = self.request_text_with_url(
            url,
            method=method,
            body=body,
            params=params,
            headers=headers,
            timeout=timeout,
            retries=retries,
            max_bytes=max_bytes,
            channel_id=channel_id,
            encoding=encoding,
            errors=errors,
            follow_redirects=follow_redirects,
        )
        return text

    def request_text_with_url(
        self,
        url: str,
        *,
        method: str = "GET",
        body: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        retries: int | None = None,
        max_bytes: int | None = None,
        channel_id: str | None = None,
        encoding: str | None = None,
        errors: str = "strict",
        follow_redirects: bool = True,
    ) -> tuple[str, str]:
        method = str(method or "GET").upper()
        raw_body = self._body_bytes(body, encoding)
        data, content_type, _status, final_url, _headers = self._request_raw(
            url,
            params,
            timeout=timeout,
            retries=retries,
            max_bytes=max_bytes,
            channel_id=channel_id,
            headers=headers,
            method=method,
            body=raw_body,
            follow_redirects=follow_redirects,
        )
        text = self._decode_text(data, content_type, encoding=encoding, errors=errors)
        return text, final_url

    def request_response(
        self,
        url: str,
        *,
        method: str = "GET",
        body: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        retries: int | None = None,
        max_bytes: int | None = None,
        channel_id: str | None = None,
        encoding: str | None = None,
        errors: str = "replace",
        follow_redirects: bool = True,
    ) -> dict[str, Any]:
        """Perform a request and keep status, final URL and response headers.

        Legado's ``java.get``/``Response.headers`` need the raw 3xx response to
        discover a redirect target.  The regular ``get_*`` helpers still follow
        redirects and return only decoded content.
        """
        method_text = str(method or "GET").upper()
        raw_body = self._body_bytes(body, encoding)
        data, content_type, status, final_url, response_headers = self._request_raw(
            url,
            params,
            timeout=timeout,
            retries=retries,
            max_bytes=max_bytes,
            channel_id=channel_id,
            headers=headers,
            method=method_text,
            body=raw_body,
            follow_redirects=follow_redirects,
        )
        return {
            "body": self._decode_text(data, content_type, encoding=encoding, errors=errors),
            "url": final_url,
            "final_url": final_url,
            "status": status,
            "status_code": status,
            "headers": response_headers,
            "content_type": content_type,
            "bytes": data,
        }


HTTPClient = HttpClient

__all__ = ["HttpClient", "HTTPClient", "DEFAULT_USER_AGENT"]
