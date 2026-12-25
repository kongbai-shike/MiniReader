"""The base app's own local bookshelf — no online plugins required."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

from ..qt import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSize,
    QVBoxLayout,
    Qt,
)
from ..storage import Library
from . import theme as _theme


def _stylesheet() -> str:
    p = _theme.PALETTE
    return f"""
        QDialog {{
            background: {p['bg']};
            color: {p['fg']};
        }}
        QLabel {{
            color: {p['fg']};
            background: transparent;
        }}
        QLabel[objectName="localShelfHintLabel"],
        QLabel[objectName="localShelfCountLabel"],
        QLabel[objectName="localShelfStatusLabel"] {{
            color: {p['muted']};
        }}
        QLineEdit {{
            background: {p['field']};
            color: {p['fg']};
            border: 1px solid {p['border']};
            border-radius: 7px;
            padding: 7px 10px;
            selection-background-color: {p['accent']};
            selection-color: {p['bg']};
        }}
        QLineEdit:focus {{
            border: 1px solid {p['accent']};
        }}
        QListWidget {{
            background: {p['panel']};
            color: {p['fg']};
            border: 1px solid {p['border']};
            border-radius: 8px;
            outline: 0;
            padding: 4px;
        }}
        QListWidget::item {{
            padding: 10px 12px;
            margin: 2px 0;
            border-radius: 6px;
            color: {p['fg']};
        }}
        QListWidget::item:hover {{
            background: {p['hover']};
        }}
        QListWidget::item:selected {{
            background: {p['card']};
            color: {p['fg']};
            border: 1px solid {p['accent']};
        }}
        QPushButton {{
            background: {p['card']};
            color: {p['fg']};
            border: 1px solid {p['border']};
            border-radius: 6px;
            padding: 7px 14px;
        }}
        QPushButton:hover {{
            background: {p['hover']};
            border-color: {p['accent']};
        }}
        QPushButton:pressed {{
            background: {p['field']};
        }}
        QPushButton:disabled {{
            color: {p['faint']};
            border-color: {p['border']};
            background: {p['panel']};
        }}
        QPushButton[objectName="importLocalBookButton"] {{
            background: {p['accent']};
            color: {p['bg']};
            border: 1px solid {p['accent']};
            font-weight: 600;
        }}
        QPushButton[objectName="removeLocalBookButton"] {{
            color: {p['warn']};
        }}
    """


def _record_title(record: Mapping[str, Any]) -> str:
    title = str(record.get("title") or "").strip()
    if title:
        return title
    path = str(record.get("path") or "").strip()
    return Path(path).stem if path else "未命名书籍"


def _record_format(record: Mapping[str, Any]) -> str:
    path = str(record.get("path") or "")
    suffix = Path(path).suffix.lstrip(".").upper()
    if suffix:
        return suffix
    if str(record.get("source") or "") == "comic":
        return "漫画"
    return str(record.get("encoding") or "本地")


def _record_meta(record: Mapping[str, Any]) -> str:
    parts: list[str] = []
    author = str(record.get("author") or "").strip()
    if author:
        parts.append(author)
    parts.append(_record_format(record))
    chapters = record.get("chapters")
    if isinstance(chapters, int) and not isinstance(chapters, bool) and chapters > 0:
        parts.append(f"{chapters} 章")
    return "  ·  ".join(parts)


class LocalBookshelfDialog(QDialog):
    """Manage local-library index rows, delegating opening/import to the host.

    Removing a row updates ``library.json`` only.  This dialog never calls
    ``unlink``/``rmtree`` or touches the book on disk.
    """

    def __init__(
        self,
        library: Library,
        *,
        open_callback: Callable[[dict[str, Any]], Any] | None = None,
        import_callback: Callable[[], Any] | None = None,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self.library = library
        self._open_callback = open_callback
        self._import_callback = import_callback
        self._records: list[dict[str, Any]] = []
        self.setObjectName("localBookshelfDialog")
        self.setWindowTitle("本地书架 · MiniReader")
        self.setModal(False)
        self.setMinimumSize(600, 460)
        self.resize(680, 520)
        self.setStyleSheet(_stylesheet())

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(10)

        title = QLabel("本地书架")
        title.setObjectName("localShelfTitleLabel")
        font = title.font()
        font.setPointSize(max(font.pointSize() + 5, 16))
        font.setBold(True)
        title.setFont(font)
        root.addWidget(title)

        hint = QLabel("只读取本地文件。移除书架记录不会删除磁盘上的书。")
        hint.setObjectName("localShelfHintLabel")
        hint.setWordWrap(True)
        root.addWidget(hint)

        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("localShelfSearchEdit")
        self.search_edit.setPlaceholderText("按书名、作者、格式或路径筛选…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setAccessibleName("筛选本地书架")
        self.search_edit.textChanged.connect(self._apply_filter)
        root.addWidget(self.search_edit)

        self.list_widget = QListWidget()
        self.list_widget.setObjectName("localShelfList")
        self.list_widget.setSelectionMode(QListWidget.SingleSelection)
        self.list_widget.setUniformItemSizes(False)
        self.list_widget.setAccessibleName("本地书架列表")
        self.list_widget.currentItemChanged.connect(self._on_selection_changed)
        self.list_widget.itemDoubleClicked.connect(lambda _item: self.continue_selected())
        root.addWidget(self.list_widget, 1)

        self.empty_label = QLabel()
        self.empty_label.setObjectName("localShelfEmptyLabel")
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.empty_label.setMinimumHeight(180)
        root.addWidget(self.empty_label, 1)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.count_label = QLabel()
        self.count_label.setObjectName("localShelfCountLabel")
        footer.addWidget(self.count_label)
        footer.addStretch(1)

        self.remove_button = QPushButton("从书架移除")
        self.remove_button.setObjectName("removeLocalBookButton")
        self.remove_button.setEnabled(False)
        self.remove_button.setToolTip("只移除书架记录，不删除原文件")
        self.remove_button.clicked.connect(self.remove_selected)
        footer.addWidget(self.remove_button)

        self.continue_button = QPushButton("继续阅读")
        self.continue_button.setObjectName("continueReadingButton")
        self.continue_button.setEnabled(False)
        self.continue_button.clicked.connect(self.continue_selected)
        footer.addWidget(self.continue_button)

        self.import_button = QPushButton("导入本地书…")
        self.import_button.setObjectName("importLocalBookButton")
        self.import_button.clicked.connect(self.import_books)
        footer.addWidget(self.import_button)
        root.addLayout(footer)

        bottom = QHBoxLayout()
        self.status_label = QLabel("")
        self.status_label.setObjectName("localShelfStatusLabel")
        self.status_label.setWordWrap(True)
        bottom.addWidget(self.status_label, 1)
        close_button = QPushButton("关闭")
        close_button.setObjectName("closeLocalBookshelfButton")
        close_button.clicked.connect(self.close)
        bottom.addWidget(close_button)
        root.addLayout(bottom)

        self.refresh()

    # -- data display ------------------------------------------------------
    def apply_theme(self) -> None:
        """Re-apply palette-based styling after a host theme change."""
        self.setStyleSheet(_stylesheet())

    def _all_records(self) -> list[dict[str, Any]]:
        books = getattr(self.library, "books", [])
        if not isinstance(books, list):
            return []
        return [dict(book) for book in books if isinstance(book, Mapping)]

    @staticmethod
    def _matches(record: Mapping[str, Any], keyword: str) -> bool:
        if not keyword:
            return True
        haystack = " ".join(
            str(record.get(key, "")) for key in ("title", "author", "path", "source")
        )
        haystack += " " + _record_format(record)
        return keyword.casefold() in haystack.casefold()

    def refresh(self) -> None:
        self._records = self._all_records()
        self._apply_filter()

    def _set_status(self, text: str) -> None:
        self.status_label.setText(text)

    def _apply_filter(self, *_args: Any) -> None:
        keyword = self.search_edit.text().strip()
        selected_id = ""
        current = self.list_widget.currentItem()
        if current is not None:
            selected_id = str(current.data(Qt.UserRole).get("id", ""))
        matched = [record for record in self._records if self._matches(record, keyword)]

        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        restore_row = -1
        for row, record in enumerate(matched):
            item = QListWidgetItem()
            item.setText(f"{_record_title(record)}\n    {_record_meta(record)}")
            item.setToolTip(str(record.get("path") or ""))
            item.setData(Qt.UserRole, dict(record))
            hint = item.sizeHint()
            item.setSizeHint(hint.expandedTo(QSize(hint.width(), 54)))
            self.list_widget.addItem(item)
            if selected_id and str(record.get("id", "")) == selected_id:
                restore_row = row
        self.list_widget.blockSignals(False)

        total = len(self._records)
        if total == 0:
            self.count_label.setText("共 0 本")
        elif keyword:
            self.count_label.setText(f"显示 {len(matched)} / {total} 本")
        else:
            self.count_label.setText(f"共 {total} 本")

        has_rows = bool(matched)
        self.list_widget.setVisible(has_rows)
        self.empty_label.setVisible(not has_rows)
        if not has_rows:
            self.empty_label.setText(
                "没有找到匹配的本地书。\n试试更短的关键词，或清空筛选。"
                if total
                else "本地书架还是空的。\n点击「导入本地书…」把电脑里的书加入书架。"
            )
        if restore_row >= 0:
            self.list_widget.setCurrentRow(restore_row)
        self._on_selection_changed(
            self.list_widget.currentItem() if restore_row >= 0 else None, None
        )

    def _selected_record(self) -> dict[str, Any] | None:
        item = self.list_widget.currentItem()
        if item is None:
            return None
        data = item.data(Qt.UserRole)
        return dict(data) if isinstance(data, Mapping) else None

    def _on_selection_changed(self, *_args: Any) -> None:
        has_selection = self._selected_record() is not None
        self.continue_button.setEnabled(has_selection)
        self.remove_button.setEnabled(has_selection)

    def select_book(self, book_id: str) -> bool:
        """Programmatically select one shelf row (also handy for keyboard users)."""
        for row in range(self.list_widget.count()):
            item = self.list_widget.item(row)
            record = item.data(Qt.UserRole)
            if isinstance(record, Mapping) and str(record.get("id", "")) == str(book_id):
                self.list_widget.setCurrentRow(row)
                self.list_widget.scrollToItem(item)
                return True
        return False

    # -- host actions ------------------------------------------------------
    def import_books(self) -> None:
        callback = self._import_callback
        if callback is None:
            self._set_status("宿主未提供导入入口")
            return
        try:
            callback()
        except Exception as exc:
            self._set_status(f"导入失败：{exc}")
            return
        self.refresh()
        self._set_status("已刷新本地书架。")

    def continue_selected(self) -> bool:
        record = self._selected_record()
        if record is None:
            return False
        callback = self._open_callback
        if callback is None:
            self._set_status("宿主未提供阅读入口")
            return False
        try:
            result = callback(dict(record))
        except Exception as exc:
            self._set_status(f"无法继续阅读：{exc}")
            return False
        if result is False:
            self._set_status("无法打开这本书，请检查文件是否仍在原位置。")
            return False
        self.accept()
        return True

    def remove_selected(self) -> bool:
        record = self._selected_record()
        if record is None:
            return False
        book_id = str(record.get("id", ""))
        try:
            removed = bool(self.library.remove(book_id))
        except Exception as exc:
            self._set_status(f"移除失败：{exc}")
            return False
        if not removed:
            self._set_status("这条记录已不在书架中。")
            self.refresh()
            return False
        saved, message = self.library.save()
        self.refresh()
        if not saved:
            self._set_status(f"移除后保存失败：{message}")
            return False
        self._set_status("已从书架移除记录，原文件仍保留在磁盘上。")
        return True
