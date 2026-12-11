"""Navigator matrices through production preview workers."""

# Tests inspect the panel data behind the matrix viewer.
# pylint: disable=protected-access

from pathlib import Path
from threading import Event

import numpy as np
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QFileDialog, QMessageBox
from pytestqt.qtbot import QtBot

from leica_flim_converter import gui_workspace_preview
from leica_flim_converter.catalog import scan_lif
from leica_flim_converter.dataset import DatasetInfo
from leica_flim_converter.gui import MainWindow
from leica_flim_converter.gui_ics_dialog import IcsExportDialog
from leica_flim_converter.gui_intensity_levels import render_intensity
from leica_flim_converter.gui_models import required_table_item
from leica_flim_converter.gui_mosaic import TILE_CANCELLED, TILE_ERROR
from leica_flim_converter.gui_workers import DecodeWorker
from leica_flim_converter.linked_intensity import read_intensity_plane
from tests.mosaic_fixture import mosaic_lif
from tests.multichannel_mosaic_fixture import (
    MosaicSpec,
    multichannel_mosaic_lif,
)
from tests.test_mosaic import _SPARSE_CELLS, _edit_header
from tests.test_reference_science import example_path


def _open_mosaic(
    source: Path, name: str, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> MainWindow:
    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileNames",
        lambda *args: ([str(source)], "LIF files (*.lif)"),
    )
    window = MainWindow()
    qtbot.addWidget(window)
    window.resize(1650, 1080)
    window.show()
    window.open_button.click()
    qtbot.waitUntil(lambda: window.scan_worker is None, timeout=30000)
    items = [
        window.block_list.item(row)
        for row in range(window.block_list.count())
        if isinstance(
            d := window.block_list.item(row).data(Qt.ItemDataRole.UserRole),
            DatasetInfo,
        )
        and d.acquisition_name == name
    ]
    assert len(items) == 1
    window.select_block(items[0])
    qtbot.waitUntil(lambda: window.decode_worker is None, timeout=120000)
    return window


def _check_graph_toggle(window: MainWindow) -> None:
    """The default pools bins; separation only changes presentation."""
    plot = window.histogram
    button = plot.separate_tiles_button
    panels = list(plot.multichannel_panels or ())
    assert button.isVisible() and button.isEnabled()
    assert not button.isChecked()
    assert button.text() == "Separate graphs by tile"
    assert not button.geometry().intersects(
        window.combine_rois_checkbox.geometry()
    )
    graphs = plot.graph_panels()
    assert len(graphs) == 1
    expected = np.sum(
        [panel["values"] for panel in panels], axis=0, dtype=np.uint64
    )
    np.testing.assert_array_equal(graphs[0]["series"][0][1], expected)
    assert graphs[0]["photons"] == int(expected.sum())
    plot.repaint()
    assert len(plot._last_histogram_layout["panels"]) == 1
    plot.log_scale_button.click()
    assert plot.logarithmic_scale
    np.testing.assert_array_equal(
        plot.graph_panels()[0]["series"][0][1], expected
    )
    button.click()
    plot.repaint()
    assert len(plot._last_histogram_layout["panels"]) == 4
    assert plot.logarithmic_scale
    assert plot.graph_panels() == panels
    assert window.decode_worker is None
    button.click()
    plot.repaint()
    assert len(plot._last_histogram_layout["panels"]) == 1
    assert plot.logarithmic_scale
    plot.log_scale_button.setChecked(False)


@pytest.mark.parametrize(
    ("multiple_pairs", "outcome"),
    [
        (False, "ready"),
        (True, "ready"),
        (False, "cancel"),
        (True, "cancel"),
        (False, "fail"),
        (True, "fail"),
        (False, "fail_then_cancel"),
    ],
)
def test_mosaic_displays_tiles_before_completion(
    tmp_path, qtbot, monkeypatch, multiple_pairs, outcome
):
    """Inspect the grid while real workers wait on later tiles."""
    source = tmp_path / "progressive.lif"
    if multiple_pairs:
        multichannel_mosaic_lif(source, MosaicSpec())
        name = "Synthetic multichannel mosaic"
    else:
        mosaic_lif(source, cells=_SPARSE_CELLS)
        name = "Mosaic"
    window = _open_mosaic(source, name, qtbot, monkeypatch)
    started, release = (Event(), Event()), (Event(), Event())
    first_pair = window.datasets[0].pair_key

    class PausedDecode(DecodeWorker):
        """Pause the second and third tiles during inspection."""

        def run(self) -> None:
            if self.dataset.tile_index in (1, 2):
                index = self.dataset.tile_index - 1
                started[index].set()
                failed = (
                    index == 0
                    and self.dataset.pair_key == first_pair
                    and outcome in ("fail", "fail_then_cancel")
                )
                if not release[index].wait(15) or failed:
                    self._complete(None, "Unreadable tile")
                    return
            super().run()

    monkeypatch.setattr(gui_workspace_preview, "DecodeWorker", PausedDecode)
    if multiple_pairs:
        window.pair_selector.set_selection(d.key for d in window.datasets)
    else:
        window.event_flags.raw_first.click()
    try:
        sequence = window._multichannel_sequence
        image = window.image.image
        assert sequence is not None and image is not None
        slots = list(window.image.mosaic_slots.values())
        cells = [
            (slot["composite_x"], slot["composite_y"], slot["header_height"])
            for slot in slots
        ]
        assert len(cells) == (16 if multiple_pairs else 3)
        background = QColor("#080b0d")
        qtbot.waitUntil(started[0].is_set)
        assert window.decode_worker is not None
        assert window.image.image is image
        assert "1 of" in window.image_title.text()
        assert not window.image.isEnabled()
        assert window.histogram.multichannel_panels is None
        _assert_loaded_cells(image, cells, 1, background)
        if outcome == "cancel":
            window.cancel_button.click()
        release[0].set()
        if outcome == "ready":
            qtbot.waitUntil(started[1].is_set)
            assert window.image.image is image
            _assert_loaded_cells(image, cells, 2, background)
            _assert_shared_contrast(image, sequence["panels"])
        elif outcome.startswith("fail"):
            qtbot.waitUntil(started[1].is_set)
            assert slots[1]["status"] == TILE_ERROR
            assert "status" not in slots[2]
            assert window.decode_worker is not None
            if outcome == "fail_then_cancel":
                window.cancel_button.click()
    finally:
        for gate in release:
            gate.set()
    qtbot.waitUntil(lambda: window.decode_worker is None, timeout=30000)
    assert window.image.isEnabled()
    assert window._multichannel_sequence is None
    assert window.image.image is not None
    assert window.image.image.size() == image.size()
    assert window.histogram.multichannel_panels is not None
    expected = {
        "ready": [None] * len(cells),
        "cancel": [None] + [TILE_CANCELLED] * (len(cells) - 1),
        "fail": [None, TILE_ERROR] + [None] * (len(cells) - 2),
        "fail_then_cancel": [None, TILE_ERROR, TILE_CANCELLED],
    }[outcome]
    assert [slot.get("status") for slot in slots] == expected
    assert len(window.histogram.multichannel_panels) == expected.count(None)
    _assert_shared_contrast(window.image.image, sequence["panels"])
    if outcome != "ready":
        _assert_partial_tile_inspection(window, cells)
        assert window.status_label.text().startswith(
            "Decoding cancelled"
            if outcome in ("cancel", "fail_then_cancel")
            else f"{len(cells) - 1} of {len(cells)} tile views ready"
        )
    if outcome.startswith("fail"):
        assert "Unreadable tile" in window.status_label.toolTip()


def _assert_partial_tile_inspection(window, cells):
    """Check hover, ROI and contrast after a partial load."""
    panels = window._multichannel_channel_panels
    assert panels
    first = panels[0]
    contrast = window.image.contrast
    x, y = first["composite_x"], first["composite_y"] + first["header_height"]
    plot = window.histogram
    assert window.show_channel_pixel(x, y)
    np.testing.assert_array_equal(
        plot.multichannel_panels[0]["series"][0][1], first["cube"].pixel(0, 0)
    )
    missing_x, missing_y, header = cells[1]
    assert window.show_channel_pixel(missing_x, missing_y + header)
    assert plot.multichannel_scope == "All Pixels"
    roi = (
        x,
        y,
        x + first["dataset"].width,
        y + first["dataset"].height,
    )
    window.image.rois = [roi]
    window.image.activated_rois = {0}
    window._refresh_roi_histogram()
    np.testing.assert_array_equal(
        plot.multichannel_panels[0]["series"][0][1], first["values"]
    )
    window.clear_roi()
    contrast.white_level = 50.0
    before = window.image.image.size()
    contrast.render_image()
    assert window.image.image.size() == before
    _assert_partial_reflection(window, first, before)
    with_labels = window.image.grab().toImage()
    slots = window.image.mosaic_slots
    try:
        window.image.mosaic_slots = {}
        assert window.image.grab().toImage() != with_labels
    finally:
        window.image.mosaic_slots = slots


def _assert_partial_reflection(window, first, size):
    """Apply and remove a reflection filter with missing tiles."""
    plot = window.histogram
    markers = plot.reflection
    cube = first["cube"]
    key = markers.graph_key(plot.multichannel_panels[0], cube.counts.shape[0])
    markers.regions[key] = (2.0, 5.0)
    markers.regions_changed.emit()
    markers.changed.emit()
    checkbox = window.reflection_filter.checkbox
    assert checkbox.isEnabled()
    checkbox.click()
    assert np.isnan(first["cube"].counts[2:6]).all()
    assert window.image.image.size() == size
    checkbox.click()
    assert first["cube"] is cube
    assert window.image.image.size() == size


@pytest.mark.parametrize("cancelled", [True, False])
def test_mosaic_with_no_decoded_tiles(tmp_path, qtbot, monkeypatch, cancelled):
    """Retain a labelled grid even if no tile can be inspected."""
    source = mosaic_lif(tmp_path / "empty-preview.lif", cells=_SPARSE_CELLS)
    window = _open_mosaic(source, "Mosaic", qtbot, monkeypatch)
    worker_class = gui_workspace_preview.DecodeWorker

    class UnavailableTile(DecodeWorker):
        """Use the worker callback for cancellation and errors."""

        def run(self) -> None:
            if cancelled:
                self.cancel_event.wait(15)
            self._complete(None, "Unreadable tile")

    monkeypatch.setattr(gui_workspace_preview, "DecodeWorker", UnavailableTile)
    window.event_flags.raw_first.click()
    if cancelled:
        window.cancel_button.click()
    qtbot.waitUntil(lambda: window.decode_worker is None)
    assert window.image.image is not None
    assert window.histogram.multichannel_panels is None
    assert window.histogram.summary == "No decoded tiles to inspect"
    status = TILE_CANCELLED if cancelled else TILE_ERROR
    assert all(
        slot["status"] == status for slot in window.image.mosaic_slots.values()
    )
    assert len(window.status_label.toolTip().splitlines()) == (
        0 if cancelled else len(_SPARSE_CELLS)
    )
    monkeypatch.setattr(gui_workspace_preview, "DecodeWorker", worker_class)
    window.event_flags.raw_all.click()
    qtbot.waitUntil(lambda: window.decode_worker is None)
    assert len(window._multichannel_channel_panels or ()) == len(_SPARSE_CELLS)
    assert all(
        "status" not in slot for slot in window.image.mosaic_slots.values()
    )


def _assert_loaded_cells(image, cells, count, background):
    for index, (x, y, header) in enumerate(cells):
        assert (image.pixelColor(x, y + header) != background) == (
            index < count
        )


def _assert_shared_contrast(image, panels):
    """Compare painted tiles with a pooled-pixel percentile oracle."""
    by_pair = {}
    for panel in panels:
        by_pair.setdefault(panel["dataset"].pair_key, []).append(panel)
    for tiles in by_pair.values():
        population = np.concatenate(
            [tile["intensity"].ravel() for tile in tiles]
        )
        low, high = map(float, np.percentile(population, (0, 99.8)))
        for tile in tiles:
            expected = render_intensity(tile["intensity"], low, high)
            actual = image.copy(
                tile["composite_x"],
                tile["composite_y"] + tile["header_height"],
                expected.width(),
                expected.height(),
            )
            assert actual == expected.convertToFormat(actual.format())


@pytest.mark.parametrize(
    "real", [False, pytest.param(True, marks=pytest.mark.real_data)]
)
def test_mosaic_matrix(
    tmp_path: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, real: bool
) -> None:
    """Show correct cells and keep a bottom-row ROI on its own tile."""
    source = (
        example_path("HCC1954 mS3-mitoPyr-ShadowR.lif")
        if real
        else mosaic_lif(tmp_path / "tiles.lif")
    )
    if source is None:
        pytest.skip("Optional Navigator mosaic is unavailable")
    window = _open_mosaic(
        source, "R1 (4)" if real else "Mosaic", qtbot, monkeypatch
    )
    panels = window._multichannel_channel_panels
    assert panels is not None and len(panels) == 4
    assert [panel["dataset"].tile_index for panel in panels] == [0, 1, 3, 2]
    assert len({panel["cube"].source_dataset_key for panel in panels}) == 4
    assert len({panel["composite_x"] for panel in panels}) == 2
    assert len({panel["composite_y"] for panel in panels}) == 2
    assert "2 x 2 tiles" in window.fields["Dimensions"].text()
    assert not window.plane_controls.isVisible()
    _check_graph_toggle(window)
    if real:
        assert [
            panel["events"] + panel["cube"].overflow_events for panel in panels
        ] == [
            9167961,
            16303227,
            12144951,
            10354944,
        ]
        target = Path("validation_artifacts/screenshots/mosaic-R1-4.png")
        target.parent.mkdir(parents=True, exist_ok=True)
        qtbot.wait(100)
        assert window.grab().save(str(target))
        window.histogram.separate_tiles_button.click()
        assert window.grab().save(
            str(target.with_name("mosaic-R1-4-separate-graphs.png"))
        )
        window.histogram.separate_tiles_button.click()
    else:
        layout = window.image.multichannel_mirror_layout[2]
        window.show_pixel(layout["x"], layout["header"])
        rendered = list(window.histogram.multichannel_panels or ())
        assert [
            int(np.asarray(panel["series"][0][1]).sum()) for panel in rendered
        ] == [0, 0, 24, 0]
        assert (
            int(window.histogram.graph_panels()[0]["series"][0][1].sum()) == 24
        )
        window.image.rois = [
            (
                layout["x"],
                layout["header"],
                layout["x"] + layout["width"],
                layout["header"] + layout["height"],
            )
        ]
        window.image.roi_colors = [QColor("#38bdf8")]
        window.image.activated_rois = {0}
        window._refresh_roi_histogram()
        rendered = list(window.histogram.multichannel_panels or ())
        sums = [
            int(np.asarray(panel["series"][0][1]).sum()) for panel in rendered
        ]
        assert sums == [0, 0, 144, 0]
        assert (
            int(window.histogram.graph_panels()[0]["series"][0][1].sum())
            == 144
        )
        assert (
            window.image.mirrored_roi_rectangles(window.image.rois[0])[0] == 2
        )
        assert not window.image.mirrored_roi_rectangles(window.image.rois[0])[
            1
        ]
        # Keep a region spanning multiple tiles on filter changes.
        assert window.image.image is not None
        window.image.rois = [
            (0, 0, window.image.image.width(), window.image.image.height())
        ]
        original = window.image.rois[0]
        window._refresh_roi_histogram()
        window.event_flags.raw_first.click()
        qtbot.waitUntil(lambda: window.decode_worker is None, timeout=30000)
        np.testing.assert_allclose(window.image.rois[0], original)
        rendered = list(window.histogram.multichannel_panels or ())
        assert [
            int(np.asarray(panel["series"][0][1]).sum()) for panel in rendered
        ] == [36, 72, 144, 108]
        assert (
            int(window.histogram.graph_panels()[0]["series"][0][1].sum())
            == 360
        )


def test_sparse_mosaic_display(
    tmp_path: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Show empty cells without giving them pixel histograms."""
    window = _open_mosaic(
        mosaic_lif(tmp_path / "tiles.lif", cells=_SPARSE_CELLS),
        "Mosaic",
        qtbot,
        monkeypatch,
    )
    panels = window._multichannel_channel_panels
    assert panels is not None and len(panels) == 3
    assert "3 tiles in a 4 x 3 grid" in window.fields["Dimensions"].text()
    assert "photons across 3 tiles" in window.status_label.text()
    image = window.image.image
    assert image is not None
    x, y = panels[0]["composite_x"], panels[0]["header_height"]
    empty_x, empty_y = x + 3 + 4, y + 2 + 4
    assert image.pixelColor(empty_x, empty_y) == QColor("#080b0d")
    assert window.show_channel_pixel(x, y)
    assert window.histogram.multichannel_scope == "Tile 1, 1: pixel (0, 0)"
    assert window.show_channel_pixel(empty_x, empty_y)
    assert window.histogram.hovered_mosaic_tile is None
    assert window.histogram.multichannel_scope == "All Pixels"


@pytest.mark.real_data
def test_navigator_applies_recorded_tile_pixel_orientation(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Render each tile in Leica's coordinates and recorded cell."""
    source = example_path("KP_TFP-Laconic-ShadowY-Myc_1stSort_DMEM_wFBS.lif")
    if source is None:
        pytest.skip("Optional 4-by-4 Navigator mosaic is unavailable")
    window = _open_mosaic(source, "R 1", qtbot, monkeypatch)
    panels = window._multichannel_channel_panels
    assert panels is not None
    assert [panel["dataset"].tile_index for panel in panels] == [
        0,
        1,
        2,
        3,
        7,
        6,
        5,
        4,
        8,
        9,
        10,
        11,
        15,
        14,
        13,
        12,
    ]
    composite = window.image.image
    assert composite is not None
    tile_width = panels[0]["dataset"].width
    gap = max(4, tile_width // 128)
    gap_strip = QImage(tile_width, gap, composite.format())
    gap_strip.fill(QColor("#080b0d"))
    contrast = window.image.contrast
    low, high = (
        contrast.distributions[0].quantile(value)
        for value in contrast.levels[0]
    )
    for panel in panels:
        dataset, cube = panel["dataset"], panel["cube"]
        assert cube.spatial_transform == "rotate_90_clockwise"
        assert cube.spatial_alignment_confirmed
        assert cube.spatial_orientation_warning is None
        reference = read_intensity_plane(dataset, 0)
        assert reference is not None
        projection = cube.intensity
        assert np.corrcoef(projection.ravel(), reference.ravel())[0, 1] > 0.997
        x = panel["composite_x"]
        y = panel["composite_y"] + panel["header_height"]
        if panel["composite_y"]:
            assert composite.copy(x, y - gap, tile_width, gap) == gap_strip
        rendered = composite.copy(
            x,
            y,
            dataset.width,
            dataset.height,
        )
        assert rendered == render_intensity(
            projection, low, high
        ).convertToFormat(composite.format())


def test_mosaic_orientation_warning_survives_composition(
    tmp_path: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the warning visible after the final tile loads."""
    source = _edit_header(
        mosaic_lif(tmp_path / "tiles.lif"),
        "<Format>LMSRAW</Format>",
        "<Format>LMSRAW</Format><SwapImageXY>true</SwapImageXY>",
    )
    window = _open_mosaic(source, "Mosaic", qtbot, monkeypatch)
    assert window.status_label.text().startswith("Orientation warning.")
    assert "metadata is incomplete or invalid" in window.status_label.text()
    panels = window._multichannel_channel_panels
    assert panels is not None and len(panels) == 4
    assert all(
        panel["cube"].spatial_transform == "identity" for panel in panels
    )


def test_matrix_time_depth_detectors_and_rois(
    tmp_path: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Navigate T/Z and mirror ROIs only to the same spatial tile."""
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
    )
    window = _open_mosaic(
        mosaic_lif(tmp_path / "tiles.lif", times=2, depths=2, channels=2),
        "Mosaic",
        qtbot,
        monkeypatch,
    )
    window.pair_selector.set_selection(
        dataset.key for dataset in window.datasets
    )
    qtbot.waitUntil(lambda: window.decode_worker is None, timeout=30000)
    assert window.plane_controls.isVisible()
    assert window.plane_combo.count() == 5  # Four T/Z planes and overview.
    window.plane_combo.setCurrentIndex(window.plane_combo.findData(3))
    qtbot.waitUntil(lambda: window.decode_worker is None, timeout=30000)
    assert window.plane_combo.currentText() == "t002_z002"
    panels = window._multichannel_channel_panels
    assert panels is not None and len(panels) == 8
    assert len({panel["composite_x"] for panel in panels}) == 4
    assert len({panel["composite_y"] for panel in panels}) == 2
    assert len(window.histogram.graph_panels()) == 2
    for graph, start in zip(
        window.histogram.graph_panels(), (0, 4), strict=True
    ):
        np.testing.assert_array_equal(
            graph["values"],
            np.sum(
                [panel["values"] for panel in panels[start : start + 4]],
                axis=0,
                dtype=np.uint64,
            ),
        )
    for panel in panels:
        dataset = panel["dataset"]
        assert dataset.tile_index is not None
        assert panel["events"] == 36 * (
            dataset.tile_index + 3 + dataset.channel_index
        )
    layout = window.image.multichannel_mirror_layout[2]
    window.image.rois = [
        (
            layout["x"],
            layout["header"],
            layout["x"] + layout["width"],
            layout["header"] + layout["height"],
        )
    ]
    window.image.roi_colors = [QColor("#38bdf8")]
    window.image.activated_rois = {0}
    window._refresh_roi_histogram()
    rendered = list(window.histogram.multichannel_panels or ())
    assert [int(np.asarray(p["series"][0][1]).sum()) for p in rendered] == [
        0,
        0,
        216,
        0,
        0,
        0,
        252,
        0,
    ]
    assert [
        int(graph["series"][0][1].sum())
        for graph in window.histogram.graph_panels()
    ] == [216, 252]
    window.histogram.separate_tiles_button.click()
    assert len(window.histogram.graph_panels()) == 8
    assert [
        index
        for index, _roi in window.image.mirrored_roi_rectangles(
            window.image.rois[0]
        )[1]
    ] == [6]
    window.pair_selector.set_selection([window.datasets[1].key])
    qtbot.waitUntil(lambda: window.decode_worker is None, timeout=30000)
    assert window.current_plane == 3
    assert window.image.activated_rois == {0}
    assert window.histogram.separate_tiles_button.isChecked()
    assert len(window.histogram.graph_panels()) == 4
    rendered = list(window.histogram.multichannel_panels or ())
    assert [int(np.asarray(p["series"][0][1]).sum()) for p in rendered] == [
        0,
        0,
        252,
        0,
    ]
    window.clear_data()
    assert not window.histogram.separate_tiles_button.isVisible()


def test_combined_graph_roi_union(
    tmp_path: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pool ROIs across cells, counting shared pixels once."""
    window = _open_mosaic(
        mosaic_lif(tmp_path / "tiles.lif"), "Mosaic", qtbot, monkeypatch
    )
    first = window.image.multichannel_mirror_layout[0]
    assert window.image.image is not None
    window.image.rois = [
        (
            first["x"],
            first["header"],
            first["x"] + first["width"],
            first["header"] + first["height"],
        ),
        (0, 0, window.image.image.width(), window.image.image.height()),
    ]
    window.image.roi_colors = [QColor("#38bdf8"), QColor("#ff00ff")]
    window.image.activated_rois = {0, 1}
    window._refresh_roi_histogram()
    assert [
        int(values.sum())
        for _label, values, _color in window.histogram.graph_panels()[0][
            "series"
        ]
    ] == [36, 360]
    window.combine_rois_checkbox.click()
    graphs = window.histogram.graph_panels()
    assert len(graphs) == 1 and len(graphs[0]["series"]) == 1
    assert int(graphs[0]["series"][0][1].sum()) == 360
    window.histogram.separate_tiles_button.click()
    assert [
        int(graph["series"][0][1].sum())
        for graph in window.histogram.graph_panels()
    ] == [36, 72, 144, 108]
    window.histogram.separate_tiles_button.click()
    assert window.combine_rois_checkbox.isChecked()
    assert int(window.histogram.graph_panels()[0]["series"][0][1].sum()) == 360


def test_mosaic_export_preflight(tmp_path: Path, qtbot: QtBot) -> None:
    """Split export stays available when integration is declined."""
    dataset = scan_lif(mosaic_lif(tmp_path / "tiles.lif"))[0]
    dialog = IcsExportDialog([dataset], {})
    qtbot.addWidget(dialog)
    assert required_table_item(dialog.table, 1, 9).text() == "Ready"
    dialog.dimension_mode.setCurrentIndex(
        dialog.dimension_mode.findData("integrate")
    )
    assert required_table_item(dialog.table, 1, 9).text() == "Failed"
    assert (
        "keep tiles separate"
        in required_table_item(dialog.table, 1, 9).toolTip()
    )
    assert not (
        required_table_item(dialog.table, 1, 0).flags()
        & Qt.ItemFlag.ItemIsUserCheckable
    )
    dialog.dimension_mode.setCurrentIndex(
        dialog.dimension_mode.findData("split")
    )
    assert required_table_item(dialog.table, 1, 9).text() == "Ready"
    assert (
        required_table_item(dialog.table, 1, 0).flags()
        & Qt.ItemFlag.ItemIsUserCheckable
    )
