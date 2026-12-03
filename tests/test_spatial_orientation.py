"""Recorded FLIM orientation and intensity-based inference."""

from dataclasses import replace

import numpy as np
import pytest

from leica_flim_converter.catalog_sequences import attach_detector_metadata
from leica_flim_converter.histogram_core import (
    HistogramCube,
    align_cube_to_linked_intensity,
)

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


@pytest.mark.parametrize("conflicting_reference", [False, True])
def test_recorded_rotation_controls_pixel_histograms(
    raw_dataset, conflicting_reference
):
    """Rotate every arrival bin without requiring a reference match."""
    cube = _cube()
    reference = cube.intensity if conflicting_reference else None
    dataset = _reference(raw_dataset, _ROTATION, reference)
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
    raw_dataset, flags, perturb, transform, warning
):
    """Compare spatial patterns independently of the count totals."""
    cube = _cube()
    reference = np.array([[0, 2, 0], [8, 0, 0], [0, 0, 1]]) * 70
    reference[1, 0] += perturb
    dataset = _reference(raw_dataset, flags, reference)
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
