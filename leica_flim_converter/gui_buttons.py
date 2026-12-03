"""Consistent sizing for text-labelled buttons."""

from PySide6.QtCore import QSize
from PySide6.QtWidgets import (
    QAbstractButton,
    QPushButton,
    QSizePolicy,
    QWidget,
)

MINIMUM_TEXT_BUTTON_WIDTH = 80


def fit_text_button(
    button: QAbstractButton, *, minimum_width: int = MINIMUM_TEXT_BUTTON_WIDTH
) -> None:
    """Keep the preferred width with a floor for short labels."""
    policy = button.sizePolicy()
    policy.setHorizontalPolicy(QSizePolicy.Policy.Fixed)
    button.setSizePolicy(policy)
    button.setMinimumWidth(minimum_width)


class TextButton(QPushButton):
    """A native push button that sizes to its label."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        # Let layouts wrap at the live text width from sizeHint().
        fit_text_button(self, minimum_width=0)

    def sizeHint(self) -> QSize:  # noqa: N802
        """Include the width floor in manual layouts."""
        return (
            super().sizeHint().expandedTo(QSize(MINIMUM_TEXT_BUTTON_WIDTH, 0))
        )
