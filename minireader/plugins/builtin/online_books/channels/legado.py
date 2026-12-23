"""Legado custom book-source channel adapter (pure Python, no Qt)."""

from __future__ import annotations

import logging
import time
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
    legado_search,
    legado_toc,
)
from ..legado_store import JS_UNSUPPORTED_REASON, LegadoSourceRecord, LegadoSourceStore
from ..models import OnlineBookMeta, OnlineChapter

logger = logging.getLogger(__name__)

LEGADO_CHANNEL_ID = "legado"
EMPTY_SOURCES_MESSAGE = "尚未启用任何 Legado 书源，请在书源管理中导入并启用"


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
    ) -> None:
        super().__init__(build_legado_manifest(), http_client=http_client)
        if store is None:
            base_dir = Path(data_dir) if data_dir is not None else Path.cwd() / "legado_data"
            store = LegadoSourceStore(base_dir)
        self.store = store
        self.http_client = http_client if http_client is not None else HttpClient()
        self.max_workers = max(1, int(max_workers or 1))
        self.max_sources = max(1, int(max_sources or 1))
        self.max_pages = max(1, int(max_pages or 1))

    # ----------------------------------------------------------- discovery
    def _enabled_records(self) -> list[LegadoSourceRecord]:
        return self.store.query_sources(
            enabled_only=True, runnable_only=True, offset=0, limit=None
        )[: self.max_sources]

    def _search_one(
        self, record: LegadoSourceRecord, query: str, *, page: int, persist: bool = True
    ) -> list[OnlineBookMeta]:
        results = legado_search(record.raw, query, self.http_client, page=page)
        metas: list[OnlineBookMeta] = []
        for meta, book_url in results:
            remote_id = f"{record.source_id}|{book_url}"
            metas.append(replace(meta, channel_id=LEGADO_CHANNEL_ID, remote_id=remote_id))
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
                    aggregated.extend(self._search_one(record, query, page=page))
                except Exception as exc:  # noqa: BLE001 - isolate each source
                    self.store.mark_checked(record.source_id, error=_error_text(exc))
            return aggregated
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(self._search_one, record, query, page=page): record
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
            meta, _toc_url = legado_book_info(record.raw, book_url, self.http_client)
            meta = replace(meta, channel_id=LEGADO_CHANNEL_ID, remote_id=str(remote_id))
            self.store.mark_checked(record.source_id, error="")
            return meta
        except Exception as exc:  # noqa: BLE001
            self.store.mark_checked(record.source_id, error=_error_text(exc))
            raise

    def _do_get_chapters(self, remote_id: str) -> list[OnlineChapter]:
        record, book_url = self._resolve_remote(remote_id)
        try:
            _meta, toc_url = legado_book_info(record.raw, book_url, self.http_client)
            chapters = legado_toc(
                record.raw, toc_url, self.http_client, max_pages=self.max_pages
            )
            self.store.mark_checked(record.source_id, error="")
            return chapters
        except Exception as exc:  # noqa: BLE001
            self.store.mark_checked(record.source_id, error=_error_text(exc))
            raise

    def _do_get_chapter_content(self, remote_id: str, chapter_id: str) -> str:
        record, _book_url = self._resolve_remote(remote_id)
        try:
            content = legado_content(
                record.raw, chapter_id, self.http_client, max_pages=self.max_pages
            )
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
            meta, toc_url = legado_book_info(record.raw, book_url, self.http_client)
            chapters = legado_toc(
                record.raw, toc_url, self.http_client, max_pages=self.max_pages
            )
            if not chapters:
                raise ChannelError("目录为空", "empty_toc", LEGADO_CHANNEL_ID)
            content = legado_content(
                record.raw,
                chapters[0].chapter_id,
                self.http_client,
                max_pages=self.max_pages,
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
