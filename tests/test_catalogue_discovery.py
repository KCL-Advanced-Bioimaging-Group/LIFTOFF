"""LIF variants through catalogue and decoding entry points."""

import struct
from pathlib import Path

import numpy as np
import pytest

import lif_flim_forensics as lif
from leica_flim_converter.catalog import scan_lif
from leica_flim_converter.event_flags import RAW_FIRST_PHOTONS
from leica_flim_converter.gui_workers import DecodeWorker, ScanWorker
from leica_flim_converter.ics_export import IcsExportOptions, export_ics_blocks
from leica_flim_converter.native_decoder import decode_histogram_plane
from leica_flim_converter.ptu_export import export_ptu_blocks
from leica_flim_converter.spatial_metadata import spatial_calibration
from leica_flim_converter.timing import require_calibration
from tests.compressed_fixture import _container
from tests.mosaic_fixture import mosaic_lif
from tests.sequence_fixture import _record
from tests.test_mosaic import _edit_header
from tests.test_mosaic_gui import _open_mosaic


def _legacy_lif(
    path: Path,
    second_timing: str = "",
    *,
    second_y: str = "2",
    first_row: bytes = b"\xa8\x02\x81",
) -> Path:
    payload = _container([first_row, b"\xa8\x03\x81"])
    entries = []
    for index, (timing, height) in enumerate(
        (
            (
                "<ClockPeriod>1.25e-10</ClockPeriod>"
                "<LaserPulseFrequency>40000000</LaserPulseFrequency>",
                "2",
            ),
            (second_timing, second_y),
        ),
        1,
    ):
        entries.append(
            f'<Element Name="Acquisition {index}"><Data>{timing}</Data>'
            '<Children><Element Name="Photon stream"><Data><Image>'
            "<ImageDescription><Dimensions>"
            '<DimensionDescription DimID="1" NumberOfElements="1"/>'
            f'<DimensionDescription DimID="2" NumberOfElements="{height}"/>'
            "</Dimensions></ImageDescription></Image></Data>"
            f"<Memory Size='{len(payload)}' "
            f"MemoryBlockID = 'MemBlock_{index}'/>"
            "</Element></Children></Element>"
        )
    xml = (
        "<LMSDataContainerHeader>"
        + "".join(entries)
        + "</LMSDataContainerHeader>"
    ).encode("utf-16le")
    path.write_bytes(
        struct.pack("<IIBI", 112, 5 + len(xml), 42, len(xml) // 2)
        + xml
        + _record(1, payload)
        + _record(2, payload)
    )
    return path


@pytest.mark.parametrize(
    "field",
    (
        "",
        "<ClockPeriod>unknown</ClockPeriod>",
        "<ClockPeriod>1e-10</ClockPeriod><ClockPeriod>2e-10</ClockPeriod>",
    ),
)
def test_unnamed_compressed_timing_stays_local(tmp_path, field):
    """Discover the signature and resolve timing only in its owner."""
    first, second = scan_lif(_legacy_lif(tmp_path / "two.lif", field))
    assert require_calibration(first) == (1.25e-10, 4e7)
    assert second.storage_format == "compressed"
    assert second.repetition_storage_model == "frame-repeat-rows"
    with pytest.raises(ValueError, match="ClockPeriod.*LaserPulseFrequency"):
        require_calibration(second)
    assert second.acquisition_timing is not None
    assert (second.acquisition_timing.clock.source is not None) == bool(field)


def test_damaged_dimension_does_not_discard_valid_acquisition(tmp_path):
    """Retain a good acquisition alongside a malformed dimension."""
    first, second = scan_lif(
        _legacy_lif(tmp_path / "two.lif", second_y="unknown")
    )
    assert decode_histogram_plane(first, 0, bins=8).events == 2
    assert "Invalid Y dimension" in second.dimension_status
    assert second.repetition_storage_model == "unresolved"
    assert not second.width and not second.height


def test_compressed_preview_keeps_uncalibrated_arrivals(tmp_path, qtbot):
    """Retain arrivals beyond the eight-bit LMSRAW range."""
    file = _legacy_lif(
        tmp_path / "arrival-indices.lif",
        first_row=b"\xa8\xc2\x07\x04\x81",
    )
    dataset = scan_lif(file)[1]
    worker = DecodeWorker(dataset, 1, 0)
    with qtbot.waitSignal(worker.completed) as result:
        worker.start()
    cube, error = result.args
    assert not error
    assert cube.arrival_index_only and cube.time_grid is None
    assert cube.counts.shape == (268, 2, 1)
    assert cube.counts[263, 0, 0] == cube.counts[267, 0, 0] == 1
    assert cube.counts[3, 1, 0] == 1
    assert cube.events == 3 and cube.overflow_events == 0
    for output in (
        export_ics_blocks([dataset], tmp_path, IcsExportOptions(bins=None))[0],
        export_ptu_blocks([dataset], tmp_path)[0],
    ):
        assert output["status"] == "failed"
        assert "arrival clock" in output["error"]


def _encoded_mosaic_file(path: Path) -> Path:
    """Write a mosaic with two different last occupied arrival bins."""
    payload = _container(
        [b"\xa8\x01\x02\x81", b"\xa8\x01\xc2\x04\x01\x02\x81"]
    )
    dimensions = "".join(
        f"<Dimension><DimensionIdentifier>{axis}</DimensionIdentifier>"
        f"<Size>{size}</Size></Dimension>"
        for axis, size in (("X", 1), ("Y", 1), ("S", 2))
    )
    stages, tiles = "", ""
    for column, x in enumerate((0, 1e-5)):
        stages += (
            f"<StagePositions><X>{x}</X><Y>0</Y><Z>0</Z></StagePositions>"
        )
        tiles += (
            f'<Tile FieldX="{column}" FieldY="0" '
            f'PosX="{x}" PosY="0" PosZ="0"/>'
        )
    xml = (
        '<LMSDataContainerHeader><Element Name="Encoded mosaic"><Data><Image>'
        f'<Attachment Name="TileScanInfo">{tiles}</Attachment></Image></Data>'
        '<Children><Element Name="Photon stream"><Data><RawData>'
        f"<Format>LMSCOMPRESSED</Format><Dimensions>{dimensions}</Dimensions>"
        f"{stages}</RawData></Data>"
        f'<Memory Size="{len(payload)}" MemoryBlockID="MemBlock_1"/>'
        "</Element></Children></Element></LMSDataContainerHeader>"
    ).encode("utf-16le")
    path.write_bytes(
        struct.pack("<IIBI", 112, 5 + len(xml), 42, len(xml) // 2)
        + xml
        + _record(1, payload)
    )
    return path


def _assert_long_tile_selection(window, source, interval):
    """Keep the repair when only the long tile contributes pixels."""
    plot = window.histogram
    plot.separate_tiles_button.click()
    x = source["composite_x"]
    y = source.get("composite_y", 0) + source["header_height"]
    assert window.show_channel_pixel(x, y)
    np.testing.assert_array_equal(
        plot.graph_panels()[0]["series"][0][1][interval], [1, 1]
    )
    window.image.rois = [(x, y, x + 1, y + 1)]
    window.image.activated_rois = {0}
    window.image.hover_ended.emit()
    np.testing.assert_array_equal(
        plot.graph_panels()[0]["series"][0][1][interval], [1, 1]
    )
    plot.separate_tiles_button.click()


@pytest.mark.parametrize(
    ("bounds", "mode", "retained"),
    (
        ((0, 2), "nan", [1, 3]),
        ((262, 263), "interpolate", [2, 5]),
    ),
)
def test_mosaic_shares_encoded_arrival_axis_and_reflection_interval(
    tmp_path, qtbot, monkeypatch, bounds, mode, retained
):
    """Use one interval even when the last occupied bins differ."""
    path = _encoded_mosaic_file(tmp_path / "tile-arrivals.lif")
    window = _open_mosaic(path, "Encoded mosaic", qtbot, monkeypatch)
    graph = window.histogram.graph_panels()[0]
    assert graph["x_axis_label"] == "Arrival bin index"
    assert len(graph["values"]) == 265
    assert graph["values"][1] == 2
    assert np.flatnonzero(graph["values"]).tolist() == [1, 3, 261, 262, 264]
    assert graph["photons"] == 6

    markers = window.histogram.reflection
    key = markers.graph_key(graph, len(graph["values"]))
    markers.regions[key] = bounds
    markers.regions_changed.emit()
    markers.changed.emit()
    control = window.reflection_filter
    control.mode.setCurrentIndex(control.mode.findData(mode))
    control.checkbox.click()
    sources = control.panels()
    assert [source["cube"].intensity.item() for source in sources] == retained
    (saved,) = control.export_windows()
    assert (saved.lower, saved.upper, saved.mode) == (*bounds, mode)
    interval = slice(bounds[0], bounds[1] + 1)
    assert np.isnan(
        window.histogram.graph_panels()[0]["values"][interval]
    ).all()

    window.histogram.separate_tiles_button.click()
    short, long = window.histogram.graph_panels()
    for tile in (short, long):
        assert markers.graph_key(tile, len(tile["values"])) == key
        assert len(tile["series"][0][1]) == 265
    assert np.isnan(short["series"][0][1][interval]).all()
    repaired = long["series"][0][1][interval]
    if mode == "interpolate":
        np.testing.assert_array_equal(repaired, [1, 1])
        _assert_long_tile_selection(window, sources[1], interval)
    else:
        assert np.isnan(repaired).all()
    assert short["values"][200] == 0
    assert [source["cube"].counts.shape[0] for source in sources] == [4, 265]

    control.checkbox.click()
    assert [source["cube"].intensity.item() for source in sources] == [2, 4]
    assert not window.histogram.graph_panels()[0]["values"][4:].any()
    assert control.export_windows() == (saved,)


def test_raw_missing_clock_suggests_available_modes(tmp_path, qtbot):
    """Explain the selection limit while allowing first photons."""
    source = _edit_header(
        mosaic_lif(tmp_path / "tiles.lif"),
        "<ClockPeriod>1e-10</ClockPeriod>",
        "",
    )
    dataset = scan_lif(source)[0]
    worker = DecodeWorker(dataset, 1, 0)
    with qtbot.waitSignal(worker.completed) as result:
        worker.start()
    cube, error = result.args
    assert (
        cube is None
        and "Choose First Photons or Single-event Photons" in error
    )
    first = DecodeWorker(dataset, 1, 0, RAW_FIRST_PHOTONS)
    with qtbot.waitSignal(first.completed) as selected:
        first.start()
    cube, error = selected.args
    assert not error and cube.arrival_index_only


def test_undeclared_raw_requires_aligned_owned_offsets(tmp_path):
    """Discover a raw stream with a valid, owned index."""
    source = _edit_header(
        mosaic_lif(tmp_path / "raw.lif"), "<Format>LMSRAW</Format>", ""
    )
    dataset = scan_lif(source)[0]
    assert dataset.storage_format == "lmsraw"
    assert decode_histogram_plane(dataset, 0, bins=16).events == 36
    assert dataset.line_offsets_start is not None
    with source.open("r+b") as handle:
        offset = dataset.line_offsets_start + 40
        handle.seek(offset)
        (end,) = struct.unpack("<Q", handle.read(8))
        handle.seek(offset)
        handle.write(struct.pack("<Q", end | 1))
    invalid = scan_lif(source)[0]
    assert invalid.repetition_storage_model == "unresolved"
    assert "do not align to photon words" in invalid.dimension_status


def test_compressed_uses_owned_raw_raster_and_scales(tmp_path):
    """Recover raster dimensions and scale from owned RawData."""
    path = _legacy_lif(tmp_path / "raw-geometry.lif")
    raw = (
        "<RawData><Format>LMSCOMPRESSED</Format>"
        "<Dimensions><Dimension><DimensionIdentifier>X</DimensionIdentifier>"
        "<Size>1</Size></Dimension><Dimension><DimensionIdentifier>Y"
        "</DimensionIdentifier><Size>2</Size></Dimension></Dimensions>"
        "<VoxelSizeX>1e-6</VoxelSizeX><VoxelSizeY>2e-6</VoxelSizeY></RawData>"
    )
    _edit_header(
        path,
        '<Element Name="Photon stream"><Data><Image>',
        '<Element Name="Photon stream"><Data>' + raw + "<Image>",
    )
    _edit_header(
        path, '<DimensionDescription DimID="1" NumberOfElements="1"/>', ""
    )
    _edit_header(
        path, '<DimensionDescription DimID="2" NumberOfElements="2"/>', ""
    )
    first = scan_lif(path)[0]
    assert (first.width, first.height) == (1, 2)
    assert (first.pixel_size_x_m, first.pixel_size_y_m) == (1e-6, 2e-6)
    assert decode_histogram_plane(first, 0, bins=16).events == 2
    _edit_header(
        path,
        "<ImageDescription><Dimensions>",
        "<ImageDescription><Dimensions>"
        '<DimensionDescription DimID="1" NumberOfElements="2"/>',
    )
    assert (
        "Conflicting recorded X dimensions"
        in scan_lif(path)[0].dimension_status
    )


def test_conflicting_calibration_preserves_counts_and_reports_sources(
    tmp_path,
):
    """Keep photons readable when two valid recorded scales disagree."""
    path = _edit_header(
        mosaic_lif(tmp_path / "scale.lif"),
        'DimID="1" NumberOfElements="3" BytesInc="4"',
        'DimID="1" NumberOfElements="3" BytesInc="4" Unit="m" Length="20e-6"',
    )
    dataset = scan_lif(path)[0]
    assert decode_histogram_plane(dataset, 0, bins=16).events == 36
    axes = spatial_calibration(dataset)["axes"]
    assert axes["x"]["quality"] == "conflicting"
    assert axes["x"]["unit"] == "pixel" and axes["y"]["unit"] == "m"
    assert len(dataset.spatial_sources[0]["sourceValues"]) == 2


def test_renamed_raw_dimensions_and_companions(tmp_path):
    """Resolve raw companions independently of binary order."""
    source = _edit_header(
        mosaic_lif(tmp_path / "tiles.lif"),
        'Name="FLIM"',
        'Name="Photon stream"',
    )
    _edit_header(
        source, "<Format>LMSRAW</Format>", "<Format>\n LMSRAW </Format>"
    )
    _edit_header(
        source,
        "<DimensionIdentifier>X</DimensionIdentifier><Size>3</Size>",
        "<DimensionIdentifier> X </DimensionIdentifier>\n<Size> 3 </Size>",
    )
    content = source.read_bytes()
    _, start = lif.parse_lif_header(content)
    records = []
    cursor = start
    while cursor < len(content):
        header = struct.unpack_from("<I", content, cursor + 4)[0] + 8
        payload = struct.unpack_from("<Q", content, cursor + 9)[0]
        records.append(content[cursor : cursor + header + payload])
        cursor += header + payload
    source.write_bytes(content[:start] + b"".join(reversed(records)))
    dataset = scan_lif(source)[0]
    assert dataset.acquisition_name == "Mosaic"
    assert (dataset.width, dataset.height) == (3, 2)
    assert dataset.intensity_memory_id == "MemBlock_2"
    assert dataset.plane_label(0) == "tile_r01_c01"
    assert decode_histogram_plane(dataset, 0, bins=16).events == 36


def test_explicit_offset_reference_resolves_ownership(tmp_path):
    """Select the referenced table when two owned tables are present."""
    source = mosaic_lif(tmp_path / "tiles.lif")
    baseline = scan_lif(source)[0]
    assert baseline.line_offsets_start is not None
    offsets = source.read_bytes()[
        baseline.line_offsets_start : baseline.line_offsets_end
    ]
    marker = '<Element Name="LineOffsets"><Data>'
    _edit_header(
        source,
        marker,
        f'<Element Name="LineOffsets"><Data/><Memory Size="{len(offsets)}" '
        'MemoryBlockID="MemBlock_9"/></Element>' + marker,
    )
    with source.open("ab") as stream:
        stream.write(_record(9, offsets))
    assert "Ambiguous LineOffsets ownership" in (
        scan_lif(source)[0].dimension_status
    )
    _edit_header(
        source,
        "<Format>LMSRAW</Format>",
        '<Format>LMSRAW</Format><LineOffsets MemoryBlockID="MemBlock_3"/>',
    )
    dataset = scan_lif(source)[0]
    assert dataset.mosaic is not None
    assert dataset.line_offsets_start is not None
    assert dataset.line_offsets_start < source.stat().st_size - len(offsets)


@pytest.mark.parametrize("owned_intensity", [True, False])
def test_missing_axis_uses_only_verified_intensity(tmp_path, owned_intensity):
    """Require a verified raster when an axis is missing."""
    source = _edit_header(
        mosaic_lif(tmp_path / "tiles.lif"),
        "<Dimension><DimensionIdentifier>X</DimensionIdentifier>"
        "<Size>3</Size></Dimension>",
        "",
    )
    if not owned_intensity:
        _edit_header(source, 'Name="Intensity"', 'Name="Unrelated image"')
    dataset = scan_lif(source)[0]
    if owned_intensity:
        assert dataset.width == 3
        assert dataset.mosaic is not None
    else:
        assert dataset.repetition_storage_model == "unresolved"
        assert "Missing X dimension" in dataset.dimension_status


def test_raw_preview_can_use_exact_arrival_indices(
    tmp_path, qtbot, monkeypatch
):
    """Keep the eight encoded bits without a physical timing grid."""
    source = _edit_header(
        mosaic_lif(tmp_path / "tiles.lif"),
        "<LaserPulseFrequency>156250000</LaserPulseFrequency>",
        "",
    )
    dataset = scan_lif(source)[0]
    window = _open_mosaic(source, "Mosaic", qtbot, monkeypatch)
    panels = window._multichannel_channel_panels  # pylint: disable=protected-access
    assert panels is not None
    cube = panels[0]["cube"]
    assert cube.arrival_index_only and cube.time_grid is None
    assert cube.counts.shape == (256, 2, 3)
    assert int(cube.counts[2].sum()) == cube.events == 36
    assert cube.overflow_events == 0
    assert "Uncalibrated arrival bins" in window.status_label.text()
    with pytest.raises(ValueError, match="LaserPulseFrequency"):
        require_calibration(dataset)


def test_failed_lif_does_not_cancel_other_sources(tmp_path, qtbot):
    """Publish the valid file and the independent failure diagnostic."""
    broken = tmp_path / "broken.lif"
    broken.write_bytes(b"not a LIF")
    valid = _legacy_lif(tmp_path / "readable.lif")
    worker = ScanWorker([broken, valid])
    with qtbot.waitSignal(worker.completed, timeout=10000) as completed:
        worker.start()
    assert completed.args is not None
    datasets, _elapsed, error = completed.args
    assert worker.indexed_paths == [valid]
    assert len(datasets) == 2
    assert broken.name in error
