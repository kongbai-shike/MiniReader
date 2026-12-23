"""Persistence for the bundled online-books plugin (pure Python, no Qt).

Everything is rooted at the plugin's private data directory
(``user_data_dir()/plugin_data/online_books/`` on a real host):

``shelf.json``
    Reading shelf (metadata + added time), reading history (most recent first)
    and per-book chapter/offset progress.  Atomic writes, tolerant reads: a
    corrupt file degrades to empty defaults and never raises in the reader.

``cache/``
    TOC cache JSON files and plain-text chapter bodies.  Every book/chapter id
    is hashed (SHA-256) before becoming part of a file name, so arbitrary,
    very long or hostile remote ids cannot escape the cache directory or
    collide with path syntax.  A simple LRU-style byte / entry cap keeps the
    disk cache bounded.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

from .models import OnlineBookMeta, OnlineChapter

logger = logging.getLogger(__name__)

__all__ = [
    "OnlineShelfStore",
    "ChapterCacheStore",
    "SHELF_FILE_NAME",
    "MAX_HISTORY_ITEMS",
]

#: File name inside the plugin data dir.
SHELF_FILE_NAME = "shelf.json"
#: Current schema version written to shelf.json.
SHELF_VERSION = 1
#: Upper bound for remembered reading history.
MAX_HISTORY_ITEMS = 200
#: Default disk cache cap for chapter bodies (bytes).
DEFAULT_CACHE_BYTES = 64 * 1024 * 1024


class _Record(dict):
    """A plain dict that also supports attribute access (e.g. ``.chapter``)."""

    def __getattr__(self, name: str) -> Any:
        if name in self:
            return self[name]
        if name == "timestamp" and "updated_at" in self:
            return self["updated_at"]
        if name == "id" and "book_id" in self:
            return self["book_id"]
        raise AttributeError(name)

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


def _atomic_write_text(path: Path, text: str) -> bool:
    tmp_name: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
        return True
    except (OSError, UnicodeError, TypeError, ValueError) as exc:
        logger.warning("cannot write cache file %s: %s", path, exc)
        return False
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _atomic_write_json(path: Path, payload: Any) -> tuple[bool, str]:
    tmp_name: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
        return True, ""
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("cannot write JSON file %s: %s", path, exc)
        return False, str(exc) or type(exc).__name__
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_nonneg(value: Any, default: int = 0) -> int:
    return max(0, _as_int(value, default))


def _as_float(value: Any, fallback: float) -> float:
    if value is None:
        return fallback
    try:
        result = float(value)
    except (TypeError, ValueError):
        return fallback
    if result != result or result in (float("inf"), float("-inf")):
        return fallback
    return result


def _coerce_meta(book: Any) -> OnlineBookMeta:
    """Accept OnlineBook, OnlineBookMeta, a metadata mapping or an id string."""
    if isinstance(book, OnlineBookMeta):
        return book
    if isinstance(book, Mapping):
        return OnlineBookMeta.from_dict(book)
    if isinstance(book, str):
        parts = book.split(":", 2)
        # 只有 id 字符串时，用远程 id 当默认书名，比塞入整串 "ol:频道:..." 更可读。
        title = parts[2] if len(parts) == 3 and parts[0] == "ol" and parts[2] else book
        return OnlineBookMeta.from_dict({"id": book, "title": title})
    # The same plugin can be imported under its package name and under the
    # manager's isolated dynamic module name; compare structure, not class
    # identity, so objects from either copy work.
    if hasattr(book, "channel_id") and hasattr(book, "remote_id") and not hasattr(book, "meta"):
        try:
            return OnlineBookMeta.from_dict(book)
        except (TypeError, ValueError):
            pass
    to_dict = getattr(book, "to_dict", None)
    if callable(to_dict):
        try:
            converted = to_dict()
        except Exception:  # noqa: BLE001 - fall back to .meta / attrs
            converted = None
        if isinstance(converted, Mapping):
            try:
                return OnlineBookMeta.from_dict(converted)
            except (TypeError, ValueError):
                pass
    meta = getattr(book, "meta", None)
    if meta is not None and meta is not book:
        if isinstance(meta, OnlineBookMeta):
            return meta
        if isinstance(meta, Mapping):
            return OnlineBookMeta.from_dict(meta)
        meta_dict = getattr(meta, "to_dict", None)
        if callable(meta_dict):
            converted = meta_dict()
            if isinstance(converted, Mapping):
                return OnlineBookMeta.from_dict(converted)
    if hasattr(book, "channel_id") and hasattr(book, "remote_id"):
        return OnlineBookMeta.from_dict(book)
    raise TypeError(f"cannot use {type(book).__name__} as online book metadata")


def _book_id_of(book: Any) -> str:
    if isinstance(book, str):
        return book
    value = getattr(book, "id", None)
    if isinstance(value, str) and value:
        return value
    return _coerce_meta(book).id


# ---------------------------------------------------------------------------
# shelf / history / progress
# ---------------------------------------------------------------------------

class OnlineShelfStore:
    """Atomic, corruption-tolerant store for shelf, history and progress.

    ``OnlineShelfStore(data_dir)`` keeps ``<data_dir>/shelf.json``;
    passing a path ending in ``.json`` uses it directly.  Every public method
    is re-entrant/thread-safe within the process and reads fresh state from
    disk so two store instances over the same directory agree.
    """

    def __init__(self, data_dir: Path | str) -> None:
        candidate = Path(data_dir)
        if candidate.suffix.lower() == ".json":
            self.path = candidate
            self.data_dir = candidate.parent
        else:
            self.data_dir = candidate
            self.path = candidate / SHELF_FILE_NAME
        self._lock = threading.RLock()

    # -- raw state ----------------------------------------------------------
    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {"version": SHELF_VERSION, "shelf": [], "history": [], "progress": {}}

    def _load_unlocked(self) -> dict[str, Any]:
        state = self._empty_state()
        try:
            with self.path.open("r", encoding="utf-8-sig") as handle:
                raw = json.load(handle)
        except FileNotFoundError:
            return state
        except (OSError, ValueError, UnicodeError) as exc:
            logger.warning("cannot read online shelf %s: %s", self.path, exc)
            return state
        if not isinstance(raw, Mapping):
            logger.warning("online shelf %s is not a JSON object; ignoring it", self.path)
            return state

        shelf_raw = raw.get("shelf", [])
        if isinstance(shelf_raw, Mapping):
            # Tolerate a hand-written {"id": {...}} shelf map.
            entries = list(shelf_raw.values())
        elif isinstance(shelf_raw, list):
            entries = shelf_raw
        else:
            entries = []
        seen: set[str] = set()
        for item in entries:
            if not isinstance(item, Mapping):
                continue
            meta_raw = item.get("book", item.get("meta", item))
            try:
                meta = OnlineBookMeta.from_dict(meta_raw)
                book_id = meta.id
            except (TypeError, ValueError):
                continue
            if book_id in seen:
                continue
            seen.add(book_id)
            state["shelf"].append(
                {"meta": meta, "added_at": _as_float(item.get("added_at"), 0.0)}
            )

        history_raw = raw.get("history", [])
        history_items = list(history_raw.values()) if isinstance(history_raw, Mapping) else (
            history_raw if isinstance(history_raw, list) else []
        )
        seen.clear()
        for item in history_items:
            if not isinstance(item, Mapping):
                continue
            meta_raw = item.get("book", item.get("meta", item))
            try:
                meta = OnlineBookMeta.from_dict(meta_raw)
                book_id = meta.id
            except (TypeError, ValueError):
                continue
            if book_id in seen:
                continue
            seen.add(book_id)
            state["history"].append(
                {
                    "meta": meta,
                    "chapter": _as_nonneg(item.get("chapter", item.get("index", 0))),
                    "offset": _as_nonneg(item.get("offset", 0)),
                    "read_at": _as_float(
                        item.get("read_at", item.get("updated_at", item.get("timestamp"))),
                        0.0,
                    ),
                }
            )
        # Most recent first even if the file was hand-edited out of order.
        state["history"].sort(key=lambda e: e["read_at"], reverse=True)

        progress_raw = raw.get("progress", {})
        if isinstance(progress_raw, Mapping):
            for book_id, entry in progress_raw.items():
                if not isinstance(book_id, str) or not book_id or not isinstance(entry, Mapping):
                    continue
                state["progress"][book_id] = {
                    "chapter": _as_nonneg(entry.get("chapter", 0)),
                    "offset": _as_nonneg(entry.get("offset", 0)),
                    "updated_at": _as_float(
                        entry.get("updated_at", entry.get("timestamp")),
                        0.0,
                    ),
                }
        return state

    def _serialize(self, state: dict[str, Any]) -> dict[str, Any]:
        return {
            "version": SHELF_VERSION,
            "shelf": [
                {"book": entry["meta"].to_dict(), "added_at": entry["added_at"]}
                for entry in state["shelf"]
            ],
            "history": [
                {
                    "book": entry["meta"].to_dict(),
                    "chapter": int(entry["chapter"]),
                    "offset": int(entry["offset"]),
                    "read_at": entry["read_at"],
                }
                for entry in state["history"]
            ],
            "progress": {
                str(book_id): {
                    "chapter": int(entry["chapter"]),
                    "offset": int(entry["offset"]),
                    "updated_at": entry["updated_at"],
                }
                for book_id, entry in state["progress"].items()
            },
        }

    def _save_unlocked(self, state: dict[str, Any]) -> bool:
        ok, _message = _atomic_write_json(self.path, self._serialize(state))
        return ok

    # -- shelf --------------------------------------------------------------
    def add_to_shelf(self, book: Any, *, added_at: float | None = None) -> bool:
        """Add or refresh metadata for *book* on the shelf; returns success."""
        try:
            meta = _coerce_meta(book)
            book_id = meta.id
        except (TypeError, ValueError) as exc:
            logger.warning("cannot add book to online shelf: %s", exc)
            return False
        timestamp = _as_float(added_at, time.time())
        with self._lock:
            state = self._load_unlocked()
            for entry in state["shelf"]:
                if entry["meta"].id == book_id:
                    entry["meta"] = meta
                    if added_at is not None:
                        entry["added_at"] = timestamp
                    return self._save_unlocked(state)
            state["shelf"].append({"meta": meta, "added_at": timestamp})
            return self._save_unlocked(state)

    def remove_from_shelf(self, book_id: str) -> bool:
        try:
            target = _book_id_of(book_id) if not isinstance(book_id, str) else book_id
        except (TypeError, ValueError):
            return False
        if not isinstance(target, str) or not target:
            return False
        with self._lock:
            state = self._load_unlocked()
            before = len(state["shelf"])
            state["shelf"] = [e for e in state["shelf"] if e["meta"].id != target]
            if len(state["shelf"]) == before:
                return False
            return self._save_unlocked(state)

    def is_in_shelf(self, book_id: str) -> bool:
        if not isinstance(book_id, str) or not book_id:
            return False
        with self._lock:
            state = self._load_unlocked()
            return any(e["meta"].id == book_id for e in state["shelf"])

    def list_shelf(self) -> list[OnlineBookMeta]:
        """Shelf metadata in insertion order (oldest added first)."""
        with self._lock:
            state = self._load_unlocked()
            return [entry["meta"] for entry in state["shelf"]]

    def list_shelf_entries(self) -> list[dict]:
        with self._lock:
            state = self._load_unlocked()
            return [
                _Record(book=e["meta"], id=e["meta"].id, added_at=e["added_at"])
                for e in state["shelf"]
            ]

    # -- history ------------------------------------------------------------
    def _resolve_meta_unlocked(self, book: Any, state: dict[str, Any]) -> OnlineBookMeta:
        if isinstance(book, str):
            for entry in state["shelf"]:
                if entry["meta"].id == book:
                    return entry["meta"]
            for entry in state["history"]:
                if entry["meta"].id == book:
                    return entry["meta"]
        return _coerce_meta(book)

    def record_history(
        self,
        book: Any,
        chapter: int = 0,
        offset: int = 0,
        timestamp: float | None = None,
        *,
        read_at: float | None = None,
    ) -> bool:
        """Insert/refresh *book* as the most recent history entry."""
        ts = _as_float(read_at if read_at is not None else timestamp, time.time())
        chapter = _as_nonneg(chapter)
        offset = _as_nonneg(offset)
        with self._lock:
            state = self._load_unlocked()
            try:
                meta = self._resolve_meta_unlocked(book, state)
                book_id = meta.id
            except (TypeError, ValueError) as exc:
                logger.warning("cannot record online history: %s", exc)
                return False
            state["history"] = [e for e in state["history"] if e["meta"].id != book_id]
            state["history"].insert(
                0,
                {"meta": meta, "chapter": chapter, "offset": offset, "read_at": ts},
            )
            state["history"].sort(key=lambda e: e["read_at"], reverse=True)
            if len(state["history"]) > MAX_HISTORY_ITEMS:
                del state["history"][MAX_HISTORY_ITEMS:]
            return self._save_unlocked(state)

    def list_history(self, limit: int | None = None) -> list[OnlineBookMeta]:
        """History metadata, most recently read first."""
        with self._lock:
            state = self._load_unlocked()
            items = state["history"]
            if limit is not None:
                try:
                    n = int(limit)
                except (TypeError, ValueError):
                    n = 0
                items = items[: max(0, n)]
            return [entry["meta"] for entry in items]

    def list_history_entries(self, limit: int | None = None) -> list[_Record]:
        """Flat history rows (metadata fields + chapter/offset/read_at)."""
        with self._lock:
            state = self._load_unlocked()
            items = state["history"]
            if limit is not None:
                try:
                    n = max(0, int(limit))
                except (TypeError, ValueError):
                    n = 0
                items = items[:n]
            rows: list[_Record] = []
            for entry in items:
                data = entry["meta"].to_dict()
                data.update(
                    {
                        "id": entry["meta"].id,
                        "chapter": entry["chapter"],
                        "offset": entry["offset"],
                        "read_at": entry["read_at"],
                    }
                )
                rows.append(_Record(data))
            return rows

    def get_history_entry(self, book_id: str) -> _Record | None:
        if not isinstance(book_id, str) or not book_id:
            return None
        with self._lock:
            state = self._load_unlocked()
            for entry in state["history"]:
                if entry["meta"].id == book_id:
                    data = entry["meta"].to_dict()
                    data.update(
                        {
                            "id": entry["meta"].id,
                            "chapter": entry["chapter"],
                            "offset": entry["offset"],
                            "read_at": entry["read_at"],
                        }
                    )
                    return _Record(data)
            return None

    def remove_history(self, book_id: str) -> bool:
        if not isinstance(book_id, str) or not book_id:
            return False
        with self._lock:
            state = self._load_unlocked()
            before = len(state["history"])
            state["history"] = [e for e in state["history"] if e["meta"].id != book_id]
            if len(state["history"]) == before:
                return False
            return self._save_unlocked(state)

    # -- progress -----------------------------------------------------------
    def save_progress(
        self,
        book_id: str,
        chapter: int,
        offset: int,
        timestamp: float | None = None,
        *,
        updated_at: float | None = None,
    ) -> bool:
        if not isinstance(book_id, str) or not book_id:
            return False
        ts = _as_float(updated_at if updated_at is not None else timestamp, time.time())
        entry = {
            "chapter": _as_nonneg(chapter),
            "offset": _as_nonneg(offset),
            "updated_at": ts,
        }
        with self._lock:
            state = self._load_unlocked()
            state["progress"][book_id] = entry
            return self._save_unlocked(state)

    def get_progress(self, book_id: str) -> _Record | None:
        if not isinstance(book_id, str) or not book_id:
            return None
        with self._lock:
            state = self._load_unlocked()
            entry = state["progress"].get(book_id)
            if entry is None:
                return None
            return _Record(
                chapter=int(entry["chapter"]),
                offset=int(entry["offset"]),
                updated_at=entry["updated_at"],
            )

    def clear_progress(self, book_id: str) -> bool:
        if not isinstance(book_id, str) or not book_id:
            return False
        with self._lock:
            state = self._load_unlocked()
            if state["progress"].pop(book_id, None) is None:
                return False
            return self._save_unlocked(state)


# ---------------------------------------------------------------------------
# chapter / TOC disk cache
# ---------------------------------------------------------------------------

class ChapterCacheStore:
    """Disk cache for TOC JSON and chapter body text.

    ``ChapterCacheStore(data_dir)`` uses ``<data_dir>/cache``; passing a path
    whose final component is already ``cache`` uses it directly.  Book and
    chapter ids are hashed with SHA-256, so no user/remote string is ever
    joined raw into a filesystem path.

    Parameters
    ----------
    max_bytes:
        Cap for chapter text files (default 64 MiB).  ``None`` disables it.
    max_entries:
        Optional cap on the number of cached chapter bodies (alias:
        ``max_chapters`` / ``max_files``).  Least-recently-used entries (by
        mtime, refreshed on read) are evicted first whenever a put exceeds a
        cap.  ``None`` means no entry-count cap.
    """

    def __init__(
        self,
        data_dir: Path | str,
        *,
        max_bytes: int | None = DEFAULT_CACHE_BYTES,
        max_entries: int | None = None,
        max_chapters: int | None = None,
        max_files: int | None = None,
    ) -> None:
        candidate = Path(data_dir)
        if candidate.name.lower() == "cache":
            self.data_dir = candidate.parent
            self.cache_dir = candidate
        else:
            self.data_dir = candidate
            self.cache_dir = candidate / "cache"
        self.toc_dir = self.cache_dir / "toc"
        self.chapters_dir = self.cache_dir / "chapters"
        self.max_bytes = None if max_bytes is None else max(0, int(max_bytes))
        entries = max_entries
        if entries is None:
            entries = max_chapters if max_chapters is not None else max_files
        self.max_entries = None if entries is None else max(0, int(entries))
        self._lock = threading.RLock()
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("cannot create chapter cache directory %s: %s", self.cache_dir, exc)

    # -- key / path helpers -------------------------------------------------
    @staticmethod
    def _hash(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()

    def _chapter_path(self, book_id: str, chapter_id: str) -> Path:
        return self.chapters_dir / self._hash(book_id) / (self._hash(chapter_id) + ".txt")

    def _toc_path(self, book_id: str) -> Path:
        return self.toc_dir / (self._hash(book_id) + ".json")

    @staticmethod
    def _valid_id(value: Any) -> bool:
        return isinstance(value, str) and bool(value)

    # -- chapters -----------------------------------------------------------
    def put_chapter(self, book_id: str, chapter_id: str, content: str | bytes) -> bool:
        if not self._valid_id(book_id) or not self._valid_id(chapter_id):
            return False
        if isinstance(content, (bytes, bytearray)):
            try:
                text = bytes(content).decode("utf-8")
            except UnicodeDecodeError:
                return False
        elif isinstance(content, str):
            text = content
        else:
            return False
        path = self._chapter_path(book_id, chapter_id)
        with self._lock:
            if not _atomic_write_text(path, text):
                return False
            self._enforce_limits_unlocked()
            return True

    def get_chapter(self, book_id: str, chapter_id: str) -> str | None:
        if not self._valid_id(book_id) or not self._valid_id(chapter_id):
            return None
        path = self._chapter_path(book_id, chapter_id)
        with self._lock:
            try:
                with path.open("r", encoding="utf-8", newline="") as handle:
                    text = handle.read()
            except FileNotFoundError:
                return None
            except (OSError, UnicodeError) as exc:
                logger.warning("cannot read cached chapter %s: %s", path, exc)
                return None
            try:
                os.utime(path, None)
            except OSError:
                pass
            return text

    def _iter_chapter_files(self) -> list[tuple[float, Path, int]]:
        result: list[tuple[float, Path, int]] = []
        try:
            book_dirs = list(self.chapters_dir.iterdir())
        except OSError:
            return result
        for book_dir in book_dirs:
            try:
                if not book_dir.is_dir():
                    continue
                files = list(book_dir.iterdir())
            except OSError:
                continue
            for file in files:
                if not file.is_file() or file.suffix != ".txt":
                    continue
                try:
                    stat = file.stat()
                except OSError:
                    continue
                result.append((stat.st_mtime, file, int(stat.st_size)))
        return result

    def _enforce_limits_unlocked(self) -> int:
        files = self._iter_chapter_files()
        if not files:
            return 0
        files.sort(key=lambda item: (item[0], str(item[1])))
        removed = 0
        if self.max_entries is not None and len(files) > self.max_entries:
            excess = len(files) - self.max_entries
            for _mtime, path, _size in files[:excess]:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
            files = files[excess:]

        def _prune_empty_dirs() -> None:
            try:
                for book_dir in self.chapters_dir.iterdir():
                    if book_dir.is_dir():
                        try:
                            next(book_dir.iterdir())
                        except StopIteration:
                            try:
                                book_dir.rmdir()
                            except OSError:
                                pass
                        except OSError:
                            pass
            except OSError:
                pass

        if self.max_bytes is not None:
            total = sum(size for _mtime, _path, size in files)
            remaining = list(files)
            while remaining and total > self.max_bytes:
                _mtime, path, size = remaining.pop(0)
                try:
                    path.unlink()
                    removed += 1
                    total -= size
                except OSError:
                    pass
        if removed:
            _prune_empty_dirs()
        return removed

    def enforce_limits(self) -> int:
        """Evict oldest chapter files until both caps hold; returns evicted count."""
        with self._lock:
            return self._enforce_limits_unlocked()

    def total_size(self) -> int:
        """Total bytes of cached chapter body files."""
        with self._lock:
            return sum(size for _mtime, _path, size in self._iter_chapter_files())

    total_bytes = total_size

    def entry_count(self) -> int:
        with self._lock:
            return len(self._iter_chapter_files())

    # -- TOC ----------------------------------------------------------------
    def put_toc(self, book_id: str, chapters: Iterable[Any]) -> bool:
        if not self._valid_id(book_id):
            return False
        if isinstance(chapters, (str, bytes, Mapping)):
            chapters = [chapters]
        try:
            items = list(chapters)
        except TypeError:
            return False
        serialized: list[dict] = []
        for pos, item in enumerate(items):
            try:
                chapter = OnlineChapter.from_dict(item, default_index=pos)
            except (TypeError, ValueError) as exc:
                logger.warning("cannot cache malformed TOC entry %d: %s", pos, exc)
                return False
            if not chapter.chapter_id:
                # The index is a stable key for chapters lacking a remote id.
                chapter = OnlineChapter(
                    chapter_id=f"index:{pos}",
                    title=chapter.title,
                    index=chapter.index,
                    is_vip=chapter.is_vip,
                    updated_at=chapter.updated_at,
                )
            serialized.append(chapter.to_dict())
        payload = {
            "version": 1,
            "book_id": book_id,
            "chapters": serialized,
        }
        with self._lock:
            ok, _message = _atomic_write_json(self._toc_path(book_id), payload)
            return ok

    def get_toc(self, book_id: str) -> list[OnlineChapter] | None:
        if not self._valid_id(book_id):
            return None
        path = self._toc_path(book_id)
        with self._lock:
            try:
                with path.open("r", encoding="utf-8-sig") as handle:
                    raw = json.load(handle)
            except FileNotFoundError:
                return None
            except (OSError, ValueError, UnicodeError) as exc:
                logger.warning("cannot read cached TOC %s: %s", path, exc)
                return None
            if not isinstance(raw, Mapping) or not isinstance(raw.get("chapters"), list):
                return None
            result: list[OnlineChapter] = []
            try:
                for pos, item in enumerate(raw["chapters"]):
                    result.append(OnlineChapter.from_dict(item, default_index=pos))
            except (TypeError, ValueError) as exc:
                logger.warning("cached TOC %s is malformed: %s", path, exc)
                return None
            return result

    # -- clearing -----------------------------------------------------------
    def clear_book(self, book_id: str) -> bool:
        """Remove cached TOC and all chapter bodies for one book."""
        if not self._valid_id(book_id):
            return False
        with self._lock:
            ok = True
            try:
                self._toc_path(book_id).unlink()
            except FileNotFoundError:
                pass
            except OSError:
                ok = False
            directory = self.chapters_dir / self._hash(book_id)
            try:
                if directory.is_symlink():
                    directory.unlink()
                elif directory.exists():
                    shutil.rmtree(directory)
            except FileNotFoundError:
                pass
            except OSError:
                ok = False
            return ok

    def clear_all(self) -> bool:
        """Remove every cached TOC and chapter file, keeping the cache root."""
        with self._lock:
            ok = True
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                children = list(self.cache_dir.iterdir())
            except OSError:
                return False
            for child in children:
                try:
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    ok = False
            return ok
