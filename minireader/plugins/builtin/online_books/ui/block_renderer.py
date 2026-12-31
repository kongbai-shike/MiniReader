"""Qt inline block renderer for mixed text/image and comic online chapters.

Lives under ``online_books/ui/`` so the non-UI plugin package stays Qt-free.
All Qt symbols are imported through :mod:`minireader.qt`, and image downloads
reuse the plugin's :class:`ImageCacheStore` / shared ``HttpClient``.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Mapping, Sequence

from minireader.core.rich_content import (
    ContentBlock,
    ImageBlock,
    TextBlock,
    is_comic_chapter,
)
from minireader.plugins.builtin.online_books.image_cache import ImageCacheStore
from minireader.qt import (
    PROPORTIONAL_HEIGHT,
    QImage,
    QTextBlockFormat,
    QTextCursor,
    QTextImageFormat,
    QUrl,
    Qt,
    TEXT_DOC_IMAGE_RESOURCE,
    enum_value,
)

logger = logging.getLogger(__name__)

__all__ = ["QtBlockRenderer"]


def _is_local_book(book: Any) -> bool:
    if book is None:
        return False
    book_id = str(getattr(book, "id", "") or "")
    if book_id.startswith("ol:") or hasattr(book, "channel_id"):
        return False
    return bool(getattr(book, "is_local", False))


class QtBlockRenderer:
    """Render parsed ``TextBlock`` / ``ImageBlock`` lists into a ``ReaderView``.

    * Mixed chapters keep prose blocks with the reader's line height and
      first-line indent, inserting loaded images centered on their own block.
    * Pure comic chapters (``is_comic_chapter(blocks) == True``) stack panels
      vertically centered with zero text indent.
    * Individual failed images degrade inline to ``[图片加载失败: url]``.
    """

    def __init__(
        self,
        image_cache: ImageCacheStore | None = None,
        *,
        http_client: Any = None,
        http_client_provider: Callable[[], Any] | None = None,
        headers: Mapping[str, Any] | None = None,
        max_workers: int = 4,
    ) -> None:
        self.image_cache = image_cache
        self._http_client = http_client
        self._http_client_provider = http_client_provider
        self.headers = dict(headers) if headers is not None else None
        self.max_workers = max(1, int(max_workers))

    def _resolve_http_client(self) -> Any:
        if self._http_client is not None:
            return self._http_client
        if callable(self._http_client_provider):
            return self._http_client_provider()
        return None

    def _max_image_width(self, view: Any) -> float:
        try:
            doc = view.document()
            margin = float(doc.documentMargin())
        except Exception:  # noqa: BLE001
            margin = 0.0
        width = 0.0
        try:
            viewport = view.viewport()
            if viewport is not None:
                width = float(viewport.width())
        except Exception:  # noqa: BLE001
            width = 0.0
        if width <= 0:
            try:
                width = float(view.width())
            except Exception:  # noqa: BLE001
                width = 360.0
        return max(64.0, width - margin * 2.0 - 12.0)

    def _text_block_format(self, view: Any) -> QTextBlockFormat:
        fmt = QTextBlockFormat()
        line_height_pct = int(getattr(view, "_line_height_pct", 210) or 210)
        indent_chars = int(getattr(view, "_indent_chars", 2) or 0)
        fmt.setLineHeight(line_height_pct, enum_value(PROPORTIONAL_HEIGHT))
        if indent_chars > 0:
            try:
                metrics = view.fontMetrics()
                advance = getattr(metrics, "horizontalAdvance", None)
                char_w = float(advance("国")) if advance is not None else float(metrics.width("国"))
                fmt.setTextIndent(char_w * indent_chars)
            except Exception:  # noqa: BLE001
                fmt.setTextIndent(0.0)
        else:
            fmt.setTextIndent(0.0)
        return fmt

    @staticmethod
    def _image_block_format(*, comic: bool) -> QTextBlockFormat:
        fmt = QTextBlockFormat()
        fmt.setAlignment(Qt.AlignHCenter)
        fmt.setTextIndent(0.0)
        fmt.setTopMargin(0.0 if comic else 6.0)
        fmt.setBottomMargin(4.0 if comic else 6.0)
        return fmt

    def _resolve_blocks(self, blocks: Sequence[ContentBlock]) -> list[ContentBlock]:
        if self.image_cache is None:
            return list(blocks)
        has_unresolved = any(
            isinstance(block, ImageBlock) and not block.local_path and not block.error
            for block in blocks
        )
        if not has_unresolved:
            return list(blocks)
        client = self._resolve_http_client()
        return self.image_cache.resolve_blocks(
            blocks,
            http_client=client,
            headers=self.headers,
            max_workers=self.max_workers,
        )

    def render(
        self,
        view: Any,
        blocks: Sequence[ContentBlock],
        *,
        offset: int = 0,
        at_end: bool = False,
        char_offset: int | None = None,
    ) -> bool:
        del offset, at_end, char_offset  # ReaderView handles offset settling.
        if not blocks:
            return False
        if _is_local_book(getattr(view, "_book", None)):
            return False

        resolved = self._resolve_blocks(blocks)
        comic = is_comic_chapter(resolved)
        max_width = self._max_image_width(view)
        text_fmt = self._text_block_format(view)
        img_block_fmt = self._image_block_format(comic=comic)

        doc = view.document()
        doc.clear()
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        try:
            loaded_images: dict[str, tuple[QUrl, float, float]] = {}
            first = True

            def _ensure_block(fmt: QTextBlockFormat) -> None:
                nonlocal first
                if first:
                    cursor.setBlockFormat(fmt)
                    first = False
                else:
                    cursor.insertBlock(fmt)

            for idx, block in enumerate(resolved):
                if isinstance(block, TextBlock):
                    paragraphs = block.text.split("\n")
                    for line in paragraphs:
                        _ensure_block(text_fmt)
                        cursor.insertText(line)
                    continue
                if isinstance(block, ImageBlock):
                    inserted = False
                    if block.local_path and not block.error:
                        cached_res = loaded_images.get(block.local_path)
                        if cached_res is None:
                            qimg = QImage(block.local_path)
                            if not qimg.isNull() and qimg.width() > 0 and qimg.height() > 0:
                                orig_w = float(qimg.width())
                                orig_h = float(qimg.height())
                                if comic or orig_w > max_width:
                                    scale = max_width / orig_w
                                    disp_w = orig_w * scale
                                    disp_h = max(1.0, orig_h * scale)
                                else:
                                    disp_w = orig_w
                                    disp_h = orig_h
                                res_url = QUrl(f"mr-inline://{idx}/{block.url}")
                                doc.addResource(TEXT_DOC_IMAGE_RESOURCE, res_url, qimg)
                                cached_res = (res_url, disp_w, disp_h)
                                loaded_images[block.local_path] = cached_res
                        if cached_res is not None:
                            res_url, disp_w, disp_h = cached_res
                            _ensure_block(img_block_fmt)
                            img_fmt = QTextImageFormat()
                            img_fmt.setName(res_url.toString())
                            img_fmt.setWidth(disp_w)
                            img_fmt.setHeight(disp_h)
                            if block.alt:
                                img_fmt.setToolTip(block.alt)
                            cursor.insertImage(img_fmt)
                            inserted = True
                    if not inserted:
                        _ensure_block(text_fmt)
                        cursor.insertText(f"[图片加载失败: {block.url}]")
        finally:
            cursor.endEditBlock()
        return True
