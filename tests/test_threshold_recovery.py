"""Recover threshold-stopped rasters with independent pixel evidence."""

import json
import struct
from pathlib import Path

import numpy as np
import pytest

from leica_flim_converter import native_decoder
from leica_flim_converter.catalog import IndexCancelled, scan_lif
from leica_flim_converter.export_inspection import inspect_ptu, read_ics
from leica_flim_converter.ics_export import IcsExportOptions, export_ics_blocks
from leica_flim_converter.linked_intensity import read_intensity_plane
from leica_flim_converter.ptu_export import export_ptu_blocks
from tests.compressed_fixture import _container
from tests.sequence_fixture import _record
from tests.test_reference_science import example_path


def _settings(threshold: int, condition: int) -> str:
    return (
        '<Image><Attachment Name="HardwareSetting">'
        '<ATLConfocalSettingDefinition IsEnabledForScanning="1">'
        f'<LifetimeDetection FrameCompleteCondition="{condition}" '
        f'PhotonCountsCondition="1" MaximumPhotonCounts="{threshold}"/>'
        "</ATLConfocalSettingDefinition></Attachment></Image>"
    )


def _raster(width: int, height: int) -> str:
    return (
        "<Image><ImageDescription><Channels>"
        '<ChannelDescription DataType="1" Resolution="32" BytesInc="0"/>'
        "</Channels><Dimensions>"
        f'<DimensionDescription DimID="1" NumberOfElements="{width}" '
        'BytesInc="4"/>'
        f'<DimensionDescription DimID="2" NumberOfElements="{height}" '
        f'BytesInc="{width * 4}"/>'
        "</Dimensions></ImageDescription></Image>"
    )


def _start_raw(width: int, height: int, saved: int, variant: str) -> str:
    raw_dimensions = "".join(
        f"<Dimension><DimensionIdentifier>{axis}</DimensionIdentifier>"
        f"<Size>{size}</Size></Dimension>"
        for axis, size in (("X", width), ("Y", height), ("C", 1))
    )
    marked = "false" if variant == "unmarked" else "true"
    return (
        "<RawData><Format>LMSCOMPRESSED</Format>"
        "<ClockPeriod>1e-10</ClockPeriod>"
        "<LaserPulseFrequency>1e9</LaserPulseFrequency>"
        f"<FrameRepetitionsMarked>{marked}</FrameRepetitionsMarked>"
        f"<Dimensions>{raw_dimensions}</Dimensions>"
        "<Sequence><SequenceItem><HasRawData>true</HasRawData>"
        f"<FrameRepetitions>{saved}</FrameRepetitions>"
        "<LineRepetitions>1</LineRepetitions><Detectors><Detectors>"
        "<Detector>0</Detector><Name>Test channel</Name>"
        "</Detectors></Detectors></SequenceItem></Sequence></RawData>"
    )


def _encoded_rows(primary: np.ndarray) -> list[bytes]:
    rows = []
    for image in primary:
        for line in image:
            row = bytearray()
            for count in line:
                row.extend((0xA8, 2, *([0] * (int(count) - 1)), 0xB8, 4, 0x81))
            rows.append(bytes(row))
    return rows


def _threshold_lif(path, shape, recorded, saved, variant="valid"):
    """Write literal rows and a separately calculated intensity."""
    height, width = shape
    frames, yy, xx = np.indices((recorded, height, width))
    primary = 1 + (3 * frames + 2 * yy + xx) % 7
    intensity = (primary + 1).sum(axis=0).astype("<f4")
    before = int((primary[:-1] + 1).sum(axis=0).max())
    threshold = before + 1
    if variant == "wrong-pixels":
        intensity = np.roll(intensity, 1, axis=0)
    if variant == "early-crossing":
        threshold = before
    rows = _encoded_rows(primary)
    compressed = _container(rows[:-1] if variant == "partial-pass" else rows)
    if variant == "damaged-index":
        _, start, length, descriptors, *_ = struct.unpack_from(
            "<8Q", compressed
        )
        compressed = compressed[: start + length] + bytes(descriptors)
    raster = _raster(width, height)
    raw = _start_raw(width, height, saved, variant)
    reference = intensity.tobytes()
    xml = (
        '<LMSDataContainerHeader><Element Name="Measure"><Data>'
        + _settings(threshold, 1 if variant == "fixed" else 2)
        + '</Data><Children><Element Name="FLIM Compressed"><Data>'
        + raw
        + raster
        + f'</Data><Memory Size="{len(compressed)}" '
        'MemoryBlockID="MemBlock_1"/>'
        + '<Children><Element Name="Intensity"><Data>'
        + raster
        + f'</Data><Memory Size="{len(reference)}" '
        'MemoryBlockID="MemBlock_2"/>'
        + "</Element></Children></Element></Children></Element>"
        + "</LMSDataContainerHeader>"
    ).encode("utf-16le")
    path.write_bytes(
        struct.pack("<IIBI", 112, 5 + len(xml), 42, len(xml) // 2)
        + xml
        + _record(1, compressed)
        + _record(2, reference)
    )
    return primary.sum(axis=0)


@pytest.mark.parametrize(
    ("shape", "recorded", "saved"),
    [((2, 3), 1, 7), ((3, 4), 3, 11), ((5, 2), 4, 90), ((4, 3), 5, 2)],
)
def test_verified_repetitions(tmp_path, shape, recorded, saved):
    """Recover different rasters and keep both repetition counts."""
    source = tmp_path / "measurement.lif"
    expected = _threshold_lif(source, shape, recorded, saved)
    dataset = scan_lif(source)[0]
    assert dataset.photon_threshold_stop is not None
    assert dataset.photon_threshold_stop.saved_frame_repetitions == saved
    assert dataset.frame_repetitions == recorded
    assert dataset.plane_row_range(0) == (0, shape[0] * recorded)
    assert dataset.repetition_storage_model == "frame-repeat-rows"
    cube = native_decoder.decode_histogram_plane(dataset, 0, bins=1)
    np.testing.assert_array_equal(cube.intensity, expected)


@pytest.mark.parametrize(
    ("variant", "reason"),
    [
        ("fixed", "row-count mismatch"),
        ("unmarked", "does not identify recorded frame repetitions"),
        ("partial-pass", "does not contain complete early-stop passes"),
        ("wrong-pixels", "raster differs"),
        ("early-crossing", "on the final pass"),
        ("damaged-index", "descriptor table is empty"),
    ],
)
def test_threshold_recovery_requires_corroboration(tmp_path, variant, reason):
    """Require exact pixels and a final-pass threshold crossing."""
    source = tmp_path / "measurement.lif"
    _threshold_lif(source, (4, 5), 3, 16, variant)
    dataset = scan_lif(source)[0]
    assert dataset.photon_threshold_stop is None
    assert dataset.repetition_storage_model == "unresolved"
    assert reason in dataset.dimension_status


def test_threshold_recovery_with_python_decoder(tmp_path, monkeypatch):
    """Verify indexed rows with the Python decoder."""

    def unavailable():
        raise native_decoder.NativeDecoderUnavailableError("Test fallback")

    monkeypatch.setattr(native_decoder, "_load_library", unavailable)
    source = tmp_path / "portable.lif"
    expected = _threshold_lif(source, (3, 4), 3, 12)
    dataset = scan_lif(source)[0]
    assert dataset.photon_threshold_stop is not None
    cube = native_decoder.decode_histogram_plane(dataset, 0, bins=1)
    np.testing.assert_array_equal(cube.intensity, expected)


def test_threshold_verification_is_cancellable(tmp_path):
    """Propagate catalogue cancellation during frame validation."""
    source = tmp_path / "stop.lif"
    _threshold_lif(source, (3, 4), 3, 12)
    stop = False

    def progress(message: str) -> None:
        nonlocal stop
        if message.startswith("Verifying the photon threshold"):
            stop = True

    with pytest.raises(IndexCancelled, match="cancelled"):
        scan_lif(source, progress=progress, cancelled=lambda: stop)


def test_threshold_exports_keep_frame_provenance(tmp_path):
    """Keep the verified counts and stop evidence in ICS and PTU."""
    source = tmp_path / "exports.lif"
    expected = _threshold_lif(source, (3, 4), 3, 12)
    dataset = scan_lif(source)[0]
    image = export_ics_blocks(
        [dataset], tmp_path / "ics", IcsExportOptions(bins=None)
    )[0]
    ptu = export_ptu_blocks([dataset], tmp_path / "ptu")[0]
    assert image["status"] == ptu["status"] == "exported", (image, ptu)
    inspected = inspect_ptu(Path(ptu["path"]))
    assert inspected.markers[4] == 3
    assert inspected.photons == int(expected.sum())
    np.testing.assert_array_equal(
        read_ics(Path(image["path"])).counts.sum(axis=0), expected
    )
    for result in (image, ptu):
        sidecar = json.loads(
            Path(result["sidecar"]).read_text(encoding="utf-8")
        )
        repetitions = sidecar["acquisitionMetadata"]["repetitions"]
        assert repetitions["frames"] == 3
        assert (
            repetitions["photonThresholdStop"]["savedFrameRepetitions"] == 12
        )


@pytest.mark.real_data
def test_kelvin_threshold_recovery():
    """Compare the recovered raster with the stored Leica counts."""
    source = example_path("KelvinPoonData.lif")
    if source is None:
        pytest.skip("Optional threshold-stopped acquisition is unavailable")
    dataset = scan_lif(source)[0]
    evidence = dataset.photon_threshold_stop
    assert evidence is not None
    assert dataset.frame_repetitions == 21
    assert dataset.plane_row_range(0) == (0, 24528)
    assert evidence.saved_frame_repetitions == 16383
    assert (
        evidence.threshold,
        evidence.brightest_before_last,
        evidence.brightest_final,
    ) == (1000, 979, 1024)
    cube = native_decoder.decode_histogram_plane(
        dataset, 0, bins=1, event_flag_mask=15
    )
    assert cube.events == 57639304
    np.testing.assert_array_equal(
        cube.intensity, read_intensity_plane(dataset, 0)
    )
