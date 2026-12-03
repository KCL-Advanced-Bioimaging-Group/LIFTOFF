"""Fit the image and histogram into the visible viewer."""

from typing import cast

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .gui_buttons import TextButton
from .gui_canvas import ImageCanvas
from .gui_models import connect_signal

_COMFORTABLE_IMAGE_HEIGHT = 112


def _disclosure_button(label: str, *, expanded: bool = False) -> TextButton:
    button = TextButton()
    button.setAccessibleName(label)
    button.setCheckable(True)
    button.setChecked(expanded)

    def update_chevron(checked: bool) -> None:
        button.setText(f"{label}  {'⌃' if checked else '⌄'}")

    connect_signal(button.toggled, update_chevron)
    update_chevron(expanded)
    return button


class ImagePreviewPane(QWidget):
    """Scale the image and keep contrast overflow above the graph."""

    def __init__(self, image: ImageCanvas, title: QWidget) -> None:
        super().__init__()
        self._contrast = image.contrast
        self._contrast_requested: bool | None = None
        image.setMinimumSize(240, 72)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(4)
        content_layout.addWidget(title)
        content_layout.addWidget(image, 1)
        content_layout.addWidget(self._contrast)

        scroll = QScrollArea()
        scroll.setObjectName("imagePreviewScroll")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setMinimumSize(1, 1)
        scroll.setWidget(content)
        self._toggle = _disclosure_button("Contrast")
        self._toggle.setObjectName("imageContrastToggle")
        self._toggle.setToolTip("Show or hide the image contrast controls")
        connect_signal(self._toggle.clicked, self._set_contrast)

        self.footer = QHBoxLayout()
        self.footer.addStretch()
        self.footer.addWidget(self._toggle)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(scroll, 1)
        layout.addLayout(self.footer)
        self._title = title
        self._update_contrast()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        """Reflow contrast as the upper pane changes size."""
        super().resizeEvent(event)
        self._update_contrast()

    def _set_contrast(self, checked: bool) -> None:
        self._contrast_requested = checked
        self._update_contrast()

    def _update_contrast(self) -> None:
        required = (
            _COMFORTABLE_IMAGE_HEIGHT
            + self._contrast.sizeHint().height()
            + self._toggle.sizeHint().height()
            + 8
        )
        if not self._title.isHidden():
            required += self._title.sizeHint().height() + 4
        visible = self._contrast_requested
        if visible is None:
            visible = self.height() >= required
        self._contrast.setVisible(visible)
        self._toggle.setChecked(visible)


class DetailsPreviewPane(QWidget):
    """Keep Details below its scroll area and reachable when closed."""

    def __init__(self, scroll: QScrollArea, image: ImagePreviewPane) -> None:
        super().__init__()
        self._image_footer = image.footer
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(4)
        self._layout.addWidget(scroll, 1)
        self._toggle = _disclosure_button("Details", expanded=True)
        self._toggle.setObjectName("datasetDetailsToggle")
        self._toggle.setAccessibleName("Dataset details")
        self._toggle.setToolTip("Show or hide dataset details and controls")
        self._layout.addWidget(
            self._toggle, alignment=Qt.AlignmentFlag.AlignRight
        )
        connect_signal(self._toggle.toggled, self._set_details_visible)

    def _set_details_visible(self, visible: bool) -> None:
        focused = self._toggle.hasFocus()
        layout = self._layout if visible else self._image_footer
        self._toggle.setParent(layout.parentWidget())
        layout.addWidget(self._toggle, alignment=Qt.AlignmentFlag.AlignRight)
        self.setVisible(visible)
        self._toggle.show()
        if focused:
            self._toggle.setFocus()


class PreviewSplitter(QSplitter):
    """Preserve the preferred split when a pane reaches its limit."""

    def __init__(self) -> None:
        super().__init__(Qt.Orientation.Vertical)
        self.setObjectName("previewSplitter")
        self.setChildrenCollapsible(False)
        self._graph_fraction = 0.4
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        connect_signal(self._fit_timer.timeout, self._apply_split)
        connect_signal(self.splitterMoved, self._remember_split)

    def _remember_split(self, _position: int, _index: int) -> None:
        heights = self.sizes()
        if sum(heights) > 0:
            self._graph_fraction = heights[1] / sum(heights)

    def fit_panes(self) -> None:
        """Fit the split after Qt has applied pending layout changes."""
        self._fit_timer.start(0)

    def _apply_split(self) -> None:
        available = self.contentsRect().height() - self.handleWidth()
        if self.count() == 2 and available > 0:
            lower, upper = cast(tuple[int, int], self.getRange(1))
            requested = available - round(available * self._graph_fraction)
            position = min(upper, max(lower, requested))
            heights = [position, available - position]
            if heights != self.sizes():
                self.setSizes(heights)

    def event(self, event: QEvent) -> bool:
        """Refresh the split when a pane's layout constraints change."""
        handled = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:
            self.fit_panes()
        return handled

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        """Apply the split when the dataset reveals the preview."""
        super().showEvent(event)
        self.fit_panes()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        """Fit both panes after a window or monitor size change."""
        super().resizeEvent(event)
        self.fit_panes()
