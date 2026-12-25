"""Legado custom book-source channel adapter (pure Python, no Qt)."""

from __future__ import annotations

import copy
import logging
import re
import threading
import time
import urllib.parse
from collections.abc import Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from .base import (
    ChannelAdapter,
    ChannelCapabilities,
    ChannelError,
    ChannelHealth,
    ChannelManifest,
)
from .http_client import HttpClient
from ..legado_rules import (
    legado_book_info,
    legado_content,
    legado_explore,
    legado_search,
    legado_toc,
    parse_explore_categories,
    parse_login_ui,
    _whole_js_directive,
)
from ..legado_js import build_js_state, eval_js
from ..legado_sessions import (
    LegadoSessionStore,
    is_secret_key,
    normalize_cookie_url,
    strip_secrets,
)
from ..legado_store import JS_UNSUPPORTED_REASON, LegadoSourceRecord, LegadoSourceStore
from ..models import OnlineBookMeta, OnlineChapter

logger = logging.getLogger(__name__)

LEGADO_CHANNEL_ID = "legado"
EMPTY_SOURCES_MESSAGE = "尚未启用任何 Legado 书源，请在书源管理中导入并启用"


def _author_match_key(value: Any) -> str:
    text = str(value or "").strip().casefold()
    text = text.removeprefix("作者:")
    text = text.removeprefix("作者：")
    return "".join(text.split())


def build_legado_manifest() -> ChannelManifest:
    return ChannelManifest(
        id=LEGADO_CHANNEL_ID,
        name="Legado 自定义书源",
        version="1.0.0",
        provider="Legado 兼容书源",
        description="导入本地或订阅 Legado 书源；纯规则与可运行 JS 规则书源支持搜索、详情、目录与正文。",
        capabilities=ChannelCapabilities(
            search=True,
            search_by_author=True,
            book_detail=True,
            toc=True,
            chapter_content=True,
            latest_chapter=True,
            cover=True,
            requires_auth=False,
        ),
        config_schema={},
        compliance_note="仅支持 HTTP/HTTPS 请求；含 JS 的书源在本机沙箱中运行，缺少 JS 运行时的环境仅执行纯规则书源。",
        available=True,
    )


class LegadoChannelAdapter(ChannelAdapter):
    """Bridge enabled runnable Legado sources into the channel pipeline."""

    def __init__(
        self,
        http_client: Any = None,
        *,
        store: LegadoSourceStore | None = None,
        data_dir: Path | str | None = None,
        max_workers: int = 4,
        max_sources: int = 15,
        max_pages: int = 20,
        session_store: LegadoSessionStore | None = None,
    ) -> None:
        super().__init__(build_legado_manifest(), http_client=http_client)
        base_dir = (
            Path(data_dir)
            if data_dir is not None
            else Path(store.data_dir)
            if store is not None
            else Path.cwd() / "legado_data"
        )
        if store is None:
            store = LegadoSourceStore(base_dir)
        self.store = store
        self.session_store = session_store if session_store is not None else LegadoSessionStore(base_dir)
        self.http_client = http_client if http_client is not None else HttpClient()
        self.max_workers = max(1, int(max_workers or 1))
        self.max_sources = max(1, int(max_sources or 1))
        self.max_pages = max(1, int(max_pages or 1))
        # Legado evaluates every rule stage inside one long-lived JS runtime per
        # source.  Rules communicate through ``java.put`` / ``java.get`` and
        # ``source.setVariable`` (for example book-info stores a chapter page
        # that the TOC script reads back), so keep that state across calls.
        self._js_states: dict[str, Any] = {}
        self._js_states_lock = threading.Lock()
        self._clients: dict[str, Any] = {}
        self._clients_lock = threading.Lock()
        self._rate_lock = threading.Lock()
        self._rate_next: dict[str, float] = {}
        self._session_lock = threading.RLock()
        self._session_clients_synced: set[str] = set()
        self._session_state_snapshots: dict[str, tuple[str, dict[str, Any]]] = {}

    def _source_client(self, record: LegadoSourceRecord) -> Any:
        """Each source gets its own cookie jar and transport settings."""
        if isinstance(self.http_client, HttpClient):
            with self._clients_lock:
                client = self._clients.get(record.source_id)
                if client is None:
                    client = self.http_client.fork(record.source_id)
                    self._clients[record.source_id] = client
        else:
            client = self.http_client
        self._restore_session_cookies(record, client)
        return client

    def _restore_session_cookies(self, record: LegadoSourceRecord, client: Any) -> None:
        """Restore persisted cookies into a per-source jar exactly once."""
        sid = record.source_id
        with self._session_lock:
            if sid in self._session_clients_synced:
                return
            self._session_clients_synced.add(sid)
            session = self.session_store.get(sid)
            if session is None:
                return
            set_cookie = getattr(client, "set_cookie", None)
            if not callable(set_cookie):
                return
            for url, raw in session.cookies.items():
                try:
                    for part in str(raw).split(";"):
                        pair = part.strip()
                        if pair:
                            set_cookie(url, pair)
                except Exception:  # noqa: BLE001 - stale cookie must not block loading
                    logger.warning("无法恢复 Legado 书源的 Cookie 条目")

    def _cookie_entries_from_client(self, client: Any, record: LegadoSourceRecord) -> dict[str, str] | None:
        """Return canonical URL -> Cookie header entries from a jar, if enumerable."""
        jar = getattr(client, "cookie_jar", None)
        if jar is None:
            return None
        raw = record.raw if isinstance(record.raw, Mapping) else {}
        base = str(raw.get("bookSourceUrl") or "").strip()
        try:
            parsed_base = urllib.parse.urlsplit(base)
            base_scheme = parsed_base.scheme if parsed_base.scheme in ("http", "https") else "https"
        except ValueError:
            base_scheme = "https"
        grouped: dict[str, list[str]] = {}
        try:
            cookies = list(jar)
        except Exception:  # noqa: BLE001
            return None
        for cookie in cookies:
            try:
                name = str(cookie.name or "").strip()
                value = str(cookie.value or "")
                if not name:
                    continue
                domain = str(cookie.domain or "").lstrip(".").strip()
                if not domain:
                    continue
                scheme = "https" if bool(cookie.secure) or base_scheme == "https" else "http"
                path = str(cookie.path or "/")
                if not path.startswith("/"):
                    path = "/" + path
                key = f"{scheme}://{domain}{path}"
                grouped.setdefault(key, []).append(f"{name}={value}")
            except Exception:  # noqa: BLE001
                continue
        return {url: "; ".join(parts) for url, parts in grouped.items() if parts}

    def _sync_session_after_call(
        self, record: LegadoSourceRecord, state: Any = None
    ) -> None:
        """Persist cookie jar and loginHeader/loginInfo changes, never form data."""
        sid = record.source_id
        updates: dict[str, Any] = {}
        client = self._source_client(record)
        cookie_entries = self._cookie_entries_from_client(client, record)
        if cookie_entries is None:
            # A custom/mock client may only expose URL-scoped accessors.
            getter = getattr(client, "get_cookies_for_url", None)
            if callable(getter):
                existing = self.session_store.get(sid)
                base = str((record.raw if isinstance(record.raw, Mapping) else {}).get("bookSourceUrl") or "")
                urls = set(existing.cookies.keys()) if existing else set()
                if base:
                    urls.add(base)
                entries: dict[str, str] = {}
                for url in urls:
                    try:
                        header = str(getter(url) or "").strip()
                    except Exception:  # noqa: BLE001
                        continue
                    if header:
                        entries[url] = header
                if entries:
                    cookie_entries = entries
        if cookie_entries is not None:
            session = self.session_store.get(sid)
            previous = dict(session.cookies) if session is not None else {}
            # The live jar is authoritative for this source; canonical keys may
            # differ from pasted URL scopes after the first sync.
            if cookie_entries != previous:
                updates["cookies"] = cookie_entries
                updates["replace_cookies"] = True
        if state is not None:
            source_info = getattr(state, "source_info", {})
            if isinstance(source_info, Mapping):
                header = str(source_info.get("loginHeader") or "")
                info = source_info.get("loginInfo")
                info_map = dict(info) if isinstance(info, Mapping) else {}
                with self._session_lock:
                    snapshot = self._session_state_snapshots.get(sid)
                if snapshot is not None:
                    old_header, old_info = snapshot
                    if header != old_header:
                        updates["login_header"] = header
                    if info_map != old_info:
                        updates["login_info"] = info_map
                else:
                    with self._session_lock:
                        self._session_state_snapshots[sid] = (header, copy.deepcopy(info_map))
        if updates:
            try:
                self.session_store.update(sid, **updates)
            except Exception:  # noqa: BLE001 - persistence failure must not crash rules
                logger.warning("无法保存 Legado 会话状态")
            if state is not None and isinstance(getattr(state, "source_info", None), Mapping):
                info = state.source_info.get("loginInfo")
                with self._session_lock:
                    self._session_state_snapshots[sid] = (
                        str(state.source_info.get("loginHeader") or ""),
                        copy.deepcopy(dict(info)) if isinstance(info, Mapping) else {},
                    )

    def _rate_for_record(self, record: LegadoSourceRecord) -> float:
        raw = record.raw if isinstance(record.raw, Mapping) else {}
        text = str(raw.get("concurrentRate") or "").strip().lower()
        if not text or text in ("0", "0/0", "0/0ms"):
            return 0.0
        try:
            if "/" in text:
                count_text, window_text = text.split("/", 1)
                count = float(count_text)
                window_text = window_text.strip()
                if window_text.endswith(("ms", "毫秒")):
                    unit_ms = True
                elif window_text.endswith(("s", "秒")):
                    unit_ms = False
                else:
                    # Legado's count/window form uses milliseconds by default
                    # (``1/1000`` means one request per second).
                    unit_ms = True
                number_text = "".join(
                    ch for ch in window_text if ch.isdigit() or ch == "."
                )
                number = float(number_text or "1")
                window_ms = number if unit_ms else number * 1000.0
                if count <= 0 or window_ms <= 0:
                    return 0.0
                return window_ms / count
            if text.endswith(("ms", "毫秒")):
                tail = text[:-2]
                return float(
                    "".join(ch for ch in tail if ch.isdigit() or ch == ".") or "1"
                )
            if text.endswith(("s", "秒")):
                tail = text[:-1]
                return (
                    float("".join(ch for ch in tail if ch.isdigit() or ch == ".") or "1")
                    * 1000.0
                )
            return float(text)
        except (TypeError, ValueError, ZeroDivisionError):
            return 0.0

    def _acquire_rate(self, record: LegadoSourceRecord) -> None:
        """Lightweight per-source spacing without serialising different hosts."""
        interval_ms = min(self._rate_for_record(record), 2000.0)
        if interval_ms <= 0:
            return
        sid = record.source_id
        with self._rate_lock:
            now = time.monotonic()
            due = max(now, self._rate_next.get(sid, now))
            self._rate_next[sid] = due + interval_ms / 1000.0
        wait = min(max(0.0, due - now), 2.0)
        if wait > 0:
            time.sleep(wait)

    def _runtime_js_state(self, record: LegadoSourceRecord) -> Any:
        with self._js_states_lock:
            state = self._js_states.get(record.source_id)
            if state is None:
                state = build_js_state(record.raw)
                session = self.session_store.get(record.source_id)
                if session is not None:
                    if session.login_header:
                        state.source_info["loginHeader"] = session.login_header
                    if session.login_info:
                        state.source_info["loginInfo"] = copy.deepcopy(session.login_info)
                    state.source_info.setdefault("loginHeader", "")
                    state.source_info.setdefault("loginInfo", {})
                state.source_info.setdefault("loginHeader", "")
                state.source_info.setdefault("loginInfo", {})
                with self._session_lock:
                    self._session_state_snapshots[record.source_id] = (
                        str(state.source_info.get("loginHeader") or ""),
                        copy.deepcopy(
                            state.source_info.get("loginInfo")
                            if isinstance(state.source_info.get("loginInfo"), Mapping)
                            else {}
                        ),
                    )
                self._js_states[record.source_id] = state
            client = self._source_client(record)
            raw = record.raw if isinstance(record.raw, Mapping) else {}
            if hasattr(client, "get_cookies_for_url"):
                state.cookie_get = client.get_cookies_for_url
                state.cookie_sink = client.set_cookie
                remove = getattr(client, "remove_cookies", None)
                state.cookie_remove = remove

                def cookie_replace(
                    url: str, value: str, _client: Any = client, _remove: Any = remove
                ) -> None:
                    if callable(_remove):
                        _remove(url)
                    _client.set_cookie(url, value)

                state.cookie_replace = cookie_replace
                base = str(raw.get("bookSourceUrl") or "").strip()
                if base:
                    existing = client.get_cookies_for_url(base)
                    if existing:
                        state.cookies[base] = existing
            else:
                state.cookie_get = None
                state.cookie_sink = None
                state.cookie_remove = None
                state.cookie_replace = None
            return state

    # ----------------------------------------------------------- discovery
    def _enabled_records(self) -> list[LegadoSourceRecord]:
        return self.store.query_sources(
            enabled_only=True, runnable_only=True, offset=0, limit=None
        )[: self.max_sources]

    def _search_one(
        self,
        record: LegadoSourceRecord,
        query: str,
        *,
        page: int,
        persist: bool = True,
        by: str = "title",
    ) -> list[OnlineBookMeta]:
        self._acquire_rate(record)
        state = self._runtime_js_state(record)
        results = legado_search(
            record.raw,
            query,
            self._source_client(record),
            page=page,
            js_state=state,
        )
        self._sync_session_after_call(record, state)
        metas: list[OnlineBookMeta] = []
        for meta, book_url in results:
            remote_id = f"{record.source_id}|{book_url}"
            metas.append(replace(meta, channel_id=LEGADO_CHANNEL_ID, remote_id=remote_id))
        if str(by or "title").lower() == "author":
            wanted = _author_match_key(query)
            with_author = [meta for meta in metas if _author_match_key(meta.author)]
            if metas and not with_author:
                logger.info(
                    "Legado 书源 %s 未返回作者字段，无法确认按作者检索结果",
                    record.name,
                )
            metas = [
                meta
                for meta in with_author
                if wanted
                and (
                    wanted in _author_match_key(meta.author)
                    or _author_match_key(meta.author) in wanted
                )
            ]
        if persist:
            self.store.mark_checked(record.source_id, error="")
        return metas

    # -------------------------------------------------------- base hooks
    def _do_search(
        self, query: str, *, by: str = "title", page: int = 1
    ) -> list[OnlineBookMeta]:
        records = self._enabled_records()
        if not records:
            return []
        aggregated: list[OnlineBookMeta] = []
        workers = min(self.max_workers, len(records))
        if workers <= 1:
            for record in records:
                try:
                    aggregated.extend(self._search_one(record, query, page=page, by=by))
                except Exception as exc:  # noqa: BLE001 - isolate each source
                    self.store.mark_checked(record.source_id, error=_error_text(exc))
            return aggregated
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(self._search_one, record, query, page=page, by=by): record
                for record in records
            }
            for future in as_completed(futures):
                record = futures[future]
                try:
                    aggregated.extend(future.result())
                except Exception as exc:  # noqa: BLE001 - isolate each source
                    self.store.mark_checked(record.source_id, error=_error_text(exc))
        return aggregated

    def _resolve_remote(self, remote_id: str) -> tuple[LegadoSourceRecord, str]:
        text = str(remote_id or "")
        source_id, sep, book_url = text.partition("|")
        if not sep or not source_id or not book_url:
            raise ChannelError(f"无效的 Legado 书籍标识：{remote_id!r}", "invalid_argument", LEGADO_CHANNEL_ID)
        record = self.store.get_source(source_id)
        if record is None:
            raise ChannelError(f"Legado 书源不存在：{source_id}", "source_not_found", LEGADO_CHANNEL_ID)
        if not record.supports_js:
            raise ChannelError(JS_UNSUPPORTED_REASON, "unsupported_js", LEGADO_CHANNEL_ID)
        if not record.enabled:
            raise ChannelError(f"Legado 书源未启用：{record.name}", "source_disabled", LEGADO_CHANNEL_ID)
        return record, book_url

    def _do_get_book_detail(self, remote_id: str) -> OnlineBookMeta:
        record, book_url = self._resolve_remote(remote_id)
        try:
            self._acquire_rate(record)
            state = self._runtime_js_state(record)
            meta, _toc_url = legado_book_info(
                record.raw, book_url, self._source_client(record), js_state=state
            )
            self._sync_session_after_call(record, state)
            meta = replace(meta, channel_id=LEGADO_CHANNEL_ID, remote_id=str(remote_id))
            self.store.mark_checked(record.source_id, error="")
            return meta
        except Exception as exc:  # noqa: BLE001
            self.store.mark_checked(record.source_id, error=_error_text(exc))
            raise

    def _do_get_chapters(self, remote_id: str) -> list[OnlineChapter]:
        record, book_url = self._resolve_remote(remote_id)
        try:
            self._acquire_rate(record)
            state = self._runtime_js_state(record)
            _meta, toc_url = legado_book_info(
                record.raw, book_url, self._source_client(record), js_state=state
            )
            chapters = legado_toc(
                record.raw,
                toc_url,
                self._source_client(record),
                max_pages=self.max_pages,
                js_state=state,
            )
            self._sync_session_after_call(record, state)
            self.store.mark_checked(record.source_id, error="")
            return chapters
        except Exception as exc:  # noqa: BLE001
            self.store.mark_checked(record.source_id, error=_error_text(exc))
            raise

    def _do_get_chapter_content(self, remote_id: str, chapter_id: str) -> str:
        record, book_url = self._resolve_remote(remote_id)
        try:
            self._acquire_rate(record)
            state = self._runtime_js_state(record)
            raw = record.raw if isinstance(record.raw, Mapping) else {}
            if isinstance(getattr(state, "book", None), dict):
                state.book.setdefault("bookUrl", str(book_url or ""))
                state.book.setdefault("origin", str(getattr(state, "source_key", "") or ""))
                state.book.setdefault("originName", str(raw.get("bookSourceName") or ""))
            content = legado_content(
                record.raw,
                chapter_id,
                self._source_client(record),
                max_pages=self.max_pages,
                js_state=state,
            )
            self._sync_session_after_call(record, state)
            self.store.mark_checked(record.source_id, error="")
            return content
        except Exception as exc:  # noqa: BLE001
            self.store.mark_checked(record.source_id, error=_error_text(exc))
            raise

    def _do_get_latest_chapter(self, remote_id: str) -> OnlineChapter | None:
        meta = self._do_get_book_detail(remote_id)
        title = str(meta.latest_chapter or "").strip()
        if not title:
            return None
        return OnlineChapter(chapter_id="", title=title, index=0)

    def health_check(self) -> ChannelHealth:
        started = time.perf_counter()
        records = self.store.query_sources(
            enabled_only=True, runnable_only=True, offset=0, limit=None
        )
        elapsed = int((time.perf_counter() - started) * 1000)
        if not records:
            return ChannelHealth(
                ok=True,
                status="ok",
                message=EMPTY_SOURCES_MESSAGE,
                latency_ms=elapsed,
            )
        return ChannelHealth(
            ok=True,
            status="ok",
            message=f"已启用 {len(records)} 个 Legado 书源",
            latency_ms=elapsed,
        )

    # ------------------------------------------------------------- testing
    def test_source(self, source_id: str, keyword: str = "测试") -> dict[str, Any]:
        """Run search -> detail/toc -> first chapter and return a status dict."""
        return self._test_source_impl(source_id, keyword, persist=True)

    def _test_source_impl(
        self, source_id: str, keyword: str = "测试", *, persist: bool = True
    ) -> dict[str, Any]:
        started = time.perf_counter()
        sid = str(source_id or "")
        result: dict[str, Any] = {
            "ok": False,
            "source_id": sid,
            "name": "",
            "status": "error",
            "elapsed_ms": 0,
            "latency_ms": 0,
            "error": "",
            "message": "",
            "searched": 0,
            "title": "",
            "chapters": 0,
            "content_length": 0,
        }
        record = self.store.get_source(sid)
        if record is None:
            result["error"] = result["message"] = f"Legado 书源不存在：{sid}"
            return result
        result["name"] = record.name
        if not record.supports_js:
            result["error"] = result["message"] = JS_UNSUPPORTED_REASON
            result["status"] = "unsupported"
            return result
        try:
            metas = self._search_one(record, keyword, page=1, persist=persist)
            result["searched"] = len(metas)
            if not metas:
                raise ChannelError("搜索无结果", "no_result", LEGADO_CHANNEL_ID)
            first = metas[0]
            encoded = first.remote_id
            _rec, book_url = self._resolve_remote_for_test(record, encoded)
            state = self._runtime_js_state(record)
            meta, toc_url = legado_book_info(
                record.raw, book_url, self._source_client(record), js_state=state
            )
            chapters = legado_toc(
                record.raw,
                toc_url,
                self._source_client(record),
                max_pages=self.max_pages,
                js_state=state,
            )
            self._sync_session_after_call(record, state)
            if not chapters:
                raise ChannelError("目录为空", "empty_toc", LEGADO_CHANNEL_ID)
            content = legado_content(
                record.raw,
                chapters[0].chapter_id,
                self._source_client(record),
                max_pages=self.max_pages,
                js_state=state,
            )
            if not content.strip():
                raise ChannelError("正文为空", "empty_content", LEGADO_CHANNEL_ID)
            result.update(
                ok=True,
                status="ok",
                title=meta.title or first.title,
                chapters=len(chapters),
                content_length=len(content),
                message="连接正常",
                error="",
            )
            if persist:
                self.store.mark_checked(sid, error="")
        except Exception as exc:  # noqa: BLE001 - diagnostics must never crash caller
            message = _error_text(exc)
            result.update(ok=False, status="error", error=message, message=message)
            if persist:
                self.store.mark_checked(sid, error=message)
        elapsed = int((time.perf_counter() - started) * 1000)
        result["elapsed_ms"] = elapsed
        result["latency_ms"] = elapsed
        return result

    def batch_test_sources(
        self,
        source_ids: Any,
        *,
        keyword: str = "",
        max_workers: int = 8,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: Any = None,
    ) -> dict[str, Any]:
        """Concurrently test selected sources; persist all results in one write."""
        requested_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in source_ids:
            sid = str(raw_id)
            if sid and sid not in seen:
                seen.add(sid)
                requested_ids.append(sid)
        total = len(requested_ids)

        def cancelled() -> bool:
            if cancel_event is None:
                return False
            checker = getattr(cancel_event, "is_set", None)
            if callable(checker):
                return bool(checker())
            checker = getattr(cancel_event, "isSet", None)
            if callable(checker):
                return bool(checker())
            return bool(cancel_event)

        summary: dict[str, Any] = {
            "total": total,
            "completed": 0,
            "passed": 0,
            "failed": 0,
            "unsupported": 0,
            "cancelled": False,
            "passed_ids": [],
            "failed_ids": [],
            "unsupported_ids": [],
            "results": [],
        }
        if total == 0:
            return summary

        try:
            workers = max(1, int(max_workers or 1))
        except (TypeError, ValueError):
            workers = 1
        workers = min(workers, total)
        results_by_index: dict[int, dict[str, Any]] = {}
        updates: dict[str, str] = {}
        next_index = 0
        completed = passed = failed = unsupported = 0
        submitted = 0

        def run_one(index: int, sid: str) -> tuple[int, str, dict[str, Any]]:
            record = self.store.get_source(sid)
            effective = str(keyword or "").strip()
            if not effective and record is not None:
                raw = record.raw if isinstance(record.raw, Mapping) else {}
                effective = str(raw.get("checkKeyWord") or "").strip() or "测试"
            if not effective:
                effective = "测试"
            return index, sid, self._test_source_impl(sid, effective, persist=False)

        if cancelled():
            summary["cancelled"] = True
            return summary

        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="legado-batch-test"
        ) as pool:
            pending: dict[Any, tuple[int, str]] = {}

            def fill_pool() -> None:
                nonlocal next_index, submitted
                while (
                    next_index < total
                    and len(pending) < workers
                    and not cancelled()
                ):
                    index = next_index
                    sid = requested_ids[index]
                    next_index += 1
                    future = pool.submit(run_one, index, sid)
                    pending[future] = (index, sid)
                    submitted += 1

            fill_pool()
            while pending:
                done, _still_pending = wait(
                    tuple(pending.keys()), return_when=FIRST_COMPLETED
                )
                for future in done:
                    index, sid = pending.pop(future)
                    try:
                        _index, _sid, result = future.result()
                    except Exception as exc:  # noqa: BLE001 - isolate each source
                        message = _error_text(exc)
                        record = self.store.get_source(sid)
                        result = {
                            "ok": False,
                            "source_id": sid,
                            "name": record.name if record is not None else "",
                            "status": "error",
                            "elapsed_ms": 0,
                            "latency_ms": 0,
                            "error": message,
                            "message": message,
                        }
                    if not isinstance(result, Mapping):
                        result = {
                            "ok": False,
                            "source_id": sid,
                            "name": "",
                            "status": "error",
                            "elapsed_ms": 0,
                            "error": "测试结果格式无效",
                            "message": "测试结果格式无效",
                        }
                    normalized = dict(result)
                    normalized["source_id"] = sid
                    status = str(normalized.get("status") or "").lower()
                    ok = bool(normalized.get("ok", False))
                    if status == "unsupported":
                        unsupported += 1
                        category = "unsupported"
                    elif ok:
                        passed += 1
                        category = "ok"
                        updates[sid] = ""
                    else:
                        failed += 1
                        category = "error"
                        message = str(
                            normalized.get("error")
                            or normalized.get("message")
                            or "测试失败"
                        ).strip()
                        updates[sid] = message
                        normalized["error"] = message
                    normalized["ok"] = category == "ok"
                    normalized["status"] = (
                        "ok" if category == "ok" else "unsupported" if category == "unsupported" else "error"
                    )
                    completed += 1
                    results_by_index[index] = normalized
                    if progress_cb is not None:
                        payload = {
                            "completed": completed,
                            "total": total,
                            "passed": passed,
                            "failed": failed,
                            "unsupported": unsupported,
                            "source_id": sid,
                            "name": str(normalized.get("name") or ""),
                            "ok": category == "ok",
                            "status": normalized["status"],
                            "error": str(normalized.get("error") or ""),
                            "elapsed_ms": int(normalized.get("elapsed_ms", 0) or 0),
                        }
                        try:
                            progress_cb(payload)
                        except Exception:  # noqa: BLE001 - listener bugs must not stop tests
                            logger.exception("legado batch progress callback failed")
                fill_pool()

        try:
            self.store.mark_checked_batch(updates)
        except Exception:  # noqa: BLE001 - results still describe diagnostics
            logger.exception("cannot persist batch check results")

        ordered_results = [results_by_index[i] for i in sorted(results_by_index)]
        summary["results"] = ordered_results
        summary["completed"] = completed
        summary["passed"] = passed
        summary["failed"] = failed
        summary["unsupported"] = unsupported
        summary["passed_ids"] = [r["source_id"] for r in ordered_results if r["status"] == "ok"]
        summary["failed_ids"] = [r["source_id"] for r in ordered_results if r["status"] == "error"]
        summary["unsupported_ids"] = [
            r["source_id"] for r in ordered_results if r["status"] == "unsupported"
        ]
        summary["cancelled"] = cancelled()
        return summary

    def _resolve_remote_for_test(
        self, record: LegadoSourceRecord, encoded: str
    ) -> tuple[LegadoSourceRecord, str]:
        _sid, sep, book_url = str(encoded or "").partition("|")
        if not sep or not book_url:
            raise ChannelError("搜索未返回有效书籍地址", "invalid_source")
        return record, book_url

    # ------------------------------------------------ discovery & sessions
    def _record_or_raise(self, source_id: str) -> LegadoSourceRecord:
        record = self.store.get_source(str(source_id or ""))
        if record is None:
            raise ChannelError(
                f"Legado 书源不存在：{source_id}", "source_not_found", LEGADO_CHANNEL_ID
            )
        return record

    def list_explore_sources(self) -> list[LegadoSourceRecord]:
        """Enabled runnable sources that declare a non-empty exploreUrl."""
        records = self.store.query_sources(
            enabled_only=True, runnable_only=True, offset=0, limit=None
        )
        result: list[LegadoSourceRecord] = []
        for record in records:
            raw = record.raw if isinstance(record.raw, Mapping) else {}
            explore = raw.get("exploreUrl")
            if isinstance(explore, str) and explore.strip():
                result.append(record)
        return result

    def list_explore_categories(self, source_id: str) -> list[dict[str, Any]]:
        record = self._record_or_raise(source_id)
        state = self._runtime_js_state(record)
        categories = parse_explore_categories(
            record.raw,
            base_url=str((record.raw if isinstance(record.raw, Mapping) else {}).get("bookSourceUrl") or ""),
            http_client=self._source_client(record),
            js_state=state,
        )
        self._sync_session_after_call(record, state)
        return categories

    def explore_source(
        self, source_id: str, category_url: str, *, page: int = 1
    ) -> list[OnlineBookMeta]:
        record = self._resolve_remote_parts_for_explore(source_id)
        try:
            self._acquire_rate(record)
            state = self._runtime_js_state(record)
            results = legado_explore(
                record.raw,
                category_url,
                self._source_client(record),
                page=page,
                js_state=state,
            )
            self._sync_session_after_call(record, state)
            metas: list[OnlineBookMeta] = []
            for meta, book_url in results:
                metas.append(
                    replace(
                        meta,
                        channel_id=LEGADO_CHANNEL_ID,
                        remote_id=f"{record.source_id}|{book_url}",
                    )
                )
            self.store.mark_checked(record.source_id, error="")
            return metas
        except Exception as exc:  # noqa: BLE001
            self.store.mark_checked(record.source_id, error=_error_text(exc))
            raise

    def _resolve_remote_parts_for_explore(self, source_id: str) -> LegadoSourceRecord:
        record = self._record_or_raise(source_id)
        if not record.supports_js:
            raise ChannelError(JS_UNSUPPORTED_REASON, "unsupported_js", LEGADO_CHANNEL_ID)
        if not record.enabled:
            raise ChannelError(
                f"Legado 书源未启用：{record.name}", "source_disabled", LEGADO_CHANNEL_ID
            )
        return record

    def get_source_cookies(self, source_id: str, url: str = "") -> str:
        sid = str(source_id or "").strip()
        record = self.store.get_source(sid)
        if record is None:
            return ""
        raw = record.raw if isinstance(record.raw, Mapping) else {}
        base = str(raw.get("bookSourceUrl") or "").strip()
        target_raw = str(url or "").strip() or base
        if not target_raw:
            return ""
        try:
            target = normalize_cookie_url(target_raw)
        except ValueError as exc:
            raise ChannelError(str(exc), "invalid_argument", LEGADO_CHANNEL_ID) from exc
        client = self._source_client(record)
        getter = getattr(client, "get_cookies_for_url", None)
        if callable(getter):
            try:
                header = str(getter(target) or "").strip()
            except Exception:  # noqa: BLE001
                header = ""
            if header:
                return header
        session = self.session_store.get(sid)
        if session is None:
            return ""
        target_parts = urllib.parse.urlsplit(target)
        target_host = (target_parts.hostname or "").lower()
        matches: list[str] = []
        for raw_url, raw_header in session.cookies.items():
            try:
                parts = urllib.parse.urlsplit(normalize_cookie_url(raw_url))
            except ValueError:
                continue
            host = (parts.hostname or "").lower()
            if host != target_host:
                continue
            base_path = parts.path or "/"
            wanted_path = target_parts.path or "/"
            if wanted_path.startswith(base_path):
                matches.append(str(raw_header))
        return "; ".join(matches)

    @staticmethod
    def _validated_cookie_header(raw_cookie_header: Any) -> str:
        text = str(raw_cookie_header or "").strip()
        if not text or any(ch in text for ch in "\r\n\x00"):
            raise ValueError("Cookie 头不能为空且不能包含控制字符")
        for part in text.split(";"):
            name, sep, _value = part.partition("=")
            if not sep or not name.strip():
                raise ValueError("Cookie 头格式无效")
        return text

    def set_source_cookies(
        self, source_id: str, url: str, raw_cookie_header: str
    ) -> None:
        record = self._record_or_raise(source_id)
        try:
            target = normalize_cookie_url(url)
            raw = self._validated_cookie_header(raw_cookie_header)
        except ValueError as exc:
            raise ChannelError(str(exc), "invalid_argument", LEGADO_CHANNEL_ID) from exc
        if not target:
            raise ChannelError("缺少 Cookie 地址", "invalid_argument", LEGADO_CHANNEL_ID)
        client = self._source_client(record)
        setter = getattr(client, "set_cookie", None)
        if callable(setter):
            try:
                # ``raw_cookie_header`` is a browser-style Cookie header and may
                # contain several ``name=value`` pairs.  Calling ``set_cookie``
                # once with the whole header lets SimpleCookie fold later pairs
                # into the first cookie's attributes, so store each pair.
                for part in raw.split(";"):
                    pair = part.strip()
                    if pair:
                        setter(target, pair)
            except Exception as exc:
                if isinstance(exc, ChannelError):
                    raise
                raise ChannelError(
                    "Cookie 格式无效", "invalid_argument", LEGADO_CHANNEL_ID
                ) from exc
        state = self._runtime_js_state(record)
        state.cookies[target] = raw
        # Persist even when a non-jar client cannot enumerate its cookies.
        session = self.session_store.get(record.source_id)
        existing = dict(session.cookies) if session is not None else {}
        existing[target] = raw
        self.session_store.update(
            record.source_id, cookies=existing, replace_cookies=True
        )
        self._sync_session_after_call(record, state)

    def clear_source_session(self, source_id: str) -> None:
        sid = str(source_id or "").strip()
        if not sid:
            return
        self.session_store.clear(sid)
        with self._session_lock:
            self._session_clients_synced.discard(sid)
            self._session_state_snapshots.pop(sid, None)
        with self._js_states_lock:
            self._js_states.pop(sid, None)
        record = self.store.get_source(sid)
        if record is not None:
            client = self._source_client(record)
            remover = getattr(client, "remove_cookies", None)
            if callable(remover):
                try:
                    remover(None)
                except TypeError:
                    try:
                        remover()
                    except Exception:  # noqa: BLE001
                        logger.warning("无法清理 Legado 书源的 Cookie JAR")
                except Exception:  # noqa: BLE001
                    logger.warning("无法清理 Legado 书源的 Cookie JAR")
        # Recreate the cookie restore marker for the next operation.
        with self._session_lock:
            self._session_clients_synced.discard(sid)

    def get_source_login_ui(self, source_id: str) -> list[dict[str, Any]]:
        record = self._record_or_raise(source_id)
        state = self._runtime_js_state(record)
        ui = parse_login_ui(
            record.raw,
            http_client=self._source_client(record),
            js_state=state,
        )
        self._sync_session_after_call(record, state)
        return ui

    @staticmethod
    def _redact_login_values(
        text: str,
        form_values: Mapping[str, Any] | None,
        *,
        secret_keys: Any = (),
    ) -> str:
        output = str(text or "")
        if not isinstance(form_values, Mapping):
            return output
        extra = {str(key) for key in (secret_keys or ())}
        for key, value in form_values.items():
            if not (is_secret_key(key) or str(key) in extra):
                continue
            secret = str(value or "")
            if secret:
                output = output.replace(secret, "***")
        return output

    def run_source_login_action(
        self, source_id: str, action: str, form_values: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run a user-initiated loginUi action; never logs form secrets."""
        sid = str(source_id or "").strip()
        record = self.store.get_source(sid)
        if record is None:
            return {"ok": False, "message": f"Legado 书源不存在：{source_id}", "logs": []}
        state = self._runtime_js_state(record)
        raw = record.raw if isinstance(record.raw, Mapping) else {}
        login_url = str(raw.get("loginUrl") or "").strip()
        action_text = str(action or "").strip()
        init_code = ""
        if login_url and not re.match(r"^https?://", login_url, re.I):
            is_js, script = _whole_js_directive(login_url)
            if is_js:
                init_code = script
            elif any(marker in login_url for marker in ("function ", "=>", "java.", "var ", "let ", "const ")):
                init_code = login_url
        if action_text and re.fullmatch(r"[A-Za-z_$][\w$]*", action_text):
            action_text += "()"
        if not init_code and not action_text:
            message = (
                "请在「网页登录」页手动完成登录，再同步当前站点 Cookie"
                if login_url
                else "该书源没有可执行的登录动作"
            )
            return {"ok": False, "message": message, "logs": []}
        safe_form: dict[str, Any] = {}
        if isinstance(form_values, Mapping):
            safe_form = {
                str(k): v
                for k, v in form_values.items()
                if isinstance(v, (str, int, float, bool)) or v is None
            }
        # A dynamic login form may call its password field "credential" or
        # "token".  The UI knows its type; use those names as well as the
        # conventional password-like names when scrubbing persisted state.
        password_names: set[str] = set()
        try:
            ui_fields = parse_login_ui(
                raw,
                http_client=self._source_client(record),
                js_state=state,
            )
            for field in ui_fields:
                if str(field.get("type") or "").lower() == "password":
                    field_name = str(field.get("name") or "")
                    if field_name:
                        password_names.add(field_name)
        except Exception:  # noqa: BLE001 - malformed optional UI must not block login
            logger.debug("无法解析 Legado 登录表单的密码字段", exc_info=True)
        secret_values = tuple(
            str(value)
            for key, value in safe_form.items()
            if value not in (None, "")
            and (is_secret_key(key) or key in password_names)
        )
        variables: dict[str, Any] = {
            "form": safe_form,
            "formValues": safe_form,
            "loginForm": safe_form,
        }
        for key, value in safe_form.items():
            if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", key):
                variables[key] = value
        parts: list[str] = []
        if init_code:
            parts.append(init_code.rstrip().rstrip(";") + ";")
        if action_text:
            parts.append(action_text.rstrip().rstrip(";") + ";")
        script = "\n".join(parts)
        start_logs = len(state.logs)
        ok = False
        error_message = ""
        existing_info = state.source_info.get("loginInfo")
        merged_info: dict[str, Any] = (
            dict(existing_info) if isinstance(existing_info, Mapping) else {}
        )
        merged_info.update(safe_form)
        state.source_info["loginInfo"] = merged_info
        try:
            eval_js(
                script,
                result="",
                base_url=str(raw.get("bookSourceUrl") or ""),
                source=raw,
                state=state,
                http_client=self._source_client(record),
                variables=variables,
            )
            ok = True
        except Exception as exc:  # noqa: BLE001 - report action failures to the caller
            error_message = self._redact_login_values(
                _error_text(exc), safe_form, secret_keys=password_names
            )
        finally:
            cleaned = strip_secrets(
                state.source_info.get("loginInfo"),
                extra_keys=password_names,
                secret_values=secret_values,
            )
            state.source_info["loginInfo"] = cleaned if isinstance(cleaned, dict) else {}
            header_clean = strip_secrets(
                {"loginHeader": state.source_info.get("loginHeader") or ""},
                secret_values=secret_values,
            )
            state.source_info["loginHeader"] = (
                str(header_clean.get("loginHeader") or "")
                if isinstance(header_clean, dict)
                else ""
            )
        try:
            self._sync_session_after_call(record, state)
        except Exception:  # noqa: BLE001
            logger.warning("无法保存 Legado 登录会话状态")
        logs = [
            self._redact_login_values(
                str(line), safe_form, secret_keys=password_names
            )
            for line in state.logs[start_logs:]
        ]
        if ok:
            message = logs[-1] if logs else "登录操作已完成，请刷新书源或重试访问"
        else:
            message = error_message or (logs[-1] if logs else "登录操作失败")
            if not logs and message:
                logs = [message]
        return {"ok": ok, "message": message, "logs": logs}

    def close(self) -> None:
        self.store.close()
        super().close()


def _error_text(exc: BaseException) -> str:
    text = str(exc) or exc.__class__.__name__
    return text[:500]


def create_legado_adapter(**kwargs: Any) -> LegadoChannelAdapter:
    return LegadoChannelAdapter(**kwargs)


__all__ = [
    "EMPTY_SOURCES_MESSAGE",
    "LEGADO_CHANNEL_ID",
    "LegadoChannelAdapter",
    "build_legado_manifest",
    "create_legado_adapter",
]
