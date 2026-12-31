"""Bundled online-books plugin: entry registration and load scheduling.

The plugin is deliberately thin: persistence lives in :mod:`.storage`, the
reader-facing model in :mod:`.models`.  Its responsibilities are:

* create the plugin-private ``OnlineShelfStore`` and ``ChapterCacheStore``
  under ``ctx.get_data_dir()``;
* register the ``online_books_open`` UI entry (label ``在线书架 / 搜索``);
* own the background :class:`ChapterLoadScheduler` shared by all books it
  creates, and stop it (suppressing every host callback) on disable/unload;
* route "displayed chapter is ready" notifications to ``ctx.refresh_book``.

Pure Python, no Qt imports.  The host is responsible for marshalling
``refresh_book`` onto the GUI thread; the bundled ``MiniWindow`` does so.
"""

from __future__ import annotations

import logging
import threading
import weakref
from importlib import import_module
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from minireader.plugins.base import PluginBase, PluginContext

from .channels import ChannelError, ChannelManager
from .models import (
    ChapterLoadScheduler,
    OnlineBook,
    OnlineBookMeta,
    OnlineChapter,
    make_online_book_id,
    parse_online_book_id,
)
from .storage import ChapterCacheStore, OnlineShelfStore

logger = logging.getLogger(__name__)

PLUGIN_ID = "online_books"
ENTRY_ID = "online_books_open"
ENTRY_LABEL = "在线书架 / 搜索"
ENTRY_TOOLTIP = "打开在线书架与搜索"
READY_MESSAGE = "在线书架 / 搜索已就绪。"
UI_UNAVAILABLE_MESSAGE = "在线书架界面尚未就绪，请在带界面的宿主中打开。"


class OnlineBooksPlugin(PluginBase):
    """Plugin entry for the online electronic books provider."""

    def __init__(self) -> None:
        super().__init__()
        self._data_dir: Path | None = None
        self.data_dir: Path | None = None
        self.shelf_store: OnlineShelfStore | None = None
        self.cache_store: ChapterCacheStore | None = None
        # Convenient aliases used by newer UI/adapters.
        self.shelf: OnlineShelfStore | None = None
        self.store: OnlineShelfStore | None = None
        self.cache: ChapterCacheStore | None = None
        self.scheduler: ChapterLoadScheduler | None = None
        # Constructed lazily: loading/enabling the plugin must not import the
        # Legado parsing stack or read the saved source collection.
        self._channel_manager: ChannelManager | None = None
        self._manager_lock = threading.RLock()
        self._unloaded = False
        self._active = False
        self._entry_registered = False
        self._books: weakref.WeakSet = weakref.WeakSet()
        self._fallback_books: list[Any] = []
        #: Reserved hook for the future shelf/search panel (task 5).  When set
        #: to a callable it is invoked instead of the placeholder message.
        self.open_panel_hook: Callable[..., Any] | None = None
        #: Single non-modal online-books dialog.  It is created lazily on the
        #: GUI thread; repeated entry clicks raise the existing dialog instead
        #: of opening a second one.
        self._dialog: Any | None = None
        #: Lazily created QtBlockRenderer for inline text/image online chapters.
        self._block_renderer: Any | None = None

    # -- lazy channel subsystem ---------------------------------------------
    @property
    def channel_manager(self) -> ChannelManager | None:
        """Return the channel manager, creating it on first real use."""
        manager = self._channel_manager
        if manager is not None or self._unloaded or self._data_dir is None:
            return manager
        return self._ensure_channel_manager()

    @channel_manager.setter
    def channel_manager(self, manager: ChannelManager | None) -> None:
        self._channel_manager = manager

    @property
    def channels(self) -> ChannelManager | None:
        """Compatibility alias for :attr:`channel_manager`."""
        return self.channel_manager

    @channels.setter
    def channels(self, manager: ChannelManager | None) -> None:
        self._channel_manager = manager

    @property
    def legado_store(self) -> Any:
        """Compatibility alias for the Legado source store."""
        store = self._require_channel_manager().legado_store
        # Reading this attribute is itself a source-store access.  Eagerly
        # materialise the saved collection here so callers that inspect the
        # returned store (or tests that replace it) see the loaded state they
        # had before startup became lazy; no read occurs during plugin enable.
        ensure_loaded = getattr(store, "_ensure_loaded", None)
        if callable(ensure_loaded):
            ensure_loaded()
        return store

    # -- lifecycle ----------------------------------------------------------
    def on_load(self, ctx: PluginContext) -> None:
        super().on_load(ctx)
        self._unloaded = False
        data_dir = Path(ctx.get_data_dir())
        self._data_dir = data_dir
        self.data_dir = data_dir
        self.shelf_store = OnlineShelfStore(data_dir)
        self.shelf = self.shelf_store
        self.store = self.shelf_store
        self.cache_store = ChapterCacheStore(data_dir / "cache")
        self.cache = self.cache_store
        self.scheduler = ChapterLoadScheduler(
            max_workers=2, thread_name_prefix="minireader-online-books"
        )
        ctx.register_entry(ENTRY_ID, ENTRY_LABEL, ENTRY_TOOLTIP, self._open_entry)
        ctx.on_theme_changed(self._on_theme_changed)
        self._entry_registered = True

    def on_enable(self) -> None:
        # A fresh scheduler is needed after a disable/enable cycle.  Entries
        # declared in on_load are republished automatically by the manager.
        if self.scheduler is None or getattr(self.scheduler, "closed", False):
            self.scheduler = ChapterLoadScheduler(
                max_workers=2, thread_name_prefix="minireader-online-books"
            )
        self._active = True

    def on_disable(self) -> None:
        self._shutdown_resources()
        self._close_dialog()

    def on_unload(self) -> None:
        self._shutdown_resources()
        self._close_dialog()
        with self._manager_lock:
            manager = self._channel_manager
            self._channel_manager = None
            self._block_renderer = None
            self._unloaded = True
        if manager is not None:
            try:
                manager.close()
            except Exception:  # noqa: BLE001
                logger.exception("cannot close online channels manager")
        ctx = self.context
        if ctx is not None:
            try:
                ctx.unregister_entries()
            except Exception:  # noqa: BLE001 - unloading must not raise
                logger.exception("cannot unregister online_books entries")

    def _shutdown_resources(self) -> None:
        # Stop new host callbacks first, then invalidate in-flight book work.
        self._active = False
        scheduler = self.scheduler
        for book in list(self._books) + list(self._fallback_books):
            try:
                cancel = getattr(book, "cancel_pending", None)
                if callable(cancel):
                    cancel()
            except Exception:  # noqa: BLE001
                logger.exception("cannot cancel pending online book loads")
        if scheduler is not None:
            try:
                scheduler.shutdown()
            except Exception:  # noqa: BLE001
                logger.exception("cannot shut down online books scheduler")

    # -- online channels ------------------------------------------------------
    def _ensure_channel_manager(self) -> ChannelManager | None:
        """Create the channel manager lazily under the plugin data dir.

        ``channels_state.json`` / ``user_channels/`` live directly in the
        plugin data directory and the chapter cache is the plugin's own
        ``cache/`` store, so nothing touches the host settings/state files.
        """
        with self._manager_lock:
            if self._channel_manager is not None:
                return self._channel_manager
            if self._unloaded:
                return None
            data_dir = self._data_dir
            if data_dir is None or self.cache_store is None or self.shelf_store is None:
                return None
            try:
                manager = ChannelManager(
                    data_dir,
                    cache=self.cache_store,
                    shelf_store=self.shelf_store,
                    load_builtins=True,
                )
                # User channel modules are strictly isolated: failures leave an
                # error record and never prevent the plugin from loading.
                try:
                    manager.load_user_channels()
                except Exception:  # noqa: BLE001
                    logger.exception("cannot scan user channels")
                self._channel_manager = manager
                return manager
            except Exception:  # noqa: BLE001 - optional subsystem must not kill plugin
                logger.exception("cannot initialise online channels manager")
                ctx = self.context
                if ctx is not None:
                    try:
                        ctx.show_message("在线电子书", "在线书源初始化失败，请查看日志。", "error")
                    except Exception:  # noqa: BLE001
                        pass
                return None

    def _require_channel_manager(self) -> ChannelManager:
        manager = self.channel_manager
        if manager is None:
            manager = self._ensure_channel_manager()
        if manager is None:
            raise ChannelError("在线书源管理器不可用", "channel_error", "")
        return manager

    def search_books(
        self,
        query: str,
        *,
        by: str = "title",
        page: int = 1,
        channel_ids: Iterable[str] | None = None,
        channel_id: str | None = None,
        use_cache: bool = True,
    ) -> list[OnlineBookMeta]:
        """Search all enabled channels (or the explicitly requested channels)."""
        return self._require_channel_manager().search(
            query,
            by=by,
            page=page,
            channel_ids=channel_ids,
            channel_id=channel_id,
            use_cache=use_cache,
        )

    search_online = search_books
    search = search_books

    def get_book_detail(self, channel_id: str, remote_id: str) -> OnlineBookMeta:
        """Fetch one book's metadata through its channel."""
        return self._require_channel_manager().get_book_detail(channel_id, remote_id)

    def fetch_chapters(
        self, channel_id: str, remote_id: str, *, use_cache: bool = True
    ) -> list[OnlineChapter]:
        return self._require_channel_manager().get_chapters(
            channel_id, remote_id, use_cache=use_cache
        )

    def fetch_chapter_content(
        self, channel_id: str, remote_id: str, chapter_id: str, *, use_cache: bool = True
    ) -> str:
        return self._require_channel_manager().get_chapter_content(
            channel_id, remote_id, chapter_id, use_cache=use_cache
        )

    def get_block_renderer(self) -> Any | None:
        """Lazily build the QtBlockRenderer sharing the plugin's cache and HTTP client."""
        if self._block_renderer is not None:
            return self._block_renderer
        if self._unloaded or self.cache_store is None:
            return None
        from .image_cache import ImageCacheStore
        from .ui.block_renderer import QtBlockRenderer

        image_cache = ImageCacheStore(self.cache_store.cache_dir)

        def _shared_http_client() -> Any:
            manager = self._channel_manager
            if manager is None:
                manager = self._ensure_channel_manager()
            return getattr(manager, "http_client", None) if manager is not None else None

        self._block_renderer = QtBlockRenderer(
            image_cache=image_cache,
            http_client_provider=_shared_http_client,
        )
        return self._block_renderer

    def _load_chapter_content(self, book: OnlineBook, chapter: OnlineChapter) -> str:
        """Default chapter loader: fetch through the channel manager/cache."""
        manager = self._require_channel_manager()
        return manager.get_chapter_content(
            book.meta.channel_id, book.meta.remote_id, chapter.chapter_id
        )

    # -- Legado custom sources ------------------------------------------------
    def import_legado_text(
        self,
        json_text: str,
        *,
        default_enabled: bool = False,
        preserve_enabled: bool = False,
    ) -> dict[str, int]:
        store = self._require_channel_manager().legado_store
        return store.import_from_text(
            json_text,
            default_enabled=default_enabled,
            preserve_enabled=preserve_enabled,
        )

    def import_legado_file(
        self,
        path: str | Path,
        *,
        default_enabled: bool = False,
        preserve_enabled: bool = False,
    ) -> dict[str, int]:
        store = self._require_channel_manager().legado_store
        return store.import_from_file(
            path,
            default_enabled=default_enabled,
            preserve_enabled=preserve_enabled,
        )

    def import_legado_url(
        self,
        url: str,
        *,
        default_enabled: bool = False,
        preserve_enabled: bool = False,
    ) -> dict[str, int]:
        manager = self._require_channel_manager()
        return manager.legado_store.import_from_url(
            url,
            manager.http_client,
            default_enabled=default_enabled,
            preserve_enabled=preserve_enabled,
        )

    def list_legado_sources(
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
    ) -> list[Any]:
        store = self._require_channel_manager().legado_store
        return store.query_sources(
            keyword=keyword,
            group=group,
            enabled_only=enabled_only,
            runnable_only=runnable_only,
            pure_only=pure_only,
            error_only=error_only,
            offset=offset,
            limit=limit,
        )

    def get_legado_source(self, source_id: str) -> Any:
        return self._require_channel_manager().legado_store.get_source(source_id)

    def legado_source_groups(self) -> list[str]:
        return self._require_channel_manager().legado_store.groups()

    def legado_stats(self) -> dict[str, int]:
        return self._require_channel_manager().legado_store.stats()

    def set_legado_source_enabled(self, source_id: str, enabled: bool) -> bool:
        store = self._require_channel_manager().legado_store
        return store.set_enabled(source_id, bool(enabled))

    def batch_set_legado_enabled(self, source_ids: Iterable[str], enabled: bool) -> dict[str, Any]:
        store = self._require_channel_manager().legado_store
        return store.batch_set_enabled(list(source_ids), bool(enabled))

    def remove_legado_sources(self, source_ids: Iterable[str]) -> int:
        store = self._require_channel_manager().legado_store
        return store.remove_sources(list(source_ids))

    def clear_legado_sources(self) -> int:
        return self._require_channel_manager().legado_store.clear_all()

    def move_legado_sources_top(self, source_ids: Iterable[str]) -> int:
        store = self._require_channel_manager().legado_store
        return store.move_sources_top(list(source_ids))

    def move_legado_sources_bottom(self, source_ids: Iterable[str]) -> int:
        store = self._require_channel_manager().legado_store
        return store.move_sources_bottom(list(source_ids))

    def set_legado_sources_group(self, source_ids: Iterable[str], group: str) -> int:
        store = self._require_channel_manager().legado_store
        return store.set_group(list(source_ids), group)

    def export_legado_sources_json(self, source_ids: Iterable[str]) -> str:
        store = self._require_channel_manager().legado_store
        return store.export_sources_json(list(source_ids))

    def batch_test_legado_sources(
        self,
        source_ids: Iterable[str],
        *,
        keyword: str = "",
        max_workers: int = 8,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: Any = None,
    ) -> dict[str, Any]:
        manager = self._require_channel_manager()
        adapter = manager.get_adapter("legado")
        tester = getattr(adapter, "batch_test_sources", None)
        if not callable(tester):
            raise ChannelError("Legado 渠道当前不可用", "channel_error", "legado")
        return tester(
            list(source_ids),
            keyword=keyword,
            max_workers=max_workers,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )

    def test_legado_source(self, source_id: str, keyword: str = "测试") -> dict[str, Any]:
        manager = self._require_channel_manager()
        adapter = manager.get_adapter("legado")
        tester = getattr(adapter, "test_source", None)
        if not callable(tester):
            raise ChannelError("Legado 渠道当前不可用", "channel_error", "legado")
        return tester(source_id, keyword=keyword)

    def _legado_adapter(self) -> Any:
        adapter = self._require_channel_manager().get_adapter("legado")
        if adapter is None:
            raise ChannelError("Legado 渠道当前不可用", "channel_error", "legado")
        return adapter

    # -- Legado discovery / login session proxies -----------------------------
    def list_legado_explore_sources(self) -> list[Any]:
        return list(self._legado_adapter().list_explore_sources())

    def get_legado_explore_categories(self, source_id: str) -> list[dict[str, Any]]:
        return self._legado_adapter().list_explore_categories(source_id)

    def explore_legado_source(
        self, source_id: str, category_url: str, *, page: int = 1
    ) -> list[Any]:
        return self._legado_adapter().explore_source(source_id, category_url, page=page)

    def get_legado_source_cookies(self, source_id: str, url: str = "") -> str:
        return self._legado_adapter().get_source_cookies(source_id, url)

    def set_legado_source_cookies(
        self, source_id: str, url: str, raw_cookie_header: str
    ) -> None:
        self._legado_adapter().set_source_cookies(source_id, url, raw_cookie_header)

    def clear_legado_source_session(self, source_id: str) -> None:
        self._legado_adapter().clear_source_session(source_id)

    def get_legado_login_ui(self, source_id: str) -> list[dict[str, Any]]:
        return self._legado_adapter().get_source_login_ui(source_id)

    def run_legado_login_action(
        self,
        source_id: str,
        action: str,
        form_values: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._legado_adapter().run_source_login_action(
            source_id, action, form_values
        )

    def _saved_progress(self, book_id: str) -> tuple[int, int] | None:
        """Return the persisted (chapter, offset) or None when absent."""
        store = self.shelf_store
        if store is None:
            return None
        try:
            saved = store.get_progress(book_id)
            if saved is None:
                return None
            if isinstance(saved, Mapping):
                chapter = saved.get("chapter", saved.get("index", 0))
                offset = saved.get("offset", 0)
            else:
                chapter = getattr(saved, "chapter", getattr(saved, "index", 0))
                offset = getattr(saved, "offset", 0)
            return max(0, int(chapter)), max(0, int(offset))
        except Exception:  # noqa: BLE001 - progress is best-effort
            logger.exception("cannot read saved progress for %s", book_id)
            return None

    def _saved_position(self, book_id: str) -> tuple[int, int]:
        saved = self._saved_progress(book_id)
        return saved if saved is not None else (0, 0)

    def open_online_book(
        self,
        channel_or_meta: str | OnlineBookMeta | Mapping[str, Any],
        remote_id: str | None = None,
        *,
        chapter_index: int | None = None,
        chapter: int | None = None,
        offset: int | None = None,
        restore_progress: bool = True,
    ) -> OnlineBook:
        """Fetch metadata/TOC, create the OnlineBook and hand it to the host.

        Saved progress is restored when available.  The host's
        ``ctx.open_book(book)`` is always used; for the bundled MiniWindow a
        guarded follow-up ``set_book(book, chapter=..., offset=...)`` applies
        the saved position because the host open hook only forwards the book.
        """
        book = self.prepare_online_book(
            channel_or_meta,
            remote_id,
            chapter_index=chapter_index,
            chapter=chapter,
            offset=offset,
            restore_progress=restore_progress,
        )
        return self.deliver_online_book(book)

    def prepare_online_book(
        self,
        channel_or_meta: str | OnlineBookMeta | Mapping[str, Any],
        remote_id: str | None = None,
        *,
        chapter_index: int | None = None,
        chapter: int | None = None,
        offset: int | None = None,
        restore_progress: bool = True,
    ) -> OnlineBook:
        """Network/IO half of :meth:`open_online_book`, safe off the GUI thread.

        It resolves metadata and the table of contents, builds the
        :class:`OnlineBook`, records reading history, and stores the desired
        start position on ``book.initial_chapter`` / ``book.initial_offset``.
        It deliberately never touches ``ctx`` or any Qt widget: callers such as
        the online-books dialog run this in a worker and invoke
        :meth:`deliver_online_book` back on the GUI thread.
        """
        meta_obj: OnlineBookMeta | None
        cid = ""
        rid = ""
        if isinstance(channel_or_meta, OnlineBookMeta):
            meta_obj = channel_or_meta
            cid, rid = meta_obj.channel_id, meta_obj.remote_id
        elif (
            not isinstance(channel_or_meta, (str, bytes, Mapping))
            and hasattr(channel_or_meta, "channel_id")
            and hasattr(channel_or_meta, "remote_id")
        ):
            # The UI imports its own copy of OnlineBookMeta from the normal
            # package path while this plugin runs from the manager's isolated
            # module.  Accept the duck-typed twin instead of falling through
            # to the string branch below.
            meta_obj = OnlineBookMeta.from_dict(channel_or_meta)
            cid, rid = meta_obj.channel_id, meta_obj.remote_id
        elif isinstance(channel_or_meta, Mapping):
            try:
                meta_obj = OnlineBookMeta.from_dict(channel_or_meta)
            except Exception as exc:  # noqa: BLE001
                raise ChannelError(f"书籍元数据不合法：{exc}", "invalid_argument", "") from exc
            cid, rid = meta_obj.channel_id, meta_obj.remote_id
        else:
            meta_obj = None
            first = str(channel_or_meta or "").strip()
            if remote_id is None:
                parsed = parse_online_book_id(first)
                if parsed is None:
                    raise ChannelError("缺少渠道 ID 与远程书籍 ID", "invalid_argument", "")
                cid, rid = parsed
            else:
                cid, rid = first, str(remote_id).strip()
        if not cid or not rid:
            raise ChannelError("缺少渠道 ID 与远程书籍 ID", "invalid_argument", cid)
        manager = self._require_channel_manager()
        detail = manager.get_book_detail(cid, rid)
        if meta_obj is None:
            meta_obj = detail
        else:
            # Search results often only carry title/author; fill the rest.
            data = meta_obj.to_dict()
            for key, value in detail.to_dict().items():
                if data.get(key) in (None, "", (), [], {}):
                    data[key] = value
            meta_obj = OnlineBookMeta.from_dict(data)
        chapters = manager.get_chapters(cid, rid)
        book_id = meta_obj.id
        saved = self._saved_progress(book_id) if restore_progress else None
        if saved is not None:
            # Saved progress wins over the initial chapter (task contract).
            start_chapter, start_offset = saved
        else:
            requested = chapter_index if chapter_index is not None else chapter
            start_chapter = max(0, int(requested)) if requested is not None else 0
            start_offset = max(0, int(offset)) if offset is not None else 0
        if chapters:
            start_chapter = min(start_chapter, len(chapters) - 1)
        else:
            start_chapter = 0
            start_offset = 0
        book = self.create_book(meta_obj, chapters, loader=self._load_chapter_content)
        # Record reading history even before the host accepts the book.
        try:
            shelf = self.shelf_store
            if shelf is not None:
                shelf.record_history(meta_obj, start_chapter, start_offset)
        except Exception:  # noqa: BLE001 - history is best-effort
            logger.exception("cannot record reading history for %s", book_id)
        # Advertise the desired start to hosted/duck-typed windows as well.
        try:
            book.initial_chapter = start_chapter
            book.initial_offset = start_offset
        except Exception:  # noqa: BLE001
            pass
        return book

    def deliver_online_book(self, book: OnlineBook) -> OnlineBook:
        """Hand a prepared book to the host (GUI thread); never raises.

        Opens the book through ``ctx.open_book(book)`` and, when the desired
        start position is non-zero, applies it through the hosted window's
        ``set_book(book, chapter=..., offset=...)`` if that window accepted the
        book object.  Host errors are reported through ``ctx.show_message`` and
        contained, matching :meth:`open_online_book`'s historical contract.
        """
        try:
            start_chapter = max(0, int(getattr(book, "initial_chapter", 0) or 0))
            start_offset = max(0, int(getattr(book, "initial_offset", 0) or 0))
        except (TypeError, ValueError):
            start_chapter, start_offset = 0, 0
        ctx = self.context
        if ctx is None:
            return book
        try:
            ctx.open_book(book)
        except Exception as exc:  # noqa: BLE001 - host errors stay contained
            logger.exception("host open_book failed for %s", book.id)
            try:
                ctx.show_message("在线电子书", f"打开书籍失败：{exc}", "error")
            except Exception:  # noqa: BLE001
                pass
            return book
        if start_chapter or start_offset:
            try:
                host = ctx.host_window()
                if host is not None and getattr(host, "book", None) is book:
                    set_book = getattr(host, "set_book", None)
                    current_chapter = getattr(host, "chapter_index", None)
                    if callable(set_book) and (
                        current_chapter is None
                        or int(current_chapter) != start_chapter
                        or start_offset > 0
                    ):
                        set_book(book, chapter=start_chapter, offset=start_offset)
            except Exception as exc:  # noqa: BLE001
                logger.exception("cannot restore saved reading position for %s", book.id)
                try:
                    ctx.show_message("在线电子书", f"恢复阅读进度失败：{exc}", "error")
                except Exception:  # noqa: BLE001
                    pass
        return book

    open_book = open_online_book
    open_from_meta = open_online_book

    def open_from_shelf(self, book_id: str, **kwargs: Any) -> OnlineBook:
        """Open a book previously stored in the online shelf/history by id."""
        parsed = parse_online_book_id(str(book_id or ""))
        if parsed is None:
            raise ChannelError("在线书籍 ID 不合法", "invalid_argument", "")
        manager = self._require_channel_manager()
        record = manager.get_channel(parsed[0])
        if record is None:
            raise ChannelError(f"未知渠道：{parsed[0]}", "channel_not_found", parsed[0])
        meta = OnlineBookMeta(
            channel_id=parsed[0], remote_id=parsed[1], title=""
        )
        return self.open_online_book(meta, **kwargs)

    open_shelf_book = open_from_shelf

    # -- shelf / history helpers -------------------------------------------
    def add_to_shelf(self, book: OnlineBookMeta | Mapping[str, Any] | Any, *, added_at: float | None = None) -> bool:
        store = self.shelf_store
        if store is None:
            return False
        try:
            return bool(store.add_to_shelf(book, added_at=added_at))
        except Exception:  # noqa: BLE001
            logger.exception("cannot add online book to shelf")
            return False

    def remove_from_shelf(self, book_id: str) -> bool:
        store = self.shelf_store
        if store is None:
            return False
        try:
            return bool(store.remove_from_shelf(str(book_id or "")))
        except Exception:  # noqa: BLE001
            logger.exception("cannot remove online book from shelf")
            return False

    def list_shelf(self) -> list[OnlineBookMeta]:
        store = self.shelf_store
        return store.list_shelf() if store is not None else []

    def list_history(self, limit: int | None = None) -> list[OnlineBookMeta]:
        store = self.shelf_store
        return store.list_history(limit) if store is not None else []

    def get_status(self) -> dict:
        status = super().get_status()
        scheduler = self.scheduler
        shelf = self.shelf_store
        try:
            shelf_count = len(shelf.list_shelf()) if shelf is not None else 0
        except Exception:  # noqa: BLE001
            shelf_count = 0
        status.update(
            {
                "active": bool(self._active),
                "books": len(self._books) + len(self._fallback_books),
                "shelf_count": shelf_count,
                "pending_loads": getattr(scheduler, "pending", 0) if scheduler else 0,
                "channels": len(self._channel_manager) if self._channel_manager is not None else 0,
            }
        )
        return status

    # -- entries ------------------------------------------------------------
    def _open_entry(self, *_args: Any) -> None:
        if not self._active:
            return
        hook = self.open_panel_hook
        if not callable(hook):
            hook = getattr(self, "open_panel", None)
        ctx = self.context
        if callable(hook):
            try:
                hook()
                return
            except Exception as exc:  # noqa: BLE001 - isolate the reserved hook
                logger.exception("online_books open_panel_hook failed")
                if ctx is not None:
                    ctx.show_message("在线电子书", f"打开面板失败：{exc}", "error")
                return
        host: Any = None
        is_widget = False
        if ctx is not None:
            try:
                host = ctx.host_window()
                checker = getattr(host, "isWidgetType", None)
                is_widget = callable(checker) and bool(checker())
            except Exception:  # noqa: BLE001 - fall back to the placeholder message
                logger.exception("cannot query host window for online_books")
                host = None
                is_widget = False
        if is_widget:
            # Qt is imported only here, on demand, and only in the UI layer;
            # the plugin package itself stays importable without any binding.
            try:
                ui_module = import_module(
                    "minireader.plugins.builtin.online_books.ui.online_books_dialog"
                )
                dialog_cls = getattr(ui_module, "OnlineBooksDialog")
                dialog = self._dialog
                reused = False
                if dialog is not None:
                    try:
                        if not getattr(dialog, "_closed", False):
                            dialog.apply_theme()
                            dialog.show()
                            dialog.raise_()
                            dialog.activateWindow()
                            reused = True
                        else:
                            self._dialog = None
                    except RuntimeError:
                        self._dialog = None
                if not reused:
                    dialog = dialog_cls(self, parent=host)
                    self._dialog = dialog
                    dialog.show()
                    dialog.raise_()
                    dialog.activateWindow()
            except Exception as exc:  # noqa: BLE001 - never let the entry crash the host
                logger.exception("cannot open online books dialog")
                self._dialog = None
                try:
                    ctx.show_message("在线电子书", f"打开在线书架界面失败：{exc}", "error")
                except Exception:  # noqa: BLE001
                    pass
                return
            try:
                ctx.show_message("在线电子书", READY_MESSAGE, "info")
            except Exception:  # noqa: BLE001
                logger.exception("cannot show online books ready message")
            return
        if ctx is not None:
            ctx.show_message("在线电子书", UI_UNAVAILABLE_MESSAGE, "info")

    # -- dialog lifecycle ---------------------------------------------------
    def _on_theme_changed(self, _theme: str = "") -> None:
        """Apply a host theme change to the live dialog, if one exists."""
        dialog = self._dialog
        if dialog is None:
            return
        try:
            dialog.apply_theme()
        except RuntimeError:
            self._dialog = None
        except Exception:  # noqa: BLE001 - a theme refresh must not break the host
            logger.exception("cannot apply theme to online books dialog")

    def _on_dialog_closed(self, dialog: Any) -> None:
        """Called by the dialog from its close event; forget only that dialog."""
        if self._dialog is dialog:
            self._dialog = None

    def _close_dialog(self) -> None:
        """Stop pending dialog work and close it; safe to call repeatedly."""
        dialog = self._dialog
        self._dialog = None
        if dialog is None:
            return
        shutdown = getattr(dialog, "shutdown", None)
        if callable(shutdown):
            try:
                shutdown()
            except Exception:  # noqa: BLE001 - disable/unload must not raise
                logger.exception("cannot shut down online books dialog")
        try:
            dialog.close()
        except RuntimeError:
            pass
        except Exception:  # noqa: BLE001
            logger.exception("cannot close online books dialog")

    # -- books --------------------------------------------------------------
    def create_book(
        self,
        meta: OnlineBookMeta | dict | str,
        chapters: Iterable[OnlineChapter | dict | Any] | None = None,
        loader: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> OnlineBook:
        """Create an :class:`OnlineBook` wired to this plugin's scheduler/cache.

        The plugin-private cache and shelf stores are defaults; callers may
        override any of them with explicit keyword arguments.  Chapter-ready
        notifications are routed to ``ctx.refresh_book(book)`` while enabled.
        """
        if loader is None and ("load_chapter" not in kwargs and "fetch_chapter" not in kwargs):
            loader = self._load_chapter_content
        if "cache" not in kwargs and "cache_store" not in kwargs:
            kwargs["cache"] = self.cache
        if "store" not in kwargs and "shelf" not in kwargs and "shelf_store" not in kwargs:
            kwargs["store"] = self.shelf
        if "scheduler" not in kwargs:
            kwargs["scheduler"] = self.scheduler
        if "refresh_callback" not in kwargs and "on_refresh" not in kwargs:
            kwargs["refresh_callback"] = self._notify_book_refreshed
        book = OnlineBook(meta, chapters, loader=loader, **kwargs)
        try:
            self._books.add(book)
        except TypeError:
            self._fallback_books.append(book)
        return book

    # Alias for callers that prefer "make".
    make_book = create_book

    def _notify_book_refreshed(self, book: Any, index: int = 0) -> None:
        if not self._active:
            return
        ctx = self.context
        if ctx is None:
            return
        try:
            ctx.refresh_book(book)
        except Exception:  # noqa: BLE001 - host callback errors stay isolated
            logger.exception("host refresh_book failed for %s", getattr(book, "id", "?"))


def create_plugin() -> OnlineBooksPlugin:
    """Factory named by ``plugin.json``'s ``entry``."""
    return OnlineBooksPlugin()
