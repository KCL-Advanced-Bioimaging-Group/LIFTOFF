"""Position histogram controls at their natural sizes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QAbstractButton

if TYPE_CHECKING:
    from .gui_plot import HistogramPlot

_MARGIN = 16
_GAP = 6


def _row_width(buttons: tuple[QAbstractButton, ...]) -> int:
    return sum(button.sizeHint().width() for button in buttons) + _GAP * (
        len(buttons) - 1
    )


def _place_rows(
    groups: tuple[tuple[QAbstractButton, ...], ...], right: int, top: int
) -> int:
    """Wrap at natural widths, keeping groups together when possible."""
    available = max(1, right - _MARGIN)
    rows: list[tuple[QAbstractButton, ...]] = []
    row: tuple[QAbstractButton, ...] = ()
    for group in groups:
        units = (
            (group,)
            if _row_width(group) <= available
            else tuple((button,) for button in group)
        )
        for unit in units:
            if row and _row_width(row + unit) > available:
                rows.append(row)
                row = ()
            row += unit
    if row:
        rows.append(row)
    for row in rows:
        height = max(24, *(button.sizeHint().height() for button in row))
        x = max(_MARGIN, right - _row_width(row))
        for button in row:
            width = button.sizeHint().width()
            button.setGeometry(x, top, width, height)
            x += width + _GAP
        top += height + 4
    return top


def position_histogram_controls(plot: HistogramPlot) -> tuple[int, int, int]:
    """Return the header's bottom, minimum width and text boundary."""
    right = plot.width() - _MARGIN
    markers = plot.reflection
    combine = getattr(plot, "combine_rois_button", None)
    toggles = tuple(
        (button,)
        for button in (
            plot.separate_tiles_button,
            combine,
            plot.log_scale_button,
        )
        if button is not None and not button.isHidden()
    )
    toggle_bottom = _place_rows(toggles, right, 5)
    text_boundary = min(
        (button.x() for (button,) in toggles if button.y() < 47),
        default=right,
    )
    reflection = (
        (markers.manual_button,),
        (markers.detect_button, markers.clear_button),
    )
    top = _place_rows(reflection, right, max(49, toggle_bottom))

    status = markers.status
    if status.text():
        status.setToolTip(status.text())
        status_height = status.fontMetrics().height() + 2
        status.setGeometry(
            _MARGIN, top, max(0, right - _MARGIN), status_height
        )
        top += status_height + 4
    else:
        status.setGeometry(0, 0, 0, 0)
    widths = (
        button.sizeHint().width()
        for group in (*reflection, *toggles)
        for button in group
    )
    return top, max(240, max(widths) + 2 * _MARGIN), text_boundary
