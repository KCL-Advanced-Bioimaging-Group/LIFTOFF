"""Compare full exports with frozen 2.4 and independent LAS X PTUs."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from leica_flim_converter.catalog import scan_lif
from leica_flim_converter.dataset import DatasetInfo
from leica_flim_converter.event_flags import (
    COMPRESSED_MODES,
    PRIMARY_EVENT_FLAGS,
)
from leica_flim_converter.export_inspection import (
    inspect_ptu,
    read_ics,
    rehistogram_arrivals,
)
from leica_flim_converter.ics_export import IcsExportOptions, export_ics_blocks
from leica_flim_converter.native_decoder import decode_histogram_plane
from leica_flim_converter.ptu import parse_ptu
from leica_flim_converter.ptu_export import PtuExportOptions, write_dataset_ptu
from leica_flim_converter.timing import time_grid
from leica_flim_converter.version import APPLICATION_VERSION
from tests.test_reference_science import example_path

FIXTURE = Path(__file__).parent / "fixtures/reference_240_exports.json"
REFERENCE = json.loads(FIXTURE.read_text(encoding="utf-8"))


def find_companion(lif: Path, expected: dict) -> Path:
    """Select the LAS X mode and first Z plane."""
    token = {7: "all_photons", 3: "first_photons", 1: "standard"}[
        expected["mask"]
    ]
    candidates = [
        path
        for path in lif.parent.rglob(expected["lasXFilename"])
        if token in str(path).lower().replace(" ", "_")
    ]
    if len(candidates) != 1:
        pytest.fail(f"Expected one LAS X companion: {candidates}")
    return candidates[0]


@pytest.mark.real_data
@pytest.mark.parametrize(
    "expected",
    REFERENCE,
    ids=[f"{case['sample']}:m{case['mask']}" for case in REFERENCE],
)
def test_complete_exports(tmp_path: Path, expected: dict) -> None:
    """Check records, microtimes, markers, overflows and ICS axes."""
    lif = example_path(expected["sample"] + ".lif")
    if lif is None:
        pytest.skip("Optional example LIF is unavailable")
    datasets = scan_lif(lif)
    dataset = next(
        (item for item in datasets if item.memory_id == expected["memory"]),
        datasets[0],
    )
    mask = (
        expected["mask"]
        if dataset.storage_format == "compressed"
        else {7: 256, 3: 512, 1: 1024}[expected["mask"]]
    )
    target = tmp_path / "probe.ptu"
    metadata = write_dataset_ptu(
        dataset,
        0,
        target,
        PtuExportOptions(event_flag_mask=mask),
        progress=lambda _message: None,
        cancelled=lambda: False,
    )
    actual = inspect_ptu(target)
    assert json.loads(json.dumps(actual.metadata())) == expected["ptu"]
    assert metadata["macrotimeInterpretation"] == "synthetic raster clock"
    assert metadata["microtimeInterpretation"] == (
        "native decoded Leica arrival value"
    )
    companion = inspect_ptu(find_companion(lif, expected))
    assert json.loads(json.dumps(companion.metadata())) == expected["lasX"]
    assert actual.photons == companion.photons
    assert np.array_equal(actual.microtime, companion.microtime)
    target.unlink()
    for bins in (16, 32, 64, 128):
        results = export_ics_blocks(
            [dataset],
            tmp_path,
            IcsExportOptions(bins=bins, event_flag_mask=mask, threads=4),
            plane_selection={dataset.key: [0]},
        )
        assert results[0]["status"] == "exported", results
        path = Path(results[0]["path"])
        image = read_ics(path)
        golden = expected["ics128"]
        assert list(image.counts.shape) == [bins, *golden["shape"][1:]]
        assert dataset.clock_period_s is not None
        rebinned, excluded = rehistogram_arrivals(
            actual, image, dataset.clock_period_s
        )
        assert np.array_equal(
            image.counts.sum(axis=(1, 2), dtype=np.uint64), rebinned
        )
        assert int(rebinned.sum()) + excluded == actual.photons
        assert image.header["parameter/units"] == ["relative", "m", "m", "s"]
        scales = list(map(float, image.header["parameter/scale"][:3]))
        if dataset.storage_format == "compressed":
            # Legacy golden counts remain valid; spatial calibration
            # now follows Leica's centre-to-centre convention.
            assert scales == pytest.approx(
                [1, 4.814710371819961e-7, 4.814710371819961e-7]
            )
        else:
            assert scales == pytest.approx(
                list(map(float, golden["header"]["parameter/scale"][:3]))
            )
        sidecar = Path(str(path) + ".json")
        information = json.loads(sidecar.read_text(encoding="utf-8"))
        assert information["application"]["version"] == APPLICATION_VERSION
        assert (
            information["photonAccounting"]["selectedPhotons"]
            == actual.photons
        )
        assert (
            information["photonAccounting"]["excludedOutsideTimeWindow"]
            == excluded
        )
        path.unlink()
        sidecar.unlink()


KELVIN_ALL_RECORDS = (
    "936d579634f3bfc018098f8f3cb5d428e82a0783276d129cc6fd0e07545279cd"
)


@pytest.fixture(scope="module", name="kelvin_image")
def kelvin_image_fixture() -> DatasetInfo:
    """Locate the supplied Image002 acquisition."""
    source = example_path("KelvinPoonData.lif")
    if source is None:
        pytest.skip("Optional Kelvin LIF is unavailable")
    (dataset,) = (
        item
        for item in scan_lif(source)
        if item.acquisition_name == "Image002"
    )
    assert dataset.storage_format == "compressed"
    return dataset


@pytest.mark.real_data
@pytest.mark.parametrize(
    ("mode", "mask", "photons", "record_sha256"),
    [
        pytest.param(
            "Raw",
            PRIMARY_EVENT_FLAGS,
            49_244_141,
            KELVIN_ALL_RECORDS,
            id="raw",
        ),
        pytest.param(
            "AllPhotons",
            COMPRESSED_MODES[0],
            49_244_141,
            KELVIN_ALL_RECORDS,
            id="all-photons",
        ),
        pytest.param(
            "FirstPhotons",
            COMPRESSED_MODES[1],
            45_739_261,
            "8149b76f93c94408415662b9a332379b9d3a7a37a61ec8f800c192383876055b",
            id="first-photons",
        ),
        pytest.param(
            "Standard",
            COMPRESSED_MODES[2],
            34_712_075,
            "6ddf468aa4bf9572511550233676778475f25276be3d6baf3f8772bf9def15b2",
            id="standard",
        ),
    ],
)
def test_kelvin_lasx_export(
    kelvin_image: DatasetInfo,
    mode: str,
    mask: int,
    photons: int,
    record_sha256: str,
) -> None:
    """Compare every encoded arrival bin with the LAS X PTU."""
    companion = kelvin_image.source.with_name(
        f"KelvinPoonDataExport{mode}.ptu"
    )
    if not companion.is_file():
        pytest.skip(
            f"Optional LAS X companion {companion.name} is unavailable"
        )

    reference = inspect_ptu(companion)
    assert reference.photons == photons
    assert reference.record_sha256 == record_sha256
    assert reference.monotonic_macrotime
    _, rows = kelvin_image.plane_row_range(0)
    assert reference.markers == {
        1: rows,
        2: rows,
        4: kelvin_image.frame_repetitions,
    }

    tags = {tag["ident"]: tag["value"] for tag in parse_ptu(companion)["tags"]}
    assert (tags["ImgHdr_PixX"], tags["ImgHdr_PixY"]) == (
        kelvin_image.width,
        kelvin_image.height,
    )
    # Cover index 148, beyond the one-period preview window.
    grid = replace(time_grid(kelvin_image, None), bins=149)
    assert tags["MeasDesc_Resolution"] == pytest.approx(
        grid.clock_s, rel=1e-12, abs=0
    )
    assert tags["TTResult_SyncRate"] == kelvin_image.laser_frequency_hz
    cube = decode_histogram_plane(
        kelvin_image,
        0,
        bins=grid.bins,
        grid=grid,
        threads=4,
        event_flag_mask=mask,
    )
    assert cube.overflow_events == 0
    assert cube.events == photons
    counts = cube.counts.sum(axis=(1, 2), dtype=np.uint64)
    np.testing.assert_array_equal(counts, reference.microtime[: grid.bins])
    assert not reference.microtime[grid.bins :].any()
