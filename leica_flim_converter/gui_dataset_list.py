"""Size dataset rows to keep wrapped acquisition metadata visible."""

from typing import Any

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QFontMetrics, QIcon
from PySide6.QtWidgets import (
    QListWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
)

SOURCE_FORMAT_ROLE = Qt.ItemDataRole.UserRole + 2


class DatasetItemDelegate(QStyledItemDelegate):
    """Let narrow thumbnail rows grow with their metadata text."""

    def __init__(self, view: QListWidget) -> None:
        super().__init__(view)
        self.view = view

    def _format_height(self, formats: str, metrics: QFontMetrics) -> int:
        """Allow mixed-format labels to wrap in a narrow file list."""
        return metrics.boundingRect(
            0,
            0,
            max(1, self.view.viewport().width() - 8),
            0,
            Qt.TextFlag.TextWordWrap,
            formats,
        ).height()

    def sizeHint(self, option, index):  # noqa: N802
        """Measure wrapped text using the available viewport width."""
        if index.data(Qt.ItemDataRole.UserRole) is None:
            size = super().sizeHint(option, index)
            if formats := index.data(SOURCE_FORMAT_ROLE):
                size.setWidth(self.view.viewport().width())
                size.setHeight(
                    size.height()
                    + self._format_height(formats, self.view.fontMetrics())
                )
            return size
        width = self.view.viewport().width() - 12
        icon = index.data(Qt.ItemDataRole.DecorationRole)
        if isinstance(icon, QIcon) and not icon.isNull():
            width -= self.view.iconSize().width() + 6
        bounds = QFontMetrics(self.view.font()).boundingRect(
            0,
            0,
            max(40, width),
            0,
            Qt.TextFlag.TextWordWrap,
            str(index.data(Qt.ItemDataRole.DisplayRole)),
        )
        return QSize(
            self.view.viewport().width(), max(98, bounds.height() + 12)
        )

    def paint(self, painter, option, index):
        """Draw the storage format below its bold filename."""
        formats = index.data(SOURCE_FORMAT_ROLE)
        if not formats:
            super().paint(painter, option, index)
            return
        # PySide's stubs omit the mutable style option field types.
        heading: Any = QStyleOptionViewItem(option)
        self.initStyleOption(heading, index)
        detail: Any = QStyleOptionViewItem(heading)
        heading.features &= ~QStyleOptionViewItem.ViewItemFeature.WrapText
        heading.textElideMode = Qt.TextElideMode.ElideRight
        detail.text = str(formats)
        detail.features |= QStyleOptionViewItem.ViewItemFeature.WrapText
        font = detail.font
        font.setBold(False)
        detail.font = font
        detail.fontMetrics = QFontMetrics(font)
        height = self._format_height(str(formats), detail.fontMetrics)
        heading.rect = heading.rect.adjusted(0, 0, 0, -height)
        detail.rect = detail.rect.adjusted(0, heading.rect.height(), 0, 0)
        style = self.view.style()
        for row in (heading, detail):
            style.drawControl(
                QStyle.ControlElement.CE_ItemViewItem, row, painter, self.view
            )
