"""无第三方依赖的 HTTP 客户端（urllib），供在线书源统一使用。

特性：超时、对超时/连接错误/5xx 的有限重试（4xx 不重试）、只允许
http/https、响应大小上限、字符集/GB18030 回退解码、统一抛出 ChannelError。
不会记录或输出包含秘密头部的请求对象、配置或响应正文。
"""

from __future__ import annotations

import http.client
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping

from .base import ChannelError

DEFAULT_USER_AGENT = "MiniReader/1.0 (+online-books channel client)"
_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([^;\"'\s]+)", re.I)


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


def _short_snippet(data: bytes, limit: int = 180) -> str:
    snippet = data[:limit].decode("utf-8", errors="replace")
    return " ".join(snippet.split())[:limit]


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
        self._opener = urllib.request.build_opener(_HttpOnlyRedirectHandler())

    # ---- 请求准备 -----------------------------------------------------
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
    ) -> tuple[bytes, str, int, str]:
        attempts = retries + 1
        headers = _merge_headers(self.headers, call_headers)
        host = urllib.parse.urlsplit(prepared).hostname or ""
        for attempt in range(attempts):
            request = urllib.request.Request(prepared, data=body, headers=headers, method=method)
            try:
                with self._opener.open(request, timeout=timeout) as response:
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
                    final_url = str(getattr(response, "geturl", lambda: prepared)() or prepared)
                    final_parts = urllib.parse.urlsplit(final_url)
                    if final_parts.scheme.lower() not in ("http", "https") or not final_parts.hostname:
                        raise ChannelError(
                            "响应最终地址不是有效的 http/https URL",
                            "invalid_url",
                            cid,
                        )
                    return bytes(data), content_type, status, final_url
            except ChannelError:
                raise
            except urllib.error.HTTPError as exc:
                status = int(getattr(exc, "code", 0) or 0)
                reason = str(getattr(exc, "reason", "") or "").strip()
                body = b""
                try:
                    body = exc.read(512) or b""
                except Exception:
                    body = b""
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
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
    ) -> tuple[bytes, str, int, str]:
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
        candidates.extend(["utf-8-sig", "utf-8", "gb18030"])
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
        data, _content_type, _status, _final_url = self._request_raw(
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
        data, content_type, _status, _final_url = self._request_raw(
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
        data, content_type, _status, _final_url = self._request_raw(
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
    ) -> tuple[bytes, str]:
        method = str(method or "GET").upper()
        raw_body = self._body_bytes(body, encoding)
        data, _ct, _status, final_url = self._request_raw(
            url,
            params,
            timeout=timeout,
            retries=retries,
            max_bytes=max_bytes,
            channel_id=channel_id,
            headers=headers,
            method=method,
            body=raw_body,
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
    ) -> tuple[str, str]:
        method = str(method or "GET").upper()
        raw_body = self._body_bytes(body, encoding)
        data, content_type, _status, final_url = self._request_raw(
            url,
            params,
            timeout=timeout,
            retries=retries,
            max_bytes=max_bytes,
            channel_id=channel_id,
            headers=headers,
            method=method,
            body=raw_body,
        )
        text = self._decode_text(data, content_type, encoding=encoding, errors=errors)
        return text, final_url


HTTPClient = HttpClient

__all__ = ["HttpClient", "HTTPClient", "DEFAULT_USER_AGENT"]
