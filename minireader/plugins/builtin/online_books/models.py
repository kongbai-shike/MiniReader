"""Pure-Python online book models and the lazy chapter loading state machine.

``OnlineBook`` is a :class:`BookBase` subclass, so the existing ``MiniWindow``
and ``ReaderView`` can display it without knowing it came from the network.
Reading a chapter never blocks the caller: a cache miss returns a friendly
placeholder immediately and submits the real fetch to an injected scheduler
(worker thread).  When the fetch finishes the decoded text is stored in memory
and in the chapter cache, then ``on_chapter_loaded(book, index)`` is fired so
the host can redraw the currently displayed chapter.  The following chapter is
silently prefetched after a displayed chapter loads successfully.

No Qt import lives here (or anywhere else under ``minireader/plugins/``).
"""

from __future__ import annotations

import inspect
import logging
import threading
import time
from collections import OrderedDict, abc as collections_abc
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from minireader.core.book_base import KIND_TEXT, BookBase

logger = logging.getLogger(__name__)

__all__ = [
    "OnlineChapter",
    "OnlineBookMeta",
    "OnlineBook",
    "ChapterLoadScheduler",
    "make_online_book_id",
    "parse_online_book_id",
]


# ---------------------------------------------------------------------------
# metadata
# ---------------------------------------------------------------------------

def make_online_book_id(channel_id: str, remote_id: str) -> str:
    """Stable host-wide id for a book from one remote channel.

    Format: ``ol:<channel_id>:<remote_id>``.  Both components must be
    non-empty and the channel id may not contain ``:`` (otherwise the id could
    not be parsed back unambiguously).
    """
    channel = str(channel_id).strip() if channel_id is not None else ""
    remote = str(remote_id).strip() if remote_id is not None else ""
    if not channel:
        raise ValueError("channel_id must be a non-empty string")
    if not remote:
        raise ValueError("remote_id must be a non-empty string")
    if ":" in channel:
        raise ValueError("channel_id must not contain ':'")
    return f"ol:{channel}:{remote}"


def parse_online_book_id(book_id: str) -> tuple[str, str] | None:
    """Inverse of :func:`make_online_book_id`; returns ``(channel, remote)`` or None."""
    if not isinstance(book_id, str):
        return None
    if not book_id.startswith("ol:"):
        return None
    parts = book_id.split(":", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


@dataclass
class OnlineChapter:
    """One chapter entry in an online book's table of contents."""

    chapter_id: str
    title: str
    index: int = 0
    is_vip: bool = False
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "chapter_id": str(self.chapter_id),
            "title": str(self.title),
            "index": int(self.index),
            "is_vip": bool(self.is_vip),
            "updated_at": str(self.updated_at or ""),
        }

    @classmethod
    def from_dict(cls, data: Any, *, default_index: int = 0) -> "OnlineChapter":
        if isinstance(data, cls):
            return data
        if isinstance(data, Mapping):
            def pick(*keys: str, default: Any = "") -> Any:
                for key in keys:
                    if key in data and data[key] is not None:
                        return data[key]
                return default

            chapter_id = pick("chapter_id", "id", "cid", "remote_id", default="")
            title = pick("title", "name", default="")
            raw_index = pick("index", "idx", "order", default=default_index)
            try:
                index = int(raw_index)
            except (TypeError, ValueError):
                index = default_index
            vip = pick("is_vip", "vip", "isVip", default=False)
            updated = pick("updated_at", "updatedAt", "update_time", "updated", default="")
            return cls(
                chapter_id=str(chapter_id),
                title=str(title),
                index=index,
                is_vip=bool(vip),
                updated_at=str(updated or ""),
            )
        if isinstance(data, (tuple, list)) and len(data) >= 2:
            index = default_index
            if len(data) >= 3:
                try:
                    index = int(data[2])
                except (TypeError, ValueError):
                    index = default_index
            return cls(str(data[0]), str(data[1]), index=index)
        if isinstance(data, str):
            return cls(str(default_index), data, index=default_index)
        raise TypeError(f"cannot convert {type(data).__name__} to OnlineChapter")


@dataclass
class OnlineBookMeta:
    """Bibliographic metadata of an online book."""

    channel_id: str
    remote_id: str
    title: str
    author: str = ""
    cover_url: str = ""
    category: str = ""
    status: str = ""
    intro: str = ""
    latest_chapter: str = ""
    total_chapters: int = 0
    updated_at: str = ""

    @property
    def id(self) -> str:
        """The stable online book id (see :func:`make_online_book_id`)."""
        return make_online_book_id(self.channel_id, self.remote_id)

    def to_dict(self) -> dict:
        return {
            "channel_id": str(self.channel_id),
            "remote_id": str(self.remote_id),
            "title": str(self.title),
            "author": str(self.author or ""),
            "cover_url": str(self.cover_url or ""),
            "category": str(self.category or ""),
            "status": str(self.status or ""),
            "intro": str(self.intro or ""),
            "latest_chapter": str(self.latest_chapter or ""),
            "total_chapters": int(self.total_chapters or 0),
            "updated_at": str(self.updated_at or ""),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "OnlineBookMeta":
        if isinstance(data, cls):
            return data
        # A plugin module may be loaded under two names (its normal package
        # name and the manager's isolated dynamic module).  Accept metadata
        # objects from the other copy too: duck-typed ``to_dict()`` first,
        # then plain attribute bags / wrapper objects (``book.meta``).
        if not isinstance(data, Mapping):
            converted = None
            to_dict = getattr(data, "to_dict", None)
            if callable(to_dict):
                try:
                    converted = to_dict()
                except Exception:  # noqa: BLE001 - try the attribute path
                    converted = None
            if isinstance(converted, Mapping):
                data = converted
            elif hasattr(data, "channel_id") and hasattr(data, "remote_id"):
                data = {
                    "channel_id": getattr(data, "channel_id"),
                    "remote_id": getattr(data, "remote_id"),
                    "title": getattr(data, "title", ""),
                    "author": getattr(data, "author", ""),
                    "cover_url": getattr(data, "cover_url", ""),
                    "category": getattr(data, "category", ""),
                    "status": getattr(data, "status", ""),
                    "intro": getattr(data, "intro", ""),
                    "latest_chapter": getattr(data, "latest_chapter", ""),
                    "total_chapters": getattr(data, "total_chapters", 0),
                    "updated_at": getattr(data, "updated_at", ""),
                }
            else:
                meta = getattr(data, "meta", None)
                if meta is not None and meta is not data:
                    data = cls.from_dict(meta)
        if not isinstance(data, Mapping):
            if isinstance(data, cls):
                return data
            raise TypeError(f"cannot convert {type(data).__name__} to OnlineBookMeta")
        source: Mapping[str, Any] = data
        # Accept a wrapper such as a shelf entry {"book": {...}, ...}.
        if "channel_id" not in source and "remote_id" not in source:
            for key in ("meta", "book", "book_meta"):
                nested = source.get(key)
                if isinstance(nested, cls):
                    return nested
                if isinstance(nested, Mapping):
                    source = nested
                    break
        if isinstance(source, cls):
            return source

        channel_id = source.get("channel_id") or source.get("channel") or ""
        remote_id = source.get("remote_id") or source.get("book_id") or source.get("remote") or ""
        raw_id = source.get("id") or source.get("book_id") or ""
        if (not channel_id or not remote_id) and isinstance(raw_id, str):
            parsed = parse_online_book_id(raw_id)
            if parsed is not None:
                channel_id = channel_id or parsed[0]
                remote_id = remote_id or parsed[1]
        if not channel_id or not remote_id:
            raise ValueError(
                "OnlineBookMeta requires non-empty channel_id and remote_id "
                "(or an id shaped like 'ol:<channel>:<remote>')"
            )
        if ":" in str(channel_id):
            raise ValueError("channel_id must not contain ':'")
        title = source.get("title") or source.get("name") or str(remote_id)
        try:
            total = int(source.get("total_chapters") or source.get("chapters_count") or 0)
        except (TypeError, ValueError):
            total = 0
        return cls(
            channel_id=str(channel_id),
            remote_id=str(remote_id),
            title=str(title),
            author=str(source.get("author") or ""),
            cover_url=str(source.get("cover_url") or source.get("cover") or ""),
            category=str(source.get("category") or ""),
            status=str(source.get("status") or ""),
            intro=str(source.get("intro") or source.get("description") or ""),
            latest_chapter=str(
                source.get("latest_chapter") or source.get("last_chapter") or ""
            ),
            total_chapters=max(0, total),
            updated_at=str(
                source.get("updated_at")
                or source.get("updatedAt")
                or source.get("update_time")
                or source.get("last_updated")
                or ""
            ),
        )


# ---------------------------------------------------------------------------
# background scheduler
# ---------------------------------------------------------------------------

class ChapterLoadScheduler:
    """Small thread-pool scheduler for chapter fetches.

    ``submit(task, on_done)`` runs ``task()`` on a worker thread and invokes
    ``on_done(result, error)`` exactly once (``error`` is the raised exception
    or ``None``).  All callbacks are isolated and suppressed once
    :meth:`shutdown` has been called, so a disabled/unloaded plugin cannot
    call back into the host.

    The public surface is intentionally tiny and Qt-free; a book only needs an
    object with the same ``submit(task, on_done)`` method (a callable
    ``scheduler(task, on_done)`` or a ``concurrent.futures.Executor`` are also
    accepted by :class:`OnlineBook`).
    """

    def __init__(self, max_workers: int = 2, *, thread_name_prefix: str = "minireader-online-books") -> None:
        workers = max(1, int(max_workers))
        self._executor = ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix=thread_name_prefix
        )
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._pending = 0
        self._closed = False

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def pending(self) -> int:
        with self._lock:
            return self._pending

    def pending_count(self) -> int:
        return self.pending

    def submit(self, task: Callable[[], Any], on_done: Callable[[Any, BaseException | None], Any] | None = None) -> bool:
        if not callable(task):
            raise TypeError("task must be callable")
        with self._lock:
            if self._closed:
                return False
            self._pending += 1
        try:
            future = self._executor.submit(task)
        except (RuntimeError, OSError) as exc:
            with self._lock:
                self._pending -= 1
                self._condition.notify_all()
            logger.warning("cannot submit chapter load task: %s", exc)
            return False

        def _complete(done) -> None:
            result: Any = None
            error: BaseException | None = None
            try:
                if done.cancelled():
                    error = RuntimeError("chapter load cancelled")
                else:
                    try:
                        result = done.result()
                    except BaseException as exc:  # noqa: BLE001 - delivered to on_done
                        error = exc
            finally:
                with self._lock:
                    self._pending = max(0, self._pending - 1)
                    allow_callback = not self._closed
                    self._condition.notify_all()
            if not allow_callback or on_done is None:
                return
            try:
                on_done(result, error)
            except Exception:  # noqa: BLE001 - never let a consumer kill the worker
                logger.exception("chapter load completion callback failed")

        future.add_done_callback(_complete)
        return True

    def wait_until_idle(self, timeout: float | None = None) -> bool:
        """Block until no submitted task is unfinished (useful in tests).

        Returns ``True`` when idle; ``False`` on timeout.  Do not call this on
        the GUI thread while waiting for work that itself needs the GUI thread.
        """
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        with self._condition:
            while self._pending > 0:
                if deadline is None:
                    self._condition.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._condition.wait(remaining)
            return True

    def shutdown(self, *, wait: bool = False) -> None:
        """Stop accepting work, cancel queued tasks and suppress callbacks.

        In-flight calls cannot be interrupted in Python; their results are
        ignored because ``_complete`` checks ``closed``.  Never blocks by
        default: disabling a plugin must not hang the UI on a slow network.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
        try:
            self._executor.shutdown(wait=wait, cancel_futures=True)
        except TypeError:  # pragma: no cover - Python < 3.9 fallback
            self._executor.shutdown(wait=wait)

    def close(self) -> None:
        self.shutdown()


# ---------------------------------------------------------------------------
# book model
# ---------------------------------------------------------------------------

class OnlineBook(BookBase):
    """A lazily loaded online book that plugs into the existing reader UI."""

    kind = KIND_TEXT
    is_local = False

    def __init__(
        self,
        meta: OnlineBookMeta | Mapping[str, Any] | str | None = None,
        chapters: Iterable[Any] | None = None,
        *,
        loader: Callable[..., Any] | None = None,
        scheduler: Any | None = None,
        cache: Any | None = None,
        store: Any | None = None,
        refresh_callback: Callable[..., Any] | None = None,
        on_chapter_loaded: Callable[..., Any] | None = None,
        toc: Iterable[Any] | None = None,
        channel_id: str | None = None,
        remote_id: str | None = None,
        title: str | None = None,
        author: str | None = None,
        load_chapter: Callable[..., Any] | None = None,
        fetch_chapter: Callable[..., Any] | None = None,
        cache_store: Any | None = None,
        shelf: Any | None = None,
        shelf_store: Any | None = None,
        on_refresh: Callable[..., Any] | None = None,
        meta_dict: Mapping[str, Any] | None = None,
    ) -> None:
        if meta is None and meta_dict is not None:
            meta = meta_dict
        resolved: OnlineBookMeta | None = None
        if isinstance(meta, OnlineBookMeta):
            resolved = meta
        elif isinstance(meta, str) and parse_online_book_id(meta) is not None and channel_id is None:
            parsed = parse_online_book_id(meta)
            assert parsed is not None
            resolved = OnlineBookMeta(
                channel_id=parsed[0],
                remote_id=parsed[1],
                title=title or parsed[1],
                author=author or "",
            )
        elif isinstance(meta, str) and channel_id is not None and remote_id is not None:
            resolved = OnlineBookMeta(
                channel_id=channel_id,
                remote_id=remote_id,
                title=title or meta,
                author=author or "",
            )
        elif meta is None and channel_id is not None and remote_id is not None:
            resolved = OnlineBookMeta(
                channel_id=channel_id,
                remote_id=remote_id,
                title=title or str(remote_id),
                author=author or "",
            )
        elif meta is not None:
            # Mapping, a foreign OnlineBook instance, or an OnlineBookMeta
            # copy from another import of this plugin.
            try:
                resolved = OnlineBookMeta.from_dict(meta)
            except TypeError:
                resolved = None
        if resolved is None:
            raise ValueError(
                "OnlineBook requires a OnlineBookMeta/mapping or channel_id and remote_id"
            )
        # Apply explicit overrides without mutating a caller-owned metadata object.
        updates: dict[str, Any] = {}
        if channel_id is not None and channel_id != resolved.channel_id:
            updates["channel_id"] = str(channel_id)
        if remote_id is not None and remote_id != resolved.remote_id:
            updates["remote_id"] = str(remote_id)
        if title is not None and title != resolved.title:
            updates["title"] = str(title)
        if author is not None and author != resolved.author:
            updates["author"] = str(author)
        if updates:
            data = resolved.to_dict()
            data.update(updates)
            resolved = OnlineBookMeta.from_dict(data)
        # Validate the id early (non-empty channel/remote, channel without ':').
        resolved.id  # noqa: B018 - property raises ValueError for malformed metadata
        self.meta = resolved

        selected_chapters = chapters if chapters is not None else toc
        self._chapters: list[OnlineChapter] = self._normalize_chapters(selected_chapters)
        self.loader = loader if loader is not None else (load_chapter or fetch_chapter)
        self.cache = cache if cache is not None else cache_store
        self.store = store if store is not None else (shelf if shelf is not None else shelf_store)
        self._refresh_callback = refresh_callback if refresh_callback is not None else on_refresh
        self._loaded_callback = on_chapter_loaded
        self._refresh_listeners: list[Callable[..., Any]] = []

        self._lock = threading.RLock()
        self._memory: OrderedDict[int, str] = OrderedDict()
        self._pending: dict[int, int] = {}
        self._errors: dict[int, str] = {}
        self._next_token = 0
        self._displayed_index = 0
        self._closed = False
        self._max_memory_chapters = 8

        self._scheduler_owned = scheduler is None
        self.scheduler = (
            ChapterLoadScheduler(max_workers=1, thread_name_prefix="minireader-online-book")
            if scheduler is None
            else scheduler
        )
        # Persist the table of contents with its chapter ids so a later
        # offline open can still rebuild the reader's chapter list.
        if self.cache is not None and self._chapters:
            try:
                self.cache.put_toc(self.id, self._chapters)
            except Exception:  # noqa: BLE001 - cache is best-effort
                logger.exception("cannot cache TOC for %s", self.id)

    # -- identity / metadata ------------------------------------------------
    @property
    def id(self) -> str:
        return make_online_book_id(self.meta.channel_id, self.meta.remote_id)

    @property
    def title(self) -> str:
        return self.meta.title or self.meta.remote_id

    @property
    def author(self) -> str:
        return self.meta.author

    @property
    def chapters(self) -> list[OnlineChapter]:
        return self._chapters

    @property
    def chapter_count(self) -> int:
        return len(self._chapters)

    @property
    def path(self) -> str:
        return f"online://{self.meta.channel_id}/{self.meta.remote_id}"

    encoding_label = "在线"
    confident = True

    def _normalize_chapters(self, items: Iterable[Any] | None) -> list[OnlineChapter]:
        result: list[OnlineChapter] = []
        if items is None:
            return result
        if isinstance(items, (str, bytes, Mapping)):
            items = [items]
        try:
            iterator = list(items)
        except TypeError:
            return result
        for pos, item in enumerate(iterator):
            try:
                if isinstance(item, OnlineChapter):
                    chapter = item
                elif isinstance(item, Mapping):
                    data = dict(item)
                    if data.get("index") is None:
                        data["index"] = pos
                    chapter = OnlineChapter.from_dict(data, default_index=pos)
                elif hasattr(item, "chapter_id") and hasattr(item, "title"):
                    chapter = OnlineChapter(
                        chapter_id=str(getattr(item, "chapter_id")),
                        title=str(getattr(item, "title")),
                        index=int(getattr(item, "index", pos)),
                        is_vip=bool(getattr(item, "is_vip", False)),
                        updated_at=str(getattr(item, "updated_at", "") or ""),
                    )
                else:
                    chapter = OnlineChapter.from_dict(item, default_index=pos)
            except (TypeError, ValueError) as exc:
                logger.warning("ignoring malformed chapter entry at %d: %s", pos, exc)
                continue
            result.append(chapter)
        return result

    def update_meta(self, meta: OnlineBookMeta | Mapping[str, Any]) -> None:
        """Replace bibliographic metadata (id remains the stable book id)."""
        new_meta = meta if isinstance(meta, OnlineBookMeta) else OnlineBookMeta.from_dict(meta)
        if (
            new_meta.channel_id != self.meta.channel_id
            or new_meta.remote_id != self.meta.remote_id
        ):
            raise ValueError("metadata channel_id/remote_id cannot change for an OnlineBook")
        new_meta.id  # noqa: B018 - validates channel/remote
        self.meta = new_meta

    def set_toc(self, chapters: Iterable[Any] | None) -> None:
        """Install a fresh table of contents (e.g. after a remote TOC refresh)."""
        new_chapters = self._normalize_chapters(chapters)
        with self._lock:
            old_ids = [(c.chapter_id, c.title) for c in self._chapters]
            new_ids = [(c.chapter_id, c.title) for c in new_chapters]
            self._chapters = new_chapters
            if old_ids != new_ids:
                self._memory.clear()
                self._errors.clear()
                self._pending.clear()
            self._displayed_index = max(0, min(self._displayed_index, len(new_chapters) - 1))
        cache = self.cache
        if cache is not None:
            try:
                cache.put_toc(self.id, new_chapters)
            except Exception:  # noqa: BLE001 - cache is best-effort
                logger.exception("cannot cache TOC for %s", self.id)

    set_chapters = set_toc

    def chapter(self, index: int) -> OnlineChapter | None:
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return None
        if 0 <= idx < len(self._chapters):
            return self._chapters[idx]
        return None

    # -- loading placeholders ----------------------------------------------
    def _chapter_title(self, index: int) -> str:
        chapter = self.chapter(index)
        title = str(getattr(chapter, "title", "") or "").strip()
        return title or f"第 {index + 1} 章"

    def _loading_text(self, index: int) -> str:
        return f"正在加载章节《{self._chapter_title(index)}》…\n\n加载完成后会自动刷新。"

    def _error_text(self, message: str) -> str:
        return (
            f"章节加载失败：{message}\n\n"
            "请检查网络连接或稍后重试（可重新进入本章或点击重试）。"
        )

    def _coerce_body(self, result: Any) -> str:
        if isinstance(result, str):
            return result
        if isinstance(result, (bytes, bytearray)):
            return bytes(result).decode("utf-8")
        if isinstance(result, Mapping):
            for key in ("content", "body", "text", "chapter_body"):
                if key in result and result[key] is not None:
                    return self._coerce_body(result[key])
            raise ValueError("loader returned a mapping without body/content/text")
        if result is None:
            raise ValueError("loader returned no chapter content")
        return str(result)

    # -- callback helpers ---------------------------------------------------
    def add_refresh_listener(self, callback: Callable[..., Any]) -> None:
        """Register an extra callback fired when the displayed chapter is ready."""
        if not callable(callback):
            raise TypeError("refresh listener must be callable")
        with self._lock:
            if callback not in self._refresh_listeners:
                self._refresh_listeners.append(callback)

    def remove_refresh_listener(self, callback: Callable[..., Any]) -> None:
        with self._lock:
            try:
                self._refresh_listeners.remove(callback)
            except ValueError:
                pass

    def _call_refresh_callback(self, callback: Callable[..., Any], index: int) -> None:
        try:
            try:
                signature = inspect.signature(callback)
            except (TypeError, ValueError):
                callback(self, index)
                return
            params = list(signature.parameters.values())
            has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
            positional = [
                p for p in params
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            if has_varargs or len(positional) >= 2:
                callback(self, index)
            elif len(positional) == 1:
                name = positional[0].name.lower()
                if name in ("index", "idx", "i", "chapter_index"):
                    callback(index)
                elif name in ("book", "book_obj", "online_book", "b", "self"):
                    callback(self)
                else:
                    callback(self)
            else:
                callback()
        except Exception:  # noqa: BLE001 - one bad listener must not hurt loading
            logger.exception("online book refresh callback failed")

    def _emit_refresh(self, index: int) -> None:
        with self._lock:
            if index != self._displayed_index or self._closed:
                return
            listeners = list(self._refresh_listeners)
            primary = self._refresh_callback
            extra = self._loaded_callback
        for callback in listeners:
            self._call_refresh_callback(callback, index)
        if primary is not None:
            self._call_refresh_callback(primary, index)
        # ``on_chapter_loaded`` as a constructor callback is only for genuinely
        # successful loads, so it is invoked by on_chapter_loaded() instead.

    def on_chapter_loaded(self, index: int) -> None:
        """Hook fired after the displayed chapter loaded successfully.

        The default notifies refresh listeners / the injected host callback.
        Silent prefetch completions do not notify; a prefetch that completes
        after the user navigated to that chapter does notify.
        """
        self._emit_refresh(index)
        callback = self._loaded_callback
        if callback is not None and index == self._displayed_index and not self._closed:
            self._call_refresh_callback(callback, index)

    def on_chapter_failed(self, index: int, message: str) -> None:
        """Hook fired when the displayed chapter failed; default asks host to redraw."""
        self._emit_refresh(index)

    # -- scheduler glue -----------------------------------------------------
    def _submit_task(
        self,
        task: Callable[[], Any],
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> bool:
        scheduler = self.scheduler
        if scheduler is None:
            return False
        if isinstance(scheduler, Executor):
            try:
                future = scheduler.submit(task)
            except (RuntimeError, OSError):
                return False
            future.add_done_callback(
                lambda fut: on_done(
                    None if fut.cancelled() else (None if fut.exception() else fut.result()),
                    RuntimeError("cancelled") if fut.cancelled() else fut.exception(),
                )
            )
            return True
        submit = getattr(scheduler, "submit", None)
        if callable(submit):
            try:
                signature = inspect.signature(submit)
                params = [
                    p for p in signature.parameters.values()
                    if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                ]
                has_varargs = any(
                    p.kind == inspect.Parameter.VAR_POSITIONAL
                    for p in signature.parameters.values()
                )
            except (TypeError, ValueError):
                has_varargs, params = True, []
            if has_varargs or len(params) >= 2:
                try:
                    result = submit(task, on_done)
                except (RuntimeError, OSError):
                    return False
                return True if result is None else bool(result)
            try:
                future = submit(task)
            except (RuntimeError, OSError):
                return False
            add_done = getattr(future, "add_done_callback", None)
            if not callable(add_done):
                return False

            def _executor_done(fut) -> None:
                try:
                    if fut.cancelled():
                        on_done(None, RuntimeError("cancelled"))
                    else:
                        exc = fut.exception()
                        on_done(None if exc is not None else fut.result(), exc)
                except BaseException as exc:  # noqa: BLE001
                    on_done(None, exc)

            add_done(_executor_done)
            return True
        if callable(scheduler):
            try:
                result = scheduler(task, on_done)
            except (RuntimeError, OSError):
                return False
            return True if result is None else bool(result)
        return False

    def fetch_chapter(self, index: int) -> str:
        """Fetch one chapter synchronously.  Runs on a worker thread only.

        Subclasses (or channel adapters) may override this method, or inject a
        ``loader`` callable.  A two-argument loader is called as
        ``loader(book, chapter)``; single-argument loaders receive the index,
        chapter id or ``OnlineChapter`` according to their parameter name.
        """
        index = int(index)
        chapter = self.chapter(index)
        if chapter is None:
            raise ValueError(f"chapter index out of range: {index}")
        loader = self.loader
        if loader is None:
            raise RuntimeError("未配置章节加载器")
        try:
            signature = inspect.signature(loader)
        except (TypeError, ValueError):
            return loader(self, chapter)
        params = list(signature.parameters.values())
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        positional = [
            p for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if has_varargs or len(positional) >= 2:
            return loader(self, chapter)
        if not positional:
            return loader()
        name = positional[0].name.lower()
        if name in ("book", "book_obj", "online_book", "b"):
            return loader(self)
        if name in ("index", "idx", "i", "chapter_index", "num", "number"):
            return loader(index)
        if name in ("chapter_id", "cid", "id", "chapterid"):
            return loader(chapter.chapter_id)
        return loader(chapter)

    def _start_load(self, index: int, *, silent: bool = False) -> bool:
        with self._lock:
            if self._closed:
                return False
            if index < 0 or index >= len(self._chapters):
                return False
            if index in self._memory or index in self._pending:
                return False
            self._next_token += 1
            token = self._next_token
            self._pending[index] = token

        def task() -> Any:
            return self.fetch_chapter(index)

        completed = threading.Event()

        def done(result: Any = None, error: BaseException | None = None) -> None:
            if completed.is_set():
                return
            completed.set()
            self._finish_load(index, token, result, error, silent)

        submitted = False
        try:
            submitted = self._submit_task(task, done)
        except Exception as exc:  # noqa: BLE001 - a broken scheduler is isolated
            logger.exception("cannot schedule chapter load")
            error = exc
            submitted = False
        else:
            error = None
        if not submitted:
            with self._lock:
                if self._pending.get(index) == token:
                    self._pending.pop(index, None)
            if not self._closed and not silent:
                message = (
                    f"{type(error).__name__}: {error}"
                    if error is not None
                    else "后台加载器不可用"
                )
                with self._lock:
                    self._errors[index] = message
                    displayed = index == self._displayed_index
                if displayed:
                    try:
                        self.on_chapter_failed(index, message)
                    except Exception:  # noqa: BLE001
                        logger.exception("on_chapter_failed raised")
        return submitted

    def _finish_load(
        self,
        index: int,
        token: int,
        result: Any,
        error: BaseException | None,
        silent: bool,
    ) -> None:
        text: str | None = None
        if error is None:
            try:
                text = self._coerce_body(result)
            except Exception as exc:  # noqa: BLE001 - bad payload is a load failure
                error = exc
        with self._lock:
            if self._closed or self._pending.get(index) != token:
                return
            self._pending.pop(index, None)
            if error is not None:
                text = None
                message = (
                    f"{type(error).__name__}: {error}"
                    if str(error)
                    else type(error).__name__
                )
                displayed = index == self._displayed_index
                if silent and not displayed:
                    return
                self._errors[index] = message
                chapter_id = ""
            else:
                assert text is not None
                self._errors.pop(index, None)
                self._memory[index] = text
                self._memory.move_to_end(index)
                while len(self._memory) > self._max_memory_chapters:
                    self._memory.popitem(last=False)
                chapter = self.chapter(index)
                chapter_id = str(getattr(chapter, "chapter_id", index))
                message = ""
                displayed = index == self._displayed_index
                book_id = self.id
        if text is None:
            if displayed:
                try:
                    self.on_chapter_failed(index, message)
                except Exception:  # noqa: BLE001
                    logger.exception("on_chapter_failed raised")
            return

        cache = self.cache
        if cache is not None:
            try:
                cache.put_chapter(book_id, chapter_id, text)
            except Exception:  # noqa: BLE001 - cache failure must not lose fetched text
                logger.exception("cannot cache chapter %s/%s", book_id, chapter_id)

        if displayed:
            try:
                self.on_chapter_loaded(index)
            except Exception:  # noqa: BLE001
                logger.exception("on_chapter_loaded raised")
            self._prefetch(index + 1)

    def _prefetch(self, index: int) -> None:
        with self._lock:
            if self._closed or index < 0 or index >= len(self._chapters):
                return
            if index in self._memory or index in self._pending or index in self._errors:
                return
        cache = self.cache
        if cache is not None:
            chapter = self.chapter(index)
            if chapter is not None:
                try:
                    cached = cache.get_chapter(self.id, str(chapter.chapter_id))
                except Exception:  # noqa: BLE001
                    cached = None
                if cached is not None:
                    with self._lock:
                        self._memory[index] = cached
                        self._memory.move_to_end(index)
                        self._errors.pop(index, None)
                        while len(self._memory) > self._max_memory_chapters:
                            self._memory.popitem(last=False)
                    return
        self._start_load(index, silent=True)

    def is_loading(self, index: int | None = None) -> bool:
        with self._lock:
            if index is None:
                return bool(self._pending)
            try:
                return int(index) in self._pending
            except (TypeError, ValueError):
                return False

    def pending_indices(self) -> list[int]:
        with self._lock:
            return sorted(self._pending)

    def cached_body(self, index: int) -> str | None:
        """In-memory cached body, if present (``None`` otherwise)."""
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return None
        with self._lock:
            return self._memory.get(idx)

    # -- ReaderView-facing API ---------------------------------------------
    def chapter_body(self, index: int) -> str:
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return "章节不存在。"
        with self._lock:
            if self._closed:
                return "本书已关闭，无法加载章节。"
            count = len(self._chapters)
            if count == 0:
                return "暂无可阅读章节，请等待目录加载或重试。"
            if idx < 0 or idx >= count:
                return f"章节不存在（索引 {idx}）。"
            self._displayed_index = idx

        # 1. Memory cache.
        with self._lock:
            memory = self._memory.get(idx)
            if memory is not None:
                self._memory.move_to_end(idx)
        if memory is not None:
            self._prefetch(idx + 1)
            return memory

        # 2. Disk cache (thread-safe store; still never touches the network).
        cache = self.cache
        if cache is not None:
            chapter = self.chapter(idx)
            if chapter is not None:
                try:
                    cached = cache.get_chapter(self.id, str(chapter.chapter_id))
                except Exception:  # noqa: BLE001 - corrupt cache behaves like a miss
                    cached = None
                if cached is not None:
                    with self._lock:
                        self._memory[idx] = cached
                        self._memory.move_to_end(idx)
                        self._errors.pop(idx, None)
                        while len(self._memory) > self._max_memory_chapters:
                            self._memory.popitem(last=False)
                    self._prefetch(idx + 1)
                    return cached

        # 3. Known failure: show the error without looping a refetch.
        with self._lock:
            error = self._errors.get(idx)
            pending = idx in self._pending
        if error is not None:
            return self._error_text(error)
        if pending:
            return self._loading_text(idx)

        # 4. Cache miss: return a placeholder first, load in the background.
        loading = self._loading_text(idx)
        self._start_load(idx, silent=False)
        return loading

    def retry_chapter(self, index: int) -> str:
        """Clear a recorded failure for *index* and start loading it again."""
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return "章节不存在。"
        with self._lock:
            self._errors.pop(idx, None)
            if idx >= 0:
                self._displayed_index = idx
        return self.chapter_body(idx)

    def cancel_pending(self) -> None:
        """Invalidate in-flight/queued loads for this book without closing it.

        Used when the owning plugin is disabled or unloaded: any late worker
        result sees its token is no longer pending and is dropped without
        calling back into the host.  Already cached chapters stay readable.
        """
        with self._lock:
            self._pending.clear()
            self._next_token += 1

    def close(self) -> None:
        """Permanently stop this book; late results are ignored."""
        with self._lock:
            self._closed = True
            self._pending.clear()
            self._next_token += 1
            scheduler = self.scheduler if self._scheduler_owned else None
        if scheduler is not None:
            try:
                scheduler.shutdown()
            except Exception:  # noqa: BLE001
                logger.exception("cannot shut down online book scheduler")

    # -- BookBase interface --------------------------------------------------
    def describe(self) -> str:
        author = f"{self.author} · " if self.author else ""
        return f"{author}在线书籍 · 共 {self.chapter_count} 章"

    def split_summary(self) -> str:
        return f"在线章节：{self.chapter_count} 章 · {self.title}"

    def to_record(self) -> dict:
        record = self.meta.to_dict()
        record["id"] = self.id
        return record

    def save_progress(self, position: Any) -> bool:
        """Persist chapter/offset (plus timestamp and reading history)."""
        store = self.store
        if store is None:
            return False
        try:
            if isinstance(position, Mapping):
                chapter = position.get("chapter", position.get("index", 0))
                offset = position.get("offset", 0)
            elif isinstance(position, (tuple, list)) and len(position) >= 2:
                chapter, offset = position[0], position[1]
            else:
                chapter = getattr(position, "index", getattr(position, "chapter", 0))
                offset = getattr(position, "offset", 0)
            chapter = max(0, int(chapter))
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            return False
        timestamp = time.time()
        ok = True
        try:
            try:
                result = store.save_progress(self.id, chapter, offset, timestamp=timestamp)
            except TypeError:
                # Minimal duck-typed stores may only accept the three
                # positional arguments; timestamps are optional there.
                result = store.save_progress(self.id, chapter, offset)
            ok = bool(result) if result is not None else True
        except Exception:  # noqa: BLE001 - persistence failure must not break reading
            logger.exception("cannot save online progress for %s", self.id)
            ok = False
        try:
            try:
                rec = store.record_history(self.meta, chapter, offset, timestamp=timestamp)
            except TypeError:
                rec = store.record_history(self.meta, chapter, offset)
            ok = (bool(rec) if rec is not None else True) and ok
        except Exception:  # noqa: BLE001
            logger.exception("cannot record online history for %s", self.id)
            ok = False
        return ok

    def get_progress(self) -> dict | None:
        store = self.store
        if store is None:
            return None
        try:
            return store.get_progress(self.id)
        except Exception:  # noqa: BLE001
            logger.exception("cannot read online progress for %s", self.id)
            return None
