"""Maintained desktop component: plot."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .gui_workspace_state import WorkspaceState
import numpy as np
from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QPainter,
    QPixmap,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QMenu,
    QScrollBar,
    QToolButton,
    QWidget,
)

from .gui_buttons import TextButton, fit_text_button
from .gui_helpers import (
    _draw_histogram_axes_2,
    _draw_histogram_curves,
    _draw_histogram_header_2,
    _draw_histogram_legend,
    _histogram_legend_rows,
    _histogram_log_bounds,
)
from .gui_models import connect_signal
from .gui_mosaic_graphs import (
    combined_mosaic_graphs,
    extend_mosaic_graph,
    separated_mosaic_graphs,
)
from .gui_plot_controls import position_histogram_controls
from .gui_reflection import ReflectionMarkers
from .reflection_processing import count_array

_GRID_MARGIN = 12
_COLUMN_GAP = 18
_ROW_GAP = 12
_MINIMUM_PANEL_WIDTH = 240
_PREFERRED_ROW_HEIGHT = 192
_TITLE_HEIGHT = 18
_GRAPH_TOP_GAP = 7


def _grid_dimensions(
    count: int, width: float, height: int, minimum_row: int
) -> tuple[int, int, int]:
    """Fit at most four columns and size rows before scrolling."""
    usable = width - 2 * _GRID_MARGIN
    fitted = int(
        (usable + _COLUMN_GAP) // (_MINIMUM_PANEL_WIDTH + _COLUMN_GAP)
    )
    columns = min(count, 4, max(1, fitted))
    rows = (count + columns - 1) // columns
    gap_height = (rows - 1) * _ROW_GAP
    row_height = (
        height
        if rows == 1
        else max(
            minimum_row,
            min(_PREFERRED_ROW_HEIGHT, height),
            (height - gap_height) // rows,
        )
    )
    return columns, row_height, rows * row_height + gap_height


class HistogramPlot(QWidget):
    """Represent histogram plot."""

    multichannel_scope: str
    numbered_roi_legend_visible: bool
    minimum_size_changed = Signal()

    def initialize_histogram_plot(self) -> None:
        """Initialize histogram plot."""
        super().__init__()
        self._last_histogram_layout = {}
        self.controls_bottom = 51
        self.controls_left = 16
        self.graph_viewport = QRectF()
        self._graph_scrollbar = QScrollBar(Qt.Orientation.Vertical, self)
        self._graph_scrollbar.setObjectName("histogramGraphScrollBar")
        self._graph_scrollbar.setAccessibleName("Histogram graph rows")
        self._graph_scrollbar.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._graph_scrollbar.setSingleStep(24)
        self._graph_scrollbar.hide()
        connect_signal(
            self._graph_scrollbar.valueChanged, lambda _value: self.update()
        )
        self._controls_min_width = 240
        self._required_size = QSize()
        self._minimum_timer = QTimer(self)
        self._minimum_timer.setSingleShot(True)
        connect_signal(self._minimum_timer.timeout, self._apply_minimum)
        self.values = np.array([], dtype=np.uint64)
        self.all_pixel_values = self.values
        self.title = "Pixel arrival histogram"
        self.summary = ""
        self.message = ""

    def _histogram_plot_set_histogram_3(
        self, values=None, title="Pixel arrival histogram", summary=""
    ) -> None:
        self.values = count_array(values if values is not None else [])
        self.title, self.summary, self.message = (title, summary, "")
        self.update()

    def _histogram_plot_set_message_3(self, message: str) -> None:
        self.values = np.array([], dtype=np.uint64)
        self.title, self.summary, self.message = ("", "", message)
        self.update()

    def _histogram_owner_2(self):
        return getattr(self, "channel_owner", None)

    def _histogram_bin_width_2(self):
        owner = self._histogram_owner_2()
        if owner is not None:
            method = getattr(owner, "_bin_width_ps", None)
            if callable(method):
                try:
                    width = float(method())
                    return width if width > 0 else None
                except TypeError, ValueError:
                    pass
            selected = getattr(owner, "selected", None)
            clock_period = getattr(selected, "clock_period_s", None)
            if clock_period is not None:
                try:
                    return float(clock_period) * 1000000000000.0
                except TypeError, ValueError:
                    pass
        return None

    def histogram_x_axis_label(self):
        """Histogram x axis label."""
        width_ps = self._histogram_bin_width_2()
        return (
            "Arrival bin index"
            if width_ps is None
            else f"Time bins | {width_ps:.2f} ps/bin"
        )

    @property
    def logarithmic_scale(self) -> bool:
        """Use a logarithmic photon-count axis when selected."""
        return self.log_scale_button.isChecked()

    def histogram_content_top(self) -> int:
        """Reserve space for graph controls and reflection detection."""
        return max(51, self.controls_bottom + 8)

    def _apply_minimum(self) -> None:
        self.setMinimumSize(self._required_size)
        self.minimum_size_changed.emit()

    def _plot_body(
        self, painter: QPainter, series, title_height: int = 0
    ) -> tuple[int, int, int]:
        """Place titles and axes around a usable plot rectangle."""
        axis_font = QFontMetrics(QFont("Arial", 8))
        footer = max(55, 3 * axis_font.height() + 10)
        caption_word = max(
            axis_font.horizontalAdvance(word) for word in ("Photon", "counts")
        )
        graph_height = max(72, caption_word + 8)
        header = self.histogram_content_top()
        minimum_row = title_height + _GRAPH_TOP_GAP + graph_height + footer
        bare_minimum = header + minimum_row
        legend_height, minimum_legend = self._layout_legend(
            painter, series, header, self.height() - bare_minimum
        )
        required = QSize(
            self._controls_min_width, bare_minimum + minimum_legend
        )
        if required != self._required_size:
            self._required_size = required
            self._minimum_timer.start(0)
        return header + legend_height, minimum_row, footer

    def _layout_graph_grid(
        self, count: int, top: int, minimum_row: int
    ) -> tuple[int, int]:
        """Give the graph rows their own scrollable viewport."""
        scrollbar = self._graph_scrollbar
        height = max(0, self.height() - top)
        width = self.width()
        columns, row_height, content_height = _grid_dimensions(
            count, width, height, minimum_row
        )
        if content_height > height:
            scrollbar_width = scrollbar.sizeHint().width()
            width = max(0, width - scrollbar_width - 4)
            columns, row_height, content_height = _grid_dimensions(
                count, width, height, minimum_row
            )
            scrollbar.setGeometry(width + 4, top, scrollbar_width, height)
        self.graph_viewport = QRectF(0, top, width, height)
        scrollbar.setRange(0, max(0, content_height - height))
        scrollbar.setPageStep(height)
        scrollbar.setVisible(scrollbar.maximum() > 0)
        return columns, row_height

    def _layout_legend(self, painter, series, top, available_height):
        """Keep one compact row with access to the full legend."""
        self._legend_entries = []
        if (
            not getattr(self, "numbered_roi_legend_visible", False)
            or not series
        ):
            self._legend_button.hide()
            return 0, 0

        painter.setFont(QFont("Arial", 8))
        metrics = painter.fontMetrics()
        right = self.width() - 16
        width = max(0, right - 16)
        rows = _histogram_legend_rows(series, metrics, width)
        row_height = max(18, metrics.height() + 4)
        button_size = self._legend_button.sizeHint().expandedTo(
            self._legend_button.minimumSize()
        )
        oversized = any(
            item_width > width for row in rows for _, item_width in row
        )
        expandable = len(rows) > 1 or oversized
        minimum = (
            max(row_height, button_size.height()) if expandable else row_height
        )
        compact = oversized or (
            expandable and available_height < len(rows) * row_height
        )
        self._legend_button.setVisible(compact)
        if compact:
            self._legend_entries = [
                (str(label), QColor(color))
                for row in rows
                for (label, _values, color), _item_width in row
            ]
            right -= button_size.width()
            self._legend_button.setGeometry(
                right, top, button_size.width(), minimum
            )
            right -= 6
            width = max(0, right - 16)
            rows = _histogram_legend_rows(series, metrics, width)[:1]
            if rows and rows[0][0][1] > width:
                rows = []
        _draw_histogram_legend(
            painter, rows, right, top, row_height, self.palette().windowText()
        )
        return (minimum if compact else len(rows) * row_height), minimum

    def _fill_legend_menu(self) -> None:
        self._legend_menu.clear()
        for label, color in self._legend_entries:
            swatch = QPixmap(12, 4)
            swatch.fill(color)
            self._legend_menu.addAction(QIcon(swatch), label)

    def _histogram_scope_2(self):
        owner = self._histogram_owner_2()
        active = getattr(
            getattr(owner, "image", None), "activated_rois", set()
        )
        if active:
            return "Activated ROIs"
        if len(self.series) == 1 and self.series[0][0].startswith("Pixel "):
            return self.series[0][0]
        return "All Pixels"

    def _paint_single_channel_histogram_2(self, _event):
        series = list(getattr(self, "series", ()) or ())
        key = self.reflection.graph_key(None, self.values.size)
        series = self.reflection.display_series(series, key)
        message = str(getattr(self, "message", "") or "")
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.palette().window())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        scope = self._histogram_scope_2()
        _draw_histogram_header_2(painter, self, scope)
        body_top, minimum_row, footer = self._plot_body(
            painter, series if not message else []
        )
        _columns, row_height = self._layout_graph_grid(
            1, body_top, minimum_row
        )
        top = body_top + _GRAPH_TOP_GAP
        bottom = body_top + row_height - footer
        if message or not series:
            painter.setPen(self.palette().windowText().color())
            painter.setFont(QFont("Arial", 9))
            painter.drawText(
                QRectF(
                    24,
                    top,
                    max(0, self.width() - 48),
                    max(0, bottom - top),
                ),
                Qt.AlignmentFlag.AlignCenter,
                message,
            )
            self._last_histogram_layout = {
                "header": "Pixel Photon-Arrival Histograms",
                "scope": scope,
                "state": "loading" if message else "empty",
                "message": message,
            }
            painter.end()
            return True
        left_edge = 12
        panel_width = max(80, self.width() - 24)
        left = left_edge + 80
        right = left_edge + panel_width - 10
        rectangle = QRectF(left, top, right - left, bottom - top)
        if not rectangle.isValid():
            painter.end()
            return True
        painter.fillRect(rectangle, Qt.GlobalColor.white)
        maximum = max(
            1,
            max(
                (
                    int(np.ceil(np.nanmax(np.asarray(entry[1]), initial=0)))
                    for entry in series
                    if np.asarray(entry[1]).size
                ),
                default=1,
            ),
        )
        log_bounds = (
            _histogram_log_bounds((entry[1] for entry in series), maximum)
            if self.logarithmic_scale
            else None
        )
        _draw_histogram_curves(
            painter,
            series,
            rectangle,
            maximum,
            self.logarithmic_scale,
            log_bounds=log_bounds,
            omitted=self.reflection.omitted(key),
        )
        representative = np.asarray(series[0][1]).reshape(-1)
        _draw_histogram_axes_2(
            painter,
            self,
            left_edge,
            rectangle,
            representative,
            maximum,
            log_bounds=log_bounds,
        )
        self.reflection.draw(
            painter,
            self.reflection.graph_key(None, representative.size),
            rectangle,
        )
        self.reflection.draw_repair(
            painter,
            key,
            rectangle,
            series,
            maximum,
            log_bounds,
        )
        self._last_histogram_layout = {
            "header": "Pixel Photon-Arrival Histograms",
            "scope": scope,
            "xAxis": self.histogram_x_axis_label(),
            "yAxis": "Photon counts",
            "panels": [
                {
                    "title": "",
                    "plotRect": [left, top, right, bottom],
                    "axisCenter": (left + right) / 2.0,
                    "titleCenter": (left + right) / 2.0,
                    "xLabelCenter": (left + right) / 2.0,
                }
            ],
        }
        painter.end()
        return True

    def _paint_multichannel_histograms_2(self, _event):
        panels = self.graph_panels()
        if not panels:
            return False
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.palette().window())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        scope = str(getattr(self, "multichannel_scope", "All Pixels"))
        _draw_histogram_header_2(painter, self, scope)
        count = len(panels)
        title_height = _TITLE_HEIGHT if count > 1 else 0
        body_top, minimum_row, footer = self._plot_body(
            painter, list(panels[0].get("series") or ()), title_height
        )
        columns, row_height = self._layout_graph_grid(
            count, body_top, minimum_row
        )
        layout_panels = self._draw_graph_rows(
            painter, panels, columns, row_height, title_height, footer
        )
        self._last_histogram_layout = {
            "header": "Pixel Photon-Arrival Histograms",
            "scope": scope,
            "xAxis": self.histogram_x_axis_label(),
            "yAxis": "Photon counts",
            "panels": layout_panels,
        }
        painter.end()
        return True

    def _draw_graph_rows(
        self, painter, panels, columns, row_height, title_height, footer
    ) -> list[dict]:
        """Paint visible rows and retain the whole grid's geometry."""
        viewport = self.graph_viewport
        painter.setClipRect(viewport)
        panel_width = (
            viewport.width() - 2 * _GRID_MARGIN - (columns - 1) * _COLUMN_GAP
        ) / columns
        row_origin = viewport.top() - self._graph_scrollbar.value()
        layout_panels = []
        for index, panel in enumerate(panels):
            row, column = divmod(index, columns)
            row_top = row_origin + row * (row_height + _ROW_GAP)
            top = row_top + title_height + _GRAPH_TOP_GAP
            bottom = row_top + row_height - footer
            left_edge = _GRID_MARGIN + column * (panel_width + _COLUMN_GAP)
            left = left_edge + min(80, panel_width * 0.45)
            right = left_edge + panel_width - min(10, panel_width * 0.1)
            rectangle = QRectF(left, top, right - left, bottom - top)
            title = " ".join(panel["title"].split()) if title_height else ""
            series = list(
                panel.get("series")
                or [("All pixels", panel["values"], panel["color"])]
            )
            if (
                rectangle.isValid()
                and row_top < viewport.bottom()
                and row_top + row_height > viewport.top()
            ):
                self._draw_channel_panel(
                    painter, panel, index, series, rectangle, left_edge, title
                )
            layout_panels.append(
                {
                    "title": title,
                    "xAxis": panel.get(
                        "x_axis_label", self.histogram_x_axis_label()
                    ),
                    "plotRect": [left, top, right, bottom],
                    "axisCenter": (left + right) / 2.0,
                    "titleCenter": (left + right) / 2.0,
                    "xLabelCenter": (left + right) / 2.0,
                    "photons": int(
                        panel["photons"]
                        if "photons" in panel
                        else np.nansum(series[0][1])
                    ),
                    "seriesLabels": [str(entry[0]) for entry in series],
                }
            )
        return layout_panels

    def _draw_channel_panel(
        self, painter, panel, index, series, rectangle, left_edge, title
    ) -> None:
        """Paint a graph with its own axes and reflection markers."""
        painter.fillRect(rectangle, Qt.GlobalColor.white)
        values = np.asarray(series[0][1]).reshape(-1)
        key = self.reflection.graph_key(panel, values.size, index)
        series = self.reflection.display_series(series, key)
        maximum = max(
            1,
            max(
                (
                    int(np.ceil(np.nanmax(np.asarray(entry[1]), initial=0)))
                    for entry in series
                    if np.asarray(entry[1]).size
                ),
                default=1,
            ),
        )
        log_bounds = (
            _histogram_log_bounds((entry[1] for entry in series), maximum)
            if self.logarithmic_scale
            else None
        )
        if title:
            painter.setFont(QFont("Arial", 9, QFont.Weight.DemiBold))
            painter.setPen(self.palette().windowText().color())
            painter.drawText(
                QRectF(
                    rectangle.left(),
                    rectangle.top() - _GRAPH_TOP_GAP - _TITLE_HEIGHT,
                    rectangle.width(),
                    _TITLE_HEIGHT,
                ),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine,
                painter.fontMetrics().elidedText(
                    title,
                    Qt.TextElideMode.ElideRight,
                    round(rectangle.width()),
                ),
            )
        _draw_histogram_curves(
            painter,
            series,
            rectangle,
            maximum,
            self.logarithmic_scale,
            log_bounds=log_bounds,
            omitted=self.reflection.omitted(key),
        )
        _draw_histogram_axes_2(
            painter,
            self,
            left_edge,
            rectangle,
            values,
            maximum,
            panel.get("x_axis_label"),
            log_bounds=log_bounds,
        )
        self.reflection.draw(painter, key, rectangle)
        self.reflection.draw_repair(
            painter, key, rectangle, series, maximum, log_bounds
        )

    def _histogram_plot__ordered_numbered_roi_legend_series_2(self):
        series = list(getattr(self, "series", ()))

        def sort_key(item):
            """Compute sort key."""
            label = str(item[0])
            try:
                return (0, int(label))
            except ValueError:
                return (1, label.casefold())

        return sorted(series, key=sort_key)

    def position_combine_rois_button(self):
        """Arrange graph controls without covering the plotted data."""
        (
            self.controls_bottom,
            self._controls_min_width,
            self.controls_left,
        ) = position_histogram_controls(self)

    def update_mosaic_graph_controls(self):
        """Offer tile separation only for a decoded mosaic."""
        self.separate_tiles_button.setVisible(
            any(
                panel.get("mosaic_pair_key")
                for panel in self.multichannel_panels or ()
            )
        )
        self.position_combine_rois_button()

    def graph_panels(self) -> list[dict]:
        """Return combined curves or separate tile graphs."""
        panels = []
        for index, panel in enumerate(self.multichannel_panels or ()):
            bins = len(panel["values"])
            if (panel.get("mosaic_arrival_bins") or 0) > bins:
                key = self.reflection.graph_key(panel, bins, index)
                panel = extend_mosaic_graph(
                    panel, self.reflection.omitted(key)
                )
            panels.append(panel)
        return (
            separated_mosaic_graphs(panels, self.hovered_mosaic_tile)
            if self.separate_tiles_button.isChecked()
            else combined_mosaic_graphs(panels)
        )

    channel_owner: WorkspaceState
    combine_rois_button: QAbstractButton
    multichannel_panels: list[dict] | None
    message: str
    series: list[tuple[str, np.ndarray, QColor]]
    summary: str
    title: str

    def __init__(self):
        self.initialize_histogram_plot()
        self.series = []
        self.multichannel_panels = None
        self.hovered_mosaic_tile: int | None = None
        self.separate_tiles_button = TextButton(
            "Separate graphs by tile", self
        )
        self.separate_tiles_button.setObjectName("separateTileGraphsButton")
        self.separate_tiles_button.setCheckable(True)
        self.separate_tiles_button.setToolTip(
            "Show a separate photon-arrival graph for each mosaic tile"
        )
        self.separate_tiles_button.hide()
        connect_signal(
            self.separate_tiles_button.toggled, self._tile_view_changed
        )
        self.log_scale_button = TextButton("Log scale", self)
        self.log_scale_button.setObjectName("logScaleButton")
        self.log_scale_button.setToolTip(
            "Display Photon counts on a logarithmic y-axis; "
            "zero-count bins are omitted. Uncheck for a linear y-axis."
        )
        self.log_scale_button.setCheckable(True)
        connect_signal(
            self.log_scale_button.toggled, lambda _checked: self.update()
        )
        self.reflection = ReflectionMarkers(self)
        self._legend_entries: list[tuple[str, QColor]] = []
        self._legend_button = QToolButton(self)
        self._legend_button.setObjectName("roiLegendButton")
        self._legend_button.setText("ROI legend")
        fit_text_button(self._legend_button)
        self._legend_button.setToolTip("Show the full ROI color legend")
        self._legend_button.setPopupMode(
            QToolButton.ToolButtonPopupMode.InstantPopup
        )
        self._legend_menu = QMenu(self._legend_button)
        connect_signal(self._legend_menu.aboutToShow, self._fill_legend_menu)
        self._legend_button.setMenu(self._legend_menu)
        self._legend_button.hide()
        self.position_combine_rois_button()

    def set_histogram(
        self,
        values=None,
        title="Pixel arrival histogram",
        summary="",
        *,
        preserve_reflection=False,
    ):
        """Compute set histogram."""
        if not preserve_reflection:
            self.reflection.clear()
        self._histogram_plot_set_histogram_3(values, title, summary)
        array = count_array(values if values is not None else [])
        self.all_pixel_values = array
        self.series = [(title, array, QColor("#1769AA"))] if array.size else []
        self.hovered_mosaic_tile = None
        self.update_mosaic_graph_controls()

    def set_message(self, message):
        """Compute set message."""
        self.reflection.clear()
        self._histogram_plot_set_message_3(message)
        self.all_pixel_values = self.values
        self.series = []

    def paintEvent(self, event):  # noqa: N802
        """Compute paint event."""
        self.reflection.begin_frame()
        self.position_combine_rois_button()
        if self._paint_multichannel_histograms_2(event):
            return
        if self._paint_single_channel_histogram_2(event):
            return

    def set_series(self, series, title="Pixel arrival histogram", summary=""):
        """Compute set series."""
        prepared = []
        for label, values, color in series:
            array = count_array(values)
            prepared.append((str(label), array, QColor(color)))
        self.series = prepared
        self.values = (
            prepared[0][1] if prepared else np.array([], dtype=np.uint64)
        )
        self.title = str(title)
        self.summary = str(summary)
        self.message = ""
        self.update()

    def _ordered_numbered_roi_legend_series(self):
        series = list(getattr(self, "series", ()))

        def sort_key(item):
            """Compute sort key."""
            label = str(item[0])
            try:
                return (0, int(label))
            except ValueError:
                return (1, label.casefold())

        return sorted(series, key=sort_key)

    def resizeEvent(self, event):  # noqa: N802
        """Compute resize event."""
        QWidget.resizeEvent(self, event)
        self.position_combine_rois_button()

    def _tile_view_changed(self, _checked: bool) -> None:
        self._graph_scrollbar.setValue(0)
        self.update()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        """Scroll graph rows when the pointer is over their viewport."""
        if self._graph_scrollbar.isVisible() and self.graph_viewport.contains(
            event.position()
        ):
            self._graph_scrollbar.wheelEvent(event)
            return
        super().wheelEvent(event)
