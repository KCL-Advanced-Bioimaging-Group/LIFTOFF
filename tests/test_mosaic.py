"""Tile indexes, intensity ownership and independent decoding checks."""

import json
import struct
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

import lif_flim_forensics as lif
from leica_flim_converter.catalog import (
    load_intensity,
    load_intensity_movie,
    scan_lif,
)
from leica_flim_converter.catalog_mosaic import attach_mosaic
from leica_flim_converter.event_flags import RAW_ALL_PHOTONS, RAW_FIRST_PHOTONS
from leica_flim_converter.export_inspection import inspect_ptu, read_ics
from leica_flim_converter.ics_export import IcsExportOptions, export_ics_blocks
from leica_flim_converter.mosaic_views import tile_view
from leica_flim_converter.native_decoder import (
    decode_histogram_cube,
    decode_histogram_plane,
)
from leica_flim_converter.ptu_export import PtuExportOptions, export_ptu_blocks
from leica_xml import parse_xml
from tests.mosaic_fixture import mosaic_lif

_SPARSE_CELLS = ((0, 0), (3, 0), (2, 2))


def _edit_header(path: Path, old: str, new: str) -> Path:
    data = path.read_bytes()
    xml, end = lif.parse_lif_header(data)
    assert old in xml
    xml = xml.replace(old, new).encode("utf-16le")
    path.write_bytes(
        struct.pack("<IIBI", 112, 5 + len(xml), 42, len(xml) // 2)
        + xml
        + data[end:]
    )
    return path


def _flatten_tile_fields(path: Path) -> Path:
    xml, _end = lif.parse_lif_header(path.read_bytes())
    root = parse_xml(xml)
    for attachment in root.findall(".//Attachment[@Name='TileScanInfo']"):
        for index, tile in enumerate(attachment.findall("Tile")):
            tile.set("FieldX", str(index))
            tile.set("FieldY", "0")
    return _edit_header(path, xml, ET.tostring(root, encoding="unicode"))


@pytest.mark.parametrize(("columns", "rows"), [(2, 2), (3, 2), (1, 3)])
@pytest.mark.parametrize("native", [True, False])
def test_mosaic_time_depth_and_channels(
    tmp_path: Path, columns: int, rows: int, native: bool
) -> None:
    """Keep stage, time and depth identities separate."""
    datasets = scan_lif(
        mosaic_lif(
            tmp_path / "tiles.lif",
            columns,
            rows,
            times=2,
            depths=2,
            channels=2,
        )
    )
    assert len(datasets) == 2
    for dataset in datasets:
        assert dataset.mosaic is not None
        assert (dataset.mosaic.columns, dataset.mosaic.rows) == (columns, rows)
        assert dataset.stage_count == columns * rows
        assert dataset.plane_count == dataset.stage_count * 4
        assert dataset.dimension_status.startswith("confirmed")
        assert dataset.t_count == dataset.z_count == 2
        assert len(dataset.intensity_plane_starts) == dataset.plane_count
        assert len(set(dataset.intensity_plane_starts)) == dataset.plane_count
        for index in range(dataset.stage_count):
            tile = tile_view(dataset, index)
            assert tile.plane_count == 4
            assert tile.key != dataset.key
            assert tile.pair_key == dataset.key
            assert tile.tile_index == index
            for plane in range(tile.plane_count):
                time, depth = tile.plane_indices(plane)
                cube = decode_histogram_plane(
                    tile,
                    plane,
                    bins=64,
                    prefer_native=native,
                    event_flag_mask=RAW_ALL_PHOTONS,
                )
                repeats = index + 1 + time + depth + dataset.channel_index
                arrival = (
                    2 + index * 3 + depth + time * 5 + dataset.channel_index
                )
                expected = np.zeros((64, 2, 3), dtype=np.uint64)
                expected[arrival] = 6 * repeats
                np.testing.assert_array_equal(cube.counts, expected)
                assert cube.events == cube.reference_events == 36 * repeats
                assert cube.decoded_rows == 12


def test_mosaic_snake_order(tmp_path: Path) -> None:
    """Stage matching restores the correct cells."""
    dataset = scan_lif(mosaic_lif(tmp_path / "tiles.lif"))[0]
    assert dataset.mosaic is not None
    assert [(tile.column, tile.row) for tile in dataset.mosaic.tiles] == [
        (0, 0),
        (1, 0),
        (1, 1),
        (0, 1),
    ]
    assert [dataset.plane_label(plane) for plane in range(4)] == [
        "tile_r01_c01",
        "tile_r01_c02",
        "tile_r02_c02",
        "tile_r02_c01",
    ]
    first = decode_histogram_plane(
        dataset, 0, bins=64, event_flag_mask=RAW_FIRST_PHOTONS
    )
    last = decode_histogram_plane(
        dataset, 3, bins=64, event_flag_mask=RAW_FIRST_PHOTONS
    )
    assert first.events == 36
    assert last.events == 144
    with pytest.raises(ValueError, match="tile"):
        decode_histogram_cube(dataset, bins=64)


def test_mosaic_intensity_matrix(tmp_path: Path) -> None:
    """Intensity overviews retain cells and sum only time and depth."""
    source = mosaic_lif(tmp_path / "tiles.lif", times=2, depths=2)
    dataset = scan_lif(source)[0]
    image = load_intensity(source.read_bytes(), dataset)
    movie = load_intensity_movie(dataset)
    assert image is not None and movie is not None
    assert image.shape == (4, 6)
    assert movie.shape == (16, 2, 3)
    for index, (column, row) in enumerate([(0, 0), (1, 0), (1, 1), (0, 1)]):
        np.testing.assert_array_equal(
            image[row * 2 : row * 2 + 2, column * 3 : column * 3 + 3],
            np.full((2, 3), 24 * (index + 2)),
        )


@pytest.mark.parametrize("swap", [False, True])
def test_flat_fields_recover_stage_grid_with_gaps(tmp_path, swap):
    """Preserve photon order while placing a sparse flat list."""
    cells = ((0, 0), (1, 0), (3, 0), (1, 2), (0, 2), (0, 3), (3, 3))
    source = _flatten_tile_fields(
        mosaic_lif(tmp_path / "tiles.lif", cells=cells)
    )
    if swap:
        _edit_header(source, 'SwapXY="0"', 'SwapXY="1"')
    dataset = scan_lif(source)[0]
    layout = dataset.mosaic
    assert layout is not None
    assert (layout.columns, layout.rows) == (4, 4)
    assert layout.metadata()["placementSource"] == "Stage coordinates"
    expected_cells = [(y, x) if swap else (x, y) for x, y in cells]
    assert [(tile.column, tile.row) for tile in layout.tiles] == expected_cells
    assert [(tile.field_x, tile.field_y) for tile in layout.tiles] == [
        (0, 0),
        (1, 0),
        (2, 0),
        (4, 0),
        (3, 0),
        (5, 0),
        (6, 0),
    ]
    for index, (x, y) in enumerate(expected_cells):
        assert dataset.tile_label(index) == f"tile_r{y + 1:02d}_c{x + 1:02d}"
        tile = tile_view(dataset, index)
        cube = decode_histogram_plane(
            tile, 0, bins=64, event_flag_mask=RAW_ALL_PHOTONS
        )
        assert cube.events == 36 * (index + 1)


def test_flat_fields_with_irregular_stage_positions_keep_a_list(tmp_path):
    """Keep stage identities for an irregular position list."""
    cells = ((0, 0), (2, 0), (1, 2), (0, 5))
    source = _flatten_tile_fields(
        mosaic_lif(tmp_path / "list.lif", cells=cells)
    )
    dataset = scan_lif(source)[0]
    assert dataset.mosaic is not None
    assert dataset.mosaic.metadata()["placementSource"] == "Position list"
    assert "grid unavailable" in dataset.mosaic.grid_label
    assert dataset.tile_label(0) == "stage_position_001"
    assert dataset.plane_row_range(0) == (0, 12)


def test_flat_stage_grid_tolerates_subpixel_jitter(tmp_path):
    """Fit the grid while preserving the original matched coordinate."""
    source = _flatten_tile_fields(mosaic_lif(tmp_path / "jitter.lif"))
    _edit_header(
        source, 'PosX="1e-05" PosY="1e-05"', 'PosX="1.04e-05" PosY="1e-05"'
    )
    _edit_header(
        source, "<X>1e-05</X><Y>1e-05</Y>", "<X>1.04e-05</X><Y>1e-05</Y>"
    )
    layout = scan_lif(source)[0].mosaic
    assert (
        layout is not None and layout.placement_source == "Stage coordinates"
    )
    last_corner = layout.tiles[2]
    assert (last_corner.column, last_corner.row) == (1, 1)
    assert last_corner.stage_x_m == pytest.approx(1.04e-5)


def test_flat_field_strip_keeps_recorded_cells(tmp_path):
    """Keep a genuine one-row scan in its recorded field order."""
    source = mosaic_lif(tmp_path / "strip.lif", columns=5, rows=1)
    dataset = scan_lif(source)[0]
    assert dataset.mosaic is not None
    assert dataset.mosaic.placement_source == "TileScanInfo fields"
    assert (dataset.mosaic.columns, dataset.mosaic.rows) == (5, 1)


@pytest.mark.parametrize(
    ("flip_x", "flip_y", "swap", "cells"),
    [
        (0, 0, 0, [(0, 0), (1, 0), (2, 0), (2, 1), (1, 1), (0, 1)]),
        (1, 0, 0, [(2, 0), (1, 0), (0, 0), (0, 1), (1, 1), (2, 1)]),
        (0, 1, 0, [(0, 1), (1, 1), (2, 1), (2, 0), (1, 0), (0, 0)]),
        (1, 1, 0, [(2, 1), (1, 1), (0, 1), (0, 0), (1, 0), (2, 0)]),
        (0, 0, 1, [(0, 0), (0, 1), (0, 2), (1, 2), (1, 1), (1, 0)]),
        (1, 0, 1, [(1, 0), (1, 1), (1, 2), (0, 2), (0, 1), (0, 0)]),
        (0, 1, 1, [(0, 2), (0, 1), (0, 0), (1, 0), (1, 1), (1, 2)]),
        (1, 1, 1, [(1, 2), (1, 1), (1, 0), (0, 0), (0, 1), (0, 2)]),
    ],
)
def test_mosaic_grid_orientation(
    tmp_path: Path, flip_x: int, flip_y: int, swap: int, cells: list
) -> None:
    """Grid flags preserve the identities of photon planes."""
    source = _edit_header(
        mosaic_lif(tmp_path / "tiles.lif", 3, 2),
        'FlipX="0" FlipY="0" SwapXY="0"',
        f'FlipX="{flip_x}" FlipY="{flip_y}" SwapXY="{swap}"',
    )
    dataset = scan_lif(source)[0]
    assert dataset.mosaic is not None
    assert (dataset.mosaic.columns, dataset.mosaic.rows) == (
        (2, 3) if swap else (3, 2)
    )
    assert [(tile.column, tile.row) for tile in dataset.mosaic.tiles] == cells


@pytest.mark.parametrize(
    "extra", ["self-closing", "child-image", "acquisition-image"]
)
def test_mosaic_attachment_ownership(tmp_path: Path, extra: str) -> None:
    """Only the original acquisition image can supply tile geometry."""
    source = mosaic_lif(tmp_path / "tiles.lif")
    xml, _end = lif.parse_lif_header(source.read_bytes())
    start = xml.index('<Attachment Name="TileScanInfo"')
    stop = xml.index("</Attachment>", start) + len("</Attachment>")
    attachment = xml[start:stop]
    decoy = attachment.replace('FlipX="0"', 'FlipX="1"')
    if extra == "child-image":
        _edit_header(
            source,
            '<Element Name="Mosaic"><Data>',
            '<Element Name="Mosaic"><Data>'
            '<Element Name="Other image"><Data><Image>'
            + decoy
            + "</Image></Data></Element>",
        )
    else:
        prefix = (
            '<Attachment Name="Unrelated"/>'
            if extra == "self-closing"
            else decoy
        )
        _edit_header(source, attachment, prefix + attachment)
    dataset = scan_lif(source)[0]
    if extra == "acquisition-image":
        assert dataset.mosaic is None
        assert "TileScanInfo is ambiguous" in dataset.dimension_status
        with pytest.raises(RuntimeError, match="TileScanInfo is ambiguous"):
            decode_histogram_plane(dataset, 0, bins=64)
    else:
        assert dataset.mosaic is not None
        assert dataset.plane_label(0) == "tile_r01_c01"


def test_sparse_mosaic_intensity_with_grid_flags(tmp_path: Path) -> None:
    """Flips and swaps retain gaps and the source stage order."""
    cells = tuple((column - 2, row + 5) for column, row in _SPARSE_CELLS)
    source = _edit_header(
        mosaic_lif(tmp_path / "tiles.lif", cells=cells),
        'FlipX="0" FlipY="0" SwapXY="0"',
        'FlipX="1" FlipY="0" SwapXY="1"',
    )
    dataset = scan_lif(source)[0]
    assert dataset.mosaic is not None
    assert (dataset.mosaic.columns, dataset.mosaic.rows) == (3, 4)
    assert [
        dataset.plane_label(plane) for plane in range(dataset.plane_count)
    ] == [
        "tile_r01_c03",
        "tile_r04_c03",
        "tile_r03_c01",
    ]
    expected = np.zeros((8, 9))
    expected[:2, 6:9] = 6
    expected[6:8, 6:9] = 12
    expected[4:6, :3] = 18
    np.testing.assert_array_equal(
        load_intensity(source.read_bytes(), dataset), expected
    )


def test_mosaic_attachment_after_photon_memory(tmp_path: Path) -> None:
    """Find the original image after the FLIM child."""
    source = mosaic_lif(tmp_path / "tiles.lif")
    xml, _end = lif.parse_lif_header(source.read_bytes())
    root = parse_xml(xml)
    acquisition = root.find("Element")
    assert acquisition is not None
    data = acquisition.find("Data")
    assert data is not None
    acquisition.remove(data)
    acquisition.append(data)
    dataset = scan_lif(
        _edit_header(source, xml, ET.tostring(root, encoding="unicode"))
    )[0]
    assert dataset.mosaic is not None
    assert dataset.plane_label(0) == "tile_r01_c01"


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ('Name="TileScanInfo"', 'Name="Unknown"', "missing"),
        ('FieldX="1" FieldY="0"', 'FieldX="0" FieldY="0"', "duplicated"),
        ("<X>0.0</X>", "<X>0.0000000001</X>", "ambiguous"),
        ("<X>1e-05</X><Y>0.0</Y>", "<X>0.0</X><Y>0.0</Y>", "ambiguous"),
        ("<X>0.0</X>", "<X>0.000123</X>", "ambiguous"),
        ('FlipX="0"', 'FlipX="2"', "orientation"),
        (
            "<StagePositions><X>0.0</X><Y>0.0</Y><Z>0</Z></StagePositions>",
            "",
            "counts differ",
        ),
    ],
)
def test_invalid_mosaic_geometry(
    tmp_path: Path, old: str, new: str, reason: str
) -> None:
    """Invalid tile geometry produces a clear failure."""
    source = _edit_header(mosaic_lif(tmp_path / "bad.lif"), old, new)
    dataset = scan_lif(source)[0]
    assert dataset.repetition_storage_model == "unresolved"
    assert reason in dataset.dimension_status
    with pytest.raises(RuntimeError, match=reason):
        decode_histogram_plane(dataset, 0, bins=64)


def test_mosaic_overlapping_rows(tmp_path: Path) -> None:
    """A frame table cannot assign the same encoded row to two tiles."""
    source = mosaic_lif(tmp_path / "bad.lif")
    dataset = scan_lif(source)[0]
    xml, _end = lif.parse_lif_header(source.read_bytes())
    invalid = attach_mosaic(
        replace(
            dataset,
            mosaic=None,
            plane_row_ranges=(),
            plane_row_starts=(0, 11, 24, 36),
        ),
        xml,
    )
    assert invalid.repetition_storage_model == "unresolved"
    assert "distinct tiles" in invalid.dimension_status


def test_invalid_mosaic_frame_index(tmp_path: Path) -> None:
    """Missing frame entries cannot be inferred as a valid tile grid."""
    dataset = scan_lif(mosaic_lif(tmp_path / "bad.lif", bad_frames=True))[0]
    assert dataset.repetition_storage_model == "unresolved"
    with pytest.raises(RuntimeError, match="FrameOffsets"):
        decode_histogram_plane(dataset, 0, bins=64)


@pytest.mark.parametrize("mask", [256, 512, 1024])
@pytest.mark.parametrize(
    "cells", [None, _SPARSE_CELLS], ids=["dense", "sparse"]
)
def test_tile_exports(
    tmp_path: Path, mask: int, cells: tuple[tuple[int, int], ...] | None
) -> None:
    """Exports retain tile positions and photon counts."""
    dataset = scan_lif(mosaic_lif(tmp_path / "tiles.lif", cells=cells))[0]
    images = export_ics_blocks(
        [dataset],
        tmp_path / "ics",
        IcsExportOptions(bins=64, event_flag_mask=mask),
    )
    ptus = export_ptu_blocks(
        [dataset], tmp_path / "ptu", PtuExportOptions(event_flag_mask=mask)
    )
    assert len(images) == len(ptus) == (len(cells) if cells else 4)
    for plane, (image, ptu) in enumerate(zip(images, ptus, strict=True)):
        assert image["status"] == ptu["status"] == "exported"
        cube = decode_histogram_plane(
            dataset, plane, bins=64, event_flag_mask=mask
        )
        np.testing.assert_array_equal(
            read_ics(Path(image["path"])).counts, cube.counts
        )
        exported = inspect_ptu(Path(ptu["path"]))
        assert exported.photons == cube.events
        np.testing.assert_array_equal(
            exported.microtime[:64],
            cube.counts.sum(axis=(1, 2), dtype=np.uint64),
        )
        for result in (image, ptu):
            metadata = json.loads(
                Path(result["sidecar"]).read_text(encoding="utf-8")
            )
            assert metadata["mosaic"]["tileIndexZeroBased"] == plane
            assert (
                metadata["mosaic"]["columns"],
                metadata["mosaic"]["rows"],
            ) == ((4, 3) if cells else (2, 2))
            assert metadata["mosaic"]["tileCount"] == len(images)
            assert dataset.plane_label(plane) in Path(result["path"]).stem
    failed = export_ics_blocks(
        [dataset],
        tmp_path / "integrated",
        IcsExportOptions(dimension_mode="integrate"),
    )
    assert failed[0]["status"] == "failed"
    assert "keep tiles separate" in failed[0]["error"]
