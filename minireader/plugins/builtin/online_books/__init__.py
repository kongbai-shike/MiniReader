"""Bundled online electronic books plugin.

Public pieces:

* :class:`OnlineBooksPlugin` / ``create_plugin`` - the manifest entry point.
* :class:`OnlineBook`, :class:`OnlineBookMeta`, :class:`OnlineChapter` - the
  pure-Python book model rendered by the regular reader.
* :class:`OnlineShelfStore`, :class:`ChapterCacheStore` - shelf/history/
  progress persistence and the bounded chapter disk cache.

This package (and everything under ``minireader/plugins/``) imports no Qt
bindings, so it is fully unit-testable headless.
"""

from .models import (
    ChapterLoadScheduler,
    OnlineBook,
    OnlineBookMeta,
    OnlineChapter,
    make_online_book_id,
    parse_online_book_id,
)
from .plugin import (
    ENTRY_ID,
    ENTRY_LABEL,
    PLUGIN_ID,
    OnlineBooksPlugin,
    create_plugin,
)
from .storage import (
    ChapterCacheStore,
    OnlineShelfStore,
)
from .legado_store import (
    JS_UNSUPPORTED_REASON,
    LegadoSourceRecord,
    LegadoSourceStore,
    legado_source_id,
)
from .channels.legado import (
    EMPTY_SOURCES_MESSAGE as LEGADO_EMPTY_SOURCES_MESSAGE,
    LEGADO_CHANNEL_ID,
    LegadoChannelAdapter,
    build_legado_manifest,
)

__all__ = [
    "OnlineBook",
    "OnlineBookMeta",
    "OnlineChapter",
    "ChapterLoadScheduler",
    "make_online_book_id",
    "parse_online_book_id",
    "OnlineShelfStore",
    "ChapterCacheStore",
    "OnlineBooksPlugin",
    "create_plugin",
    "PLUGIN_ID",
    "ENTRY_ID",
    "ENTRY_LABEL",
    "LegadoSourceStore",
    "LegadoSourceRecord",
    "LegadoChannelAdapter",
    "legado_source_id",
    "LEGADO_CHANNEL_ID",
    "LEGADO_EMPTY_SOURCES_MESSAGE",
    "JS_UNSUPPORTED_REASON",
    "build_legado_manifest",
]
