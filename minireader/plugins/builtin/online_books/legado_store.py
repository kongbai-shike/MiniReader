"""Persistent store for imported Legado book sources (pure Python).

The store deliberately keeps Legado sources in their own ``legado_sources.json``
file.  It never touches the host's settings/library files.  Sources containing
JavaScript rules stay inspectable and become runnable when the optional JS
runtime is available; without that runtime they are marked ``supports_js=False``
and can never be enabled or executed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from .channels.base import ChannelError
from .legado_js import JS_RUNTIME_UNAVAILABLE_MESSAGE

logger = logging.getLogger(__name__)

STATE_FILENAME = "legado_sources.json"
STATE_VERSION = 1
JS_UNSUPPORTED_REASON = JS_RUNTIME_UNAVAILABLE_MESSAGE


def js_engine_available() -> bool:
    """Probe the optional JS runtime without importing it until needed."""
    from . import legado_js

    return bool(legado_js.js_engine_available())


def source_uses_js(source: Mapping[str, Any]) -> bool:
    """Inspect JS rules lazily; their HTML parser dependencies are heavy."""
    from . import legado_rules

    return bool(legado_rules.source_uses_js(source))


def normalize_source_url(value: Any) -> str:
    """Normalize a Legado source URL only for stable identity purposes."""
    text = str(value or "").strip()
    if not text:
        return ""
    return text


def legado_source_id(url: Any) -> str:
    normalized = normalize_source_url(url)
    return "lg_" + hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:12]


@dataclass
class LegadoSourceRecord:
    source_id: str
    name: str
    url: str
    group: str = ""
    enabled: bool = False
    uses_js: bool = False
    supports_js: bool = True
    unsupported_reason: str = ""
    last_error: str = ""
    last_checked_at: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def runnable(self) -> bool:
        return bool(self.supports_js)

    def as_dict(self, *, include_raw: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source_id": self.source_id,
            "name": self.name,
            "url": self.url,
            "group": self.group,
            "enabled": self.enabled,
            "uses_js": self.uses_js,
            "supports_js": self.supports_js,
            "unsupported_reason": self.unsupported_reason,
            "last_error": self.last_error,
            "last_checked_at": self.last_checked_at,
        }
        if include_raw:
            data["raw"] = self.raw
        return data


class LegadoSourceStore:
    """Thread-safe, atomically persisted collection of Legado sources."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / STATE_FILENAME
        self._lock = threading.RLock()
        self._records: dict[str, LegadoSourceRecord] = {}
        self._loaded = False

    # ------------------------------------------------------------ persistence
    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if not self._loaded:
                self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self._loaded = True
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            entries = payload.get("sources", []) if isinstance(payload, Mapping) else payload
            if not isinstance(entries, list):
                raise ValueError("sources must be a list")
            loaded: dict[str, LegadoSourceRecord] = {}
            for item in entries:
                if not isinstance(item, Mapping):
                    continue
                raw = item.get("raw")
                if not isinstance(raw, Mapping):
                    raw = item
                url = normalize_source_url(item.get("url") or raw.get("bookSourceUrl"))
                if not url:
                    continue
                sid = str(item.get("source_id") or legado_source_id(url))
                raw_dict = dict(raw)
                # Never trust a persisted flag over the source itself: a tampered or
                # stale state file must not turn a JavaScript rule into an executable one.
                uses_js = source_uses_js(raw_dict)
                supports = (not uses_js) or js_engine_available()
                try:
                    checked_at = float(item.get("last_checked_at") or 0.0)
                except (TypeError, ValueError):
                    checked_at = 0.0
                last_error = str(item.get("last_error") or "")
                if supports and last_error in (
                    JS_UNSUPPORTED_REASON,
                    "含 JS 脚本（暂不支持）",
                ):
                    # A previous run may not have had the optional JS runtime.
                    # The capability is derived again above, so do not keep its
                    # stale "unsupported" marker as if it were a real error.
                    last_error = ""
                loaded[sid] = LegadoSourceRecord(
                    source_id=sid,
                    name=str(item.get("name") or raw_dict.get("bookSourceName") or url),
                    url=url,
                    group=str(item.get("group") or raw_dict.get("bookSourceGroup") or ""),
                    enabled=bool(item.get("enabled", False)) and supports,
                    uses_js=uses_js,
                    supports_js=supports,
                    unsupported_reason=(
                        "" if supports else JS_UNSUPPORTED_REASON
                    ),
                    last_error=last_error,
                    last_checked_at=checked_at,
                    raw=raw_dict,
                )
            self._records = loaded
        except Exception as exc:  # noqa: BLE001 - corrupt state must never break the host
            logger.warning("cannot read %s: %s", self.path, exc)
            self._records = {}
        finally:
            self._loaded = True

    def _persist(self) -> None:
        entries = [record.as_dict(include_raw=True) for record in self._records.values()]
        text = json.dumps(
            {"version": STATE_VERSION, "sources": entries},
            ensure_ascii=False,
            indent=2,
        )
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".legado_sources.", suffix=".tmp", dir=str(self.data_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        finally:
            try:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
            except OSError:
                pass

    def reload(self) -> None:
        with self._lock:
            self._load()

    # --------------------------------------------------------------- import
    @staticmethod
    def _coerce_entries(payload: Any) -> list[Mapping[str, Any]]:
        if isinstance(payload, Mapping):
            if "books" in payload and isinstance(payload.get("books"), list):
                payload = payload["books"]
            elif "sources" in payload and isinstance(payload.get("sources"), list):
                payload = payload["sources"]
            else:
                payload = [payload]
        if not isinstance(payload, list):
            raise ChannelError("Legado 书源 JSON 必须是对象或数组", "invalid_source")
        return [item for item in payload if isinstance(item, Mapping)]

    def import_from_text(
        self,
        json_text: str,
        *,
        default_enabled: bool = False,
        preserve_enabled: bool = False,
    ) -> dict[str, int]:
        self._ensure_loaded()
        if not isinstance(json_text, str):
            raise ChannelError("Legado 书源内容必须是文本", "invalid_source")
        try:
            payload = json.loads(json_text.lstrip("\ufeff"))
        except (ValueError, TypeError) as exc:
            raise ChannelError(f"Legado 书源 JSON 无法解析：{exc}", "invalid_source") from exc
        if not isinstance(payload, (list, Mapping)):
            raise ChannelError("Legado 书源 JSON 必须是对象或数组", "invalid_source")
        raw_items = payload if isinstance(payload, list) else [payload]
        if isinstance(payload, Mapping) and isinstance(payload.get("books"), list):
            raw_items = payload["books"]
        elif isinstance(payload, Mapping) and isinstance(payload.get("sources"), list):
            raw_items = payload["sources"]
        elif isinstance(payload, Mapping) and (
            "books" in payload or "sources" in payload
        ):
            raise ChannelError("Legado 书源列表字段必须是数组", "invalid_source")
        entries = [item for item in raw_items if isinstance(item, Mapping)]
        skipped = len(raw_items) - len(entries) if isinstance(raw_items, list) else 0
        js_runtime_available = js_engine_available()
        added = updated = js_count = 0
        with self._lock:
            for entry in entries:
                source = dict(entry)
                url = normalize_source_url(source.get("bookSourceUrl"))
                if not url:
                    skipped += 1
                    continue
                sid = legado_source_id(url)
                uses_js = source_uses_js(source)
                supports = (not uses_js) or js_runtime_available
                name = str(source.get("bookSourceName") or url).strip() or url
                group = str(source.get("bookSourceGroup") or "").strip()
                existed = self._records.get(sid)
                if preserve_enabled and isinstance(source.get("enabled"), bool):
                    wanted_enabled = bool(source["enabled"])
                else:
                    wanted_enabled = bool(default_enabled)
                if existed is None:
                    record = LegadoSourceRecord(
                        source_id=sid,
                        name=name,
                        url=url,
                        group=group,
                        enabled=wanted_enabled and supports,
                        uses_js=uses_js,
                        supports_js=supports,
                        unsupported_reason="" if supports else JS_UNSUPPORTED_REASON,
                        raw=source,
                    )
                    self._records[sid] = record
                    added += 1
                else:
                    updated += 1
                    existed.name = name
                    existed.url = url
                    existed.group = group
                    existed.raw = source
                    existed.uses_js = uses_js
                    existed.supports_js = supports
                    existed.unsupported_reason = "" if supports else JS_UNSUPPORTED_REASON
                    if not supports:
                        existed.enabled = False
                        existed.last_error = JS_UNSUPPORTED_REASON
                    else:
                        if existed.last_error in (
                            JS_UNSUPPORTED_REASON,
                            "含 JS 脚本（暂不支持）",
                        ):
                            existed.last_error = ""
                        if not existed.enabled and wanted_enabled:
                            existed.enabled = True
                if uses_js:
                    js_count += 1
            self._persist()
            total = len(self._records)
        return {
            "added": added,
            "imported": added,
            "updated": updated,
            "skipped": skipped,
            "invalid": skipped,
            "total": total,
            "js": js_count,
            "js_sources": sum(1 for r in self._records.values() if r.uses_js),
            "pure": sum(1 for r in self._records.values() if not r.uses_js),
            "runnable": sum(1 for r in self._records.values() if r.supports_js),
        }

    def import_from_file(
        self, path: Path | str, *, default_enabled: bool = False, preserve_enabled: bool = False
    ) -> dict[str, int]:
        file_path = Path(path)
        try:
            text = file_path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise ChannelError(f"无法读取 Legado 书源文件：{exc}", "source_file_error") from exc
        return self.import_from_text(
            text, default_enabled=default_enabled, preserve_enabled=preserve_enabled
        )

    def import_from_url(
        self,
        url: str,
        http_client: Any,
        *,
        default_enabled: bool = False,
        preserve_enabled: bool = False,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, int]:
        text_url = str(url or "").strip()
        parsed = urllib.parse.urlsplit(text_url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ChannelError("Legado 书源地址只支持 http/https", "invalid_url")
        if http_client is None or not hasattr(http_client, "get_text"):
            raise ChannelError("缺少 HTTP 客户端", "network_error")
        text = http_client.get_text(
            text_url,
            headers={"Accept": "application/json,text/plain,*/*", **(dict(headers or {}))},
        )
        return self.import_from_text(
            text, default_enabled=default_enabled, preserve_enabled=preserve_enabled
        )

    # -------------------------------------------------------------- querying
    def get_source(self, source_id: str) -> LegadoSourceRecord | None:
        self._ensure_loaded()
        with self._lock:
            return self._records.get(str(source_id))

    def query_sources(
        self,
        *,
        keyword: str = "",
        group: str = "",
        enabled_only: bool = False,
        runnable_only: bool = False,
        pure_only: bool = False,
        error_only: bool = False,
        offset: int = 0,
        limit: int | None = 200,
    ) -> list[LegadoSourceRecord]:
        self._ensure_loaded()
        needle = str(keyword or "").strip().casefold()
        wanted_group = str(group or "").strip()
        try:
            start = max(0, int(offset))
        except (TypeError, ValueError):
            start = 0
        if limit is None:
            count = None
        else:
            try:
                count = max(0, int(limit))
            except (TypeError, ValueError):
                count = 0
        with self._lock:
            matched: list[LegadoSourceRecord] = []
            for record in self._records.values():
                if enabled_only and not record.enabled:
                    continue
                if runnable_only and not record.supports_js:
                    continue
                if pure_only and record.uses_js:
                    continue
                if error_only and not record.last_error:
                    continue
                if wanted_group and record.group != wanted_group:
                    continue
                if needle:
                    haystack = f"{record.name}\n{record.url}\n{record.group}".casefold()
                    if needle not in haystack:
                        continue
                matched.append(record)
            return matched[start:] if count is None else matched[start : start + count]

    def groups(self) -> list[str]:
        self._ensure_loaded()
        with self._lock:
            return sorted({r.group for r in self._records.values() if r.group})

    def stats(self) -> dict[str, int]:
        self._ensure_loaded()
        with self._lock:
            records = list(self._records.values())
            return {
                "total": len(records),
                "enabled": sum(1 for r in records if r.enabled),
                "runnable": sum(1 for r in records if r.supports_js),
                "runnable_enabled": sum(1 for r in records if r.supports_js and r.enabled),
                "js": sum(1 for r in records if r.uses_js),
                "pure": sum(1 for r in records if not r.uses_js),
                "unsupported": sum(1 for r in records if not r.supports_js),
                "errors": sum(1 for r in records if r.last_error),
            }

    # -------------------------------------------------------------- mutation
    def set_enabled(self, source_id: str, enabled: bool) -> bool:
        self._ensure_loaded()
        with self._lock:
            record = self._records.get(str(source_id))
            if record is None:
                return False
            if enabled and not record.supports_js:
                record.enabled = False
                record.last_error = JS_UNSUPPORTED_REASON
                self._persist()
                return False
            record.enabled = bool(enabled)
            if enabled:
                record.last_error = ""
            self._persist()
            return True

    def batch_set_enabled(self, source_ids: Iterable[str], enabled: bool) -> dict[str, Any]:
        self._ensure_loaded()
        updated = 0
        missing: list[str] = []
        rejected: list[str] = []
        with self._lock:
            for source_id in source_ids:
                sid = str(source_id)
                record = self._records.get(sid)
                if record is None:
                    missing.append(sid)
                elif enabled and not record.supports_js:
                    rejected.append(sid)
                else:
                    if record.enabled != bool(enabled):
                        updated += 1
                    record.enabled = bool(enabled)
                    if enabled:
                        record.last_error = ""
            self._persist()
        return {"updated": updated, "missing": missing, "rejected": rejected}

    def remove_sources(self, source_ids: Iterable[str]) -> int:
        self._ensure_loaded()
        removed = 0
        with self._lock:
            for source_id in source_ids:
                if self._records.pop(str(source_id), None) is not None:
                    removed += 1
            if removed:
                self._persist()
        return removed

    def clear_all(self) -> int:
        self._ensure_loaded()
        with self._lock:
            count = len(self._records)
            self._records.clear()
            self._persist()
        return count

    def mark_checked(self, source_id: str, *, error: str = "", checked_at: float | None = None) -> bool:
        self._ensure_loaded()
        with self._lock:
            record = self._records.get(str(source_id))
            if record is None:
                return False
            record.last_error = str(error or "")
            record.last_checked_at = time.time() if checked_at is None else float(checked_at)
            self._persist()
            return True

    def mark_checked_batch(
        self, updates: Mapping[str, str], *, checked_at: float | None = None
    ) -> int:
        """Apply many check results with one atomic disk write."""
        if not updates:
            return 0
        self._ensure_loaded()
        timestamp = time.time() if checked_at is None else float(checked_at)
        changed = 0
        with self._lock:
            for source_id, error in updates.items():
                record = self._records.get(str(source_id))
                if record is None:
                    continue
                record.last_error = str(error or "")
                record.last_checked_at = timestamp
                changed += 1
            if changed:
                self._persist()
        return changed

    def move_sources_top(self, source_ids: Iterable[str]) -> int:
        """Move selected sources to the front, preserving their current list order."""
        self._ensure_loaded()
        with self._lock:
            selected_ids = {str(source_id) for source_id in source_ids}
            moved = [r for sid, r in self._records.items() if sid in selected_ids]
            if not moved:
                return 0
            rest = [r for sid, r in self._records.items() if sid not in selected_ids]
            self._records = {r.source_id: r for r in (*moved, *rest)}
            self._persist()
            return len(moved)

    def move_sources_bottom(self, source_ids: Iterable[str]) -> int:
        """Move selected sources to the end, preserving their current list order."""
        self._ensure_loaded()
        with self._lock:
            selected_ids = {str(source_id) for source_id in source_ids}
            moved = [r for sid, r in self._records.items() if sid in selected_ids]
            if not moved:
                return 0
            rest = [r for sid, r in self._records.items() if sid not in selected_ids]
            self._records = {r.source_id: r for r in (*rest, *moved)}
            self._persist()
            return len(moved)

    def set_group(self, source_ids: Iterable[str], group: str) -> int:
        """Assign a group to selected sources and persist once."""
        self._ensure_loaded()
        value = str(group or "").strip()
        wanted = {str(source_id) for source_id in source_ids}
        updated = 0
        with self._lock:
            for sid, record in self._records.items():
                if sid not in wanted:
                    continue
                record.group = value
                if isinstance(record.raw, dict):
                    record.raw["bookSourceGroup"] = value
                updated += 1
            if updated:
                self._persist()
        return updated

    def export_sources_json(self, source_ids: Iterable[str]) -> str:
        """Serialize selected raw source objects in the requested order."""
        self._ensure_loaded()
        ordered_ids: list[str] = []
        seen: set[str] = set()
        for source_id in source_ids:
            sid = str(source_id)
            if sid not in seen:
                seen.add(sid)
                ordered_ids.append(sid)
        payload: list[dict[str, Any]] = []
        with self._lock:
            for sid in ordered_ids:
                record = self._records.get(sid)
                if record is not None:
                    payload.append(record.raw)
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def close(self) -> None:
        """Compatibility no-op; all mutations are persisted immediately."""
        return None
