"""Dialog for previewing, importing and switching per-book TXT TOC rules.

All Qt symbols come from :mod:`minireader.qt` and all colors from
:mod:`minireader.ui.theme.PALETTE` (zero hardcoded hex literals).
"""

from __future__ import annotations

from pathlib import Path

from ..core.txt_toc_rules import TxtTocRuleStore, preview_txt_rule
from ..qt import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QPlainTextEdit,
    Qt,
    QVBoxLayout,
)
from .theme import PALETTE


def _qss() -> str:
    p = PALETTE
    return f"""
    QDialog#TocRuleDialog {{ background: {p['panel']}; color: {p['fg']}; }}
    QLabel {{ color: {p['fg']}; font-size: 12px; }}
    QLabel#TocRuleMeta {{ color: {p['muted']}; font-size: 11px; }}
    QListWidget, QLineEdit, QPlainTextEdit {{
        background: {p['field']}; color: {p['fg']};
        border: 1px solid {p['border']}; border-radius: 4px;
        font-size: 12px;
    }}
    QPushButton {{
        background: {p['panel']}; color: {p['fg']};
        border: 1px solid {p['border']}; border-radius: 4px;
        padding: 4px 10px; font-size: 12px;
    }}
    QPushButton:hover {{ background: {p['hover']}; }}
    """


class TocRuleDialog(QDialog):
    """Select an automatic/built-in/custom TXT chapter rule with live preview."""

    def __init__(
        self,
        *,
        sample_text: str,
        rule_store: TxtTocRuleStore,
        current_rule: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("TocRuleDialog")
        self.setWindowTitle("TXT 分章规则")
        self.resize(560, 460)
        self.setStyleSheet(_qss())

        self._sample_text = sample_text or ""
        self._store = rule_store
        self.selected_rule = current_rule or ""

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        root.addWidget(QLabel("选择内置/自定义分章规则（仅对当前书籍生效）：", self))
        self.rule_list = QListWidget(self)
        self.rule_list.currentItemChanged.connect(self._on_rule_selected)
        root.addWidget(self.rule_list, 1)

        custom_row = QHBoxLayout()
        custom_row.addWidget(QLabel("正则：", self))
        self.pattern_edit = QLineEdit(self)
        self.pattern_edit.setPlaceholderText("留空则使用自动识别；也可直接输入 Python 正则表达式")
        self.pattern_edit.textChanged.connect(self._refresh_preview)
        custom_row.addWidget(self.pattern_edit, 1)
        root.addLayout(custom_row)

        self.meta_label = QLabel("", self)
        self.meta_label.setObjectName("TocRuleMeta")
        root.addWidget(self.meta_label)

        self.preview_box = QPlainTextEdit(self)
        self.preview_box.setReadOnly(True)
        self.preview_box.setMinimumHeight(140)
        root.addWidget(self.preview_box, 1)

        btn_row = QHBoxLayout()
        self.import_btn = QPushButton("导入 JSON…", self)
        self.import_btn.clicked.connect(self._import_rules)
        btn_row.addWidget(self.import_btn)

        self.export_btn = QPushButton("导出 JSON…", self)
        self.export_btn.clicked.connect(self._export_rules)
        btn_row.addWidget(self.export_btn)

        btn_row.addStretch(1)
        self.cancel_btn = QPushButton("取消", self)
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)

        self.apply_btn = QPushButton("应用到本书", self)
        self.apply_btn.setDefault(True)
        self.apply_btn.clicked.connect(self._apply)
        btn_row.addWidget(self.apply_btn)
        root.addLayout(btn_row)

        self._reload_list(select_key=current_rule or "")
        self._refresh_preview()

    def _reload_list(self, *, select_key: str = "") -> None:
        self.rule_list.blockSignals(True)
        self.rule_list.clear()
        auto_item = QListWidgetItem("自动识别（推荐）")
        auto_item.setData(Qt.UserRole, "")
        auto_item.setData(Qt.UserRole + 1, "")
        self.rule_list.addItem(auto_item)

        chosen_item = auto_item
        for rule in self._store.list_rules():
            label = rule.name if rule.enabled else f"{rule.name}（备用）"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, rule.id)
            item.setData(Qt.UserRole + 1, rule.rule)
            if rule.example:
                item.setToolTip(f"示例：{rule.example}\n正则：{rule.rule}")
            self.rule_list.addItem(item)
            if select_key and rule.id == select_key:
                chosen_item = item

        self.rule_list.setCurrentItem(chosen_item)
        if select_key.startswith("custom:"):
            self.pattern_edit.setText(select_key[len("custom:") :])
        else:
            self.pattern_edit.setText(str(chosen_item.data(Qt.UserRole + 1) or ""))
        self.rule_list.blockSignals(False)

    def _on_rule_selected(self, current, _previous) -> None:
        if current is None:
            return
        self.pattern_edit.setText(str(current.data(Qt.UserRole + 1) or ""))

    def _refresh_preview(self) -> None:
        pattern = self.pattern_edit.text().strip()
        info = preview_txt_rule(self._sample_text, pattern, limit=20)
        if not info["ok"]:
            self.meta_label.setText(info["error"])
            self.preview_box.setPlainText("")
            return
        self.meta_label.setText(
            f"预览样本：共 {info['count']} 章 | 空章 {info['empty_count']} | "
            f"纯卷标 {info['volume_count']} | 评分 {info['score']:.2f}"
        )
        lines = []
        for idx, item in enumerate(info["sample_titles"], 1):
            tag = "[卷] " if item["is_volume"] else ""
            lines.append(f"{idx:2d}. {tag}{item['title']}  ({item['length']} 字)")
        self.preview_box.setPlainText("\n".join(lines))

    def _import_rules(self) -> None:
        path, _flt = QFileDialog.getOpenFileName(
            self, "导入 TXT 分章规则 JSON", "", "JSON (*.json);;所有文件 (*)"
        )
        if not path:
            return
        try:
            text = Path(path).read_text(encoding="utf-8-sig")
            imported, skipped = self._store.import_from_text(text)
        except Exception as exc:  # noqa: BLE001
            self.meta_label.setText(f"导入失败：{exc}")
            return
        self._reload_list()
        self.meta_label.setText(f"已导入 {imported} 条规则（跳过 {skipped} 条无效规则）")

    def _export_rules(self) -> None:
        path, _flt = QFileDialog.getSaveFileName(
            self, "导出 TXT 分章规则 JSON", "txtTocRule.json", "JSON (*.json)"
        )
        if not path:
            return
        try:
            Path(path).write_text(self._store.export_to_text(), encoding="utf-8")
            self.meta_label.setText(f"已导出到：{path}")
        except OSError as exc:
            self.meta_label.setText(f"导出失败：{exc}")

    def _apply(self) -> None:
        pattern = self.pattern_edit.text().strip()
        item = self.rule_list.currentItem()
        if not pattern:
            self.selected_rule = ""
        elif item is not None and str(item.data(Qt.UserRole + 1) or "").strip() == pattern:
            self.selected_rule = str(item.data(Qt.UserRole) or "")
        else:
            self.selected_rule = f"custom:{pattern}"
        self.accept()
