"""Recorded FLIM orientation and intensity-based inference."""

import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from leica_flim_converter.catalog import scan_lif
from leica_flim_converter.catalog_sequences import attach_detector_metadata
from leica_flim_converter.export_inspection import inspect_ptu
from leica_flim_converter.histogram_core import (
    HistogramCube,
    align_cube_to_linked_intensity,
)
from leica_flim_converter.ptu_export import export_ptu_blocks
from tests.compressed_fixture import _container
from tests.test_threshold_recovery import _encoded_rows, _threshold_lif

_SWAP = "<SwapImageXY>true</SwapImageXY>"
_INVERT_X = "<InvertImageX>false</InvertImageX>"
_INVERT_Y = "<InvertImageY>true</InvertImageY>"
_ROTATION = _SWAP + _INVERT_X + _INVERT_Y
_IDENTITY = _ROTATION.replace("true", "false")


def _cube():
    counts = np.zeros((2, 3, 3), dtype=np.uint16)
    counts[0, 0, 2] = 1
    counts[0, 1, 0] = 2
    counts[1, 2, 1] = 8
    return HistogramCube(
        counts=counts,
        events=11,
        overflow_events=0,
        period_bins=2,
        decoded_rows=3,
    )


def _reference(raw_dataset, flags, reference):
    dataset = replace(
        raw_dataset, width=3, height=3, detector_data_type="PulseVersion2"
    )
    if reference is not None:
        values = reference.astype("<f4").tobytes()
        with dataset.source.open("ab") as stream:
            start = stream.tell()
            stream.write(values)
        dataset = replace(
            dataset, intensity_start=start, intensity_end=start + len(values)
        )
    return attach_detector_metadata(dataset, f"<RawData>{flags}</RawData>")


@pytest.mark.parametrize("storage_format", ["lmsraw", "compressed"])
@pytest.mark.parametrize("conflicting_reference", [False, True])
def test_recorded_rotation_controls_pixel_histograms(
    raw_dataset, conflicting_reference, storage_format
):
    """Rotate every arrival bin without requiring a reference match."""
    cube = _cube()
    reference = cube.intensity if conflicting_reference else None
    dataset = _reference(
        replace(raw_dataset, storage_format=storage_format),
        _ROTATION,
        reference,
    )
    result = align_cube_to_linked_intensity(cube, dataset, 0)
    assert result.spatial_transform == "rotate_90_clockwise"
    assert result.spatial_orientation_source == "RawData orientation flags"
    assert result.spatial_alignment_confirmed is not conflicting_reference
    assert bool(result.spatial_orientation_warning) is conflicting_reference
    np.testing.assert_array_equal(result.pixel(2, 2), [1, 0])
    np.testing.assert_array_equal(result.pixel(1, 0), [2, 0])
    np.testing.assert_array_equal(result.pixel(0, 1), [0, 8])
    np.testing.assert_array_equal(result.roi(0, 1, 0, 1), [0, 8])
    assert result.events == result.counts.sum() == 11


@pytest.mark.parametrize("storage", ["lmsraw", "compressed"])
def test_ptu_records_display_transform_without_changing_raster(
    raw_dataset, tmp_path, storage
):
    """Record display orientation while preserving PTU events."""
    dataset = raw_dataset
    if storage == "compressed":
        source = tmp_path / "square.lif"
        _threshold_lif(source, (4, 4), 1, 1, "fixed")
        dataset = scan_lif(source)[0]
    oriented = attach_detector_metadata(
        replace(dataset, detector_data_type="PulseVersion2"),
        f"<RawData>{_ROTATION}</RawData>",
    )
    plain = export_ptu_blocks([dataset], tmp_path / "plain")[0]
    output = export_ptu_blocks([oriented], tmp_path / "recorded")[0]
    assert plain["status"] == output["status"] == "exported"
    assert (
        inspect_ptu(Path(plain["path"])).record_sha256
        == inspect_ptu(Path(output["path"])).record_sha256
    )
    sidecar = json.loads(Path(output["sidecar"]).read_text(encoding="utf-8"))
    assert sidecar["spatialAlignment"] == {
        "pixelCoordinates": "encoded Leica raster",
        "transformApplied": "identity",
        "displayTransform": "rotate_90_clockwise",
        "orientationSource": "RawData orientation flags",
        "warning": None,
    }


def test_ptu_uses_the_strict_intensity_inference_for_display(tmp_path):
    """Infer display orientation from the selected photon projection."""
    source = tmp_path / "layout.lif"
    _threshold_lif(source, (3, 3), 1, 1, "fixed")
    dataset = scan_lif(source)[0]
    image = np.array([[1, 1, 100], [21, 1, 1], [1, 35, 1]])
    encoded = _container(_encoded_rows(image[None]))
    reference = np.rot90(image, -1).astype("<f4").tobytes()
    payload = tmp_path / "recorded.bin"
    payload.write_bytes(encoded + reference)
    dataset = replace(
        dataset,
        source=payload,
        block_start=0,
        block_end=len(encoded),
        compressed_bytes=len(encoded),
        intensity_start=len(encoded),
        intensity_end=payload.stat().st_size,
        intensity_plane_starts=(len(encoded),),
    )
    output = export_ptu_blocks([dataset], tmp_path / "inferred")[0]
    assert output["status"] == "exported", output
    alignment = json.loads(
        Path(output["sidecar"]).read_text(encoding="utf-8")
    )["spatialAlignment"]
    assert alignment["displayTransform"] == "rotate_90_clockwise"
    assert (
        alignment["orientationSource"] == "linked Leica intensity (inferred)"
    )
    assert alignment["transformApplied"] == "identity"


@pytest.mark.parametrize("storage_format", ["lmsraw", "compressed"])
@pytest.mark.parametrize(
    ("flags", "perturb", "transform", "warning"),
    [
        ("", 0, "rotate_90_clockwise", "inferred"),
        ("", 1, "identity", "missing"),
        (_IDENTITY, 0, "identity", "recorded"),
        (_SWAP, 0, "identity", "incomplete"),
        (_ROTATION + _INVERT_Y, 0, "identity", "invalid"),
        (
            _SWAP + _INVERT_X + _INVERT_Y.replace("true", "false"),
            0,
            "identity",
            "no validated mapping",
        ),
    ],
)
def test_inference_requires_absent_flags_and_unique_scaled_match(
    raw_dataset, flags, perturb, transform, warning, storage_format
):
    """Compare spatial patterns independently of the count totals."""
    cube = _cube()
    reference = np.array([[0, 2, 0], [8, 0, 0], [0, 0, 1]]) * 70
    reference[1, 0] += perturb
    dataset = _reference(
        replace(raw_dataset, storage_format=storage_format), flags, reference
    )
    result = align_cube_to_linked_intensity(cube, dataset, 0)
    assert result.spatial_transform == transform
    assert warning in (result.spatial_orientation_warning or "")
    assert not result.spatial_alignment_confirmed
    if transform == "rotate_90_clockwise":
        assert result.spatial_alignment_correlation == pytest.approx(1)
        np.testing.assert_array_equal(result.pixel(0, 1), [0, 8])
    else:
        np.testing.assert_array_equal(result.pixel(1, 2), [0, 8])


def test_missing_flags_with_aligned_intensity(raw_dataset):
    """A gain difference alone is insufficient to infer or warn."""
    cube = _cube()
    dataset = _reference(raw_dataset, "", cube.intensity * 70)
    result = align_cube_to_linked_intensity(cube, dataset, 0)
    assert result.spatial_transform == "identity"
    assert result.spatial_orientation_warning is None


def test_ambiguous_reference_keeps_encoded_coordinates(raw_dataset):
    """A symmetric pattern can match more than one transform."""
    cube = _cube()
    cube.counts.fill(0)
    cube.counts[0, 0, 0] = cube.counts[0, 2, 2] = 7
    reference = np.fliplr(cube.intensity) * 2
    dataset = _reference(raw_dataset, "", reference)
    result = align_cube_to_linked_intensity(cube, dataset, 0)
    assert result.spatial_transform == "identity"
    assert "strongly disagrees" in (result.spatial_orientation_warning or "")
