"""Keep channel and tile graphs readable in a scrollable grid."""

from collections import Counter

import numpy as np
import pytest
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication, QScrollBar
from pytestqt.qtbot import QtBot

from leica_flim_converter.gui_buttons import TextButton
from leica_flim_converter.gui_plot import HistogramPlot


def _rectangles(plot: HistogramPlot) -> list[QRectF]:
    plot.grab()
    layout = getattr(plot, "_last_histogram_layout", {})
    return [
        QRectF(QPointF(left, top), QPointF(right, bottom))
        for left, top, right, bottom in (
            panel["plotRect"] for panel in layout["panels"]
        )
    ]


def _make_plot(qtbot: QtBot, mosaic: bool) -> HistogramPlot:
    plot = HistogramPlot()
    qtbot.addWidget(plot)
    plot.resize(1340, 440)
    plot.combine_rois_button = TextButton("Combine all ROIs", plot)
    counts = np.arange(1, 129, dtype=np.uint64)
    plot.multichannel_panels = [
        {
            "title": f"{'Tile' if mosaic else 'Channel'} {index + 1}",
            "values": counts + index,
            "color": "blue",
            "photons": int((counts + index).sum()),
            **(
                {
                    "mosaic_pair_key": "pair",
                    "mosaic_pair_title": "Mosaic",
                    "mosaic_tile_index": index,
                }
                if mosaic
                else {}
            ),
        }
        for index in range(16)
    ]
    plot.update_mosaic_graph_controls()
    plot.show()
    return plot


@pytest.mark.parametrize("mosaic", [False, True])
def test_graph_rows_scroll_beneath_the_controls(qtbot: QtBot, mosaic: bool):
    """Fit readable rows and let the wheel reach the last graph."""
    plot = _make_plot(qtbot, mosaic)
    if mosaic:
        assert len(_rectangles(plot)) == 1
        plot.separate_tiles_button.click()
        assert plot.separate_tiles_button.y() == plot.log_scale_button.y()
    assert plot.combine_rois_button.y() == plot.log_scale_button.y()
    scrollbar = plot.findChild(QScrollBar, "histogramGraphScrollBar")
    assert scrollbar is not None
    rectangles = _rectangles(plot)
    assert list(Counter(rect.top() for rect in rectangles).values()) == [4] * 4
    assert min(rect.width() for rect in rectangles) >= 150
    assert min(rect.height() for rect in rectangles) >= 100
    assert scrollbar.isVisible() and scrollbar.value() == 0
    controls = plot.log_scale_button.geometry()
    cursor = plot.graph_viewport.center()
    wheel = QWheelEvent(
        cursor,
        QPointF(plot.mapToGlobal(cursor.toPoint())),
        QPoint(),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(plot, wheel)
    assert scrollbar.value() > 0
    scrollbar.setValue(scrollbar.maximum())
    last = _rectangles(plot)[-1]
    assert plot.graph_viewport.contains(last)
    assert plot.log_scale_button.geometry() == controls
    assert plot.reflection.graph_at(last.center()) is not None

    plot.resize(780, 440)
    narrow = _rectangles(plot)
    assert max(Counter(rect.top() for rect in narrow).values()) < 4
    if mosaic:
        plot.separate_tiles_button.click()
    elif plot.multichannel_panels is not None:
        plot.multichannel_panels = plot.multichannel_panels[:2]
    _rectangles(plot)
    assert scrollbar.isHidden() and scrollbar.value() == 0


def test_reflection_boundaries_follow_scrolled_mosaic_graphs(qtbot: QtBot):
    """Edit the final tile and keep markers below the header."""
    plot = _make_plot(qtbot, mosaic=True)
    plot.separate_tiles_button.click()
    _rectangles(plot)
    scrollbar = plot.findChild(QScrollBar, "histogramGraphScrollBar")
    assert scrollbar is not None
    scrollbar.setValue(scrollbar.maximum())
    plot.reflection.manual_button.click()
    last = _rectangles(plot)[-1]
    for fraction in (0.4, 0.7):
        point = QPointF(
            last.left() + fraction * last.width(), last.center().y()
        )
        qtbot.mouseClick(plot, Qt.MouseButton.LeftButton, pos=point.toPoint())
    assert plot.reflection.regions.keys() == {("pair", None, 128)}
    bounds = plot.reflection.regions[("pair", None, 128)]
    assert bounds == pytest.approx((0.4 * 127, 0.7 * 127), abs=0.6)

    scrollbar.setValue(70)
    first = _rectangles(plot)[0]
    x = first.left() + bounds[0] / 127 * first.width()
    y = plot.graph_viewport.top() - 2
    assert first.contains(QPointF(x, y))
    assert plot.reflection.graph_at(QPointF(x, y)) is None
    capture = plot.grab()
    scale = capture.devicePixelRatio()
    assert (
        capture.toImage().pixelColor(round(x * scale), round(y * scale))
        == plot.palette().window().color()
    )
