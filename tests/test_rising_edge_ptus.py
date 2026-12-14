"""Exact event and raster comparisons with legacy LAS X exports."""

from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest

from leica_flim_converter.catalog import scan_lif
from leica_flim_converter.dataset import DatasetInfo
from leica_flim_converter.event_flags import RAW_ALL_PHOTONS, RAW_SINGLE_EVENT
from leica_flim_converter.export_inspection import inspect_ptu
from leica_flim_converter.photon_selection import _selected_raw_vectors
from leica_flim_converter.photon_stream import iter_lmsraw_vectors
from leica_flim_converter.ptu import parse_ptu
from leica_flim_converter.raw_container import RawPreparedReader
from tests.test_reference_science import example_path

_D5 = "20261022_D5_Ind1_Flipper_1_100_siR_1_250"
_D3 = "20261023_D3_Ind4_Flipper_1_100_siR_1_250"
_RAW = "ExportRaw"
_STANDARD = "ExportStandard"


@pytest.fixture(scope="module", name="legacy_catalogues")
def legacy_catalogues_fixture() -> dict[str, list[DatasetInfo]]:
    """Keep optional LIFs and companion PTUs outside the repository."""
    return {
        stem: scan_lif(path)
        for stem in (_D5, _D3)
        if (path := example_path(f"{stem}.lif")) is not None
    }


def _ptu_path(dataset: DatasetInfo, suffix: str, z: int | None) -> Path:
    series = dataset.acquisition_name
    plane = f"_z{z + 1}" if z is not None else ""
    seq = dataset.sequence_index + 1
    name = f"{series}{plane}_seq{seq}.ptu"
    if dataset.source.stem == _D5 and series in ("Series010", "Series014"):
        return dataset.source.parent / f"D5_{series}_{suffix}.sptw" / name
    return dataset.source.with_suffix("") / f"{series}{suffix}.sptw" / name


def _vendor_rows(
    path: Path, dataset: DatasetInfo, row_count: int
) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    """Recover raster X from PicoHarp T3 line markers."""
    info = parse_ptu(path)
    tags = {tag["ident"]: tag["value"] for tag in info["tags"]}
    assert tags["TTResultFormat_TTTRRecType"] == 0x00010303
    assert tags["MeasDesc_Resolution"] == dataset.clock_period_s
    assert tags["TTResult_SyncRate"] == dataset.laser_frequency_hz
    words = np.fromfile(path, dtype="<u4", offset=info["dataOffset"])
    assert len(words) == tags["TTResult_NumberOfRecords"]
    photon = words >> 28 != 15
    arrivals = (words >> 16) & 4095
    wraps = ~photon & (arrivals == 0)
    ticks = np.cumsum(wraps, dtype=np.int64) * 65536 + (words & 65535)
    markers = arrivals & 15
    starts = np.flatnonzero(~photon & (markers == 1))
    stops = np.flatnonzero(~photon & (markers == 2))
    frames = np.flatnonzero(~photon & (markers == 4))
    assert len(starts) == len(stops) == row_count
    assert np.array_equal(
        np.searchsorted(stops, frames),
        np.arange(dataset.height, row_count + 1, dataset.height),
    )
    enclosed = 0
    for start, stop in zip(starts, stops, strict=True):
        valid = photon[start:stop]
        elapsed = ticks[start:stop][valid] - ticks[start]
        x = elapsed * dataset.width // (ticks[stop] - ticks[start])
        enclosed += x.size
        yield x, arrivals[start:stop][valid]
    assert enclosed == np.count_nonzero(photon)


def _closing_pixels(words: np.ndarray, dataset: DatasetInfo) -> np.ndarray:
    """Locate the next cycle start that confirms each singleton."""
    x, _arrivals, first = _selected_raw_vectors(words, dataset, 0)
    starts = np.flatnonzero(first)
    return x[starts[1:][np.diff(starts) == 1]]


@pytest.mark.real_data
@pytest.mark.parametrize("sequence", (0, 1))
@pytest.mark.parametrize(
    ("source", "series", "suffix", "z"),
    [
        (_D5, "Series001", _RAW, None),
        (_D5, "Series001", _STANDARD, None),
        *[
            (_D5, series, _RAW, z)
            for series in ("Series008", "Series010", "Series014")
            for z in range(3)
        ],
        (_D3, "Series008", _RAW, None),
    ],
)
def test_rising_edge_las_x_events(
    legacy_catalogues: dict[str, list[DatasetInfo]],
    source: str,
    series: str,
    suffix: str,
    z: int | None,
    sequence: int,
) -> None:
    """Compare each event's arrival bin and raster position in order."""
    datasets = legacy_catalogues.get(source)
    if not datasets:
        pytest.skip("Optional legacy LIF is unavailable")
    dataset = next(
        item
        for item in datasets
        if item.acquisition_name == series and item.sequence_index == sequence
    )
    path = _ptu_path(dataset, suffix, z)
    if not path.is_file():
        pytest.skip("Optional legacy LAS X PTU is unavailable")
    first, rows = dataset.plane_row_range(z or 0)
    mode = RAW_ALL_PHOTONS if suffix == _RAW else RAW_SINGLE_EVENT
    selected = iter_lmsraw_vectors(dataset, first, rows, mode, lambda: False)
    vendor = _vendor_rows(path, dataset, rows)
    shifted = 0
    with (
        dataset.source.open("rb") as handle,
        RawPreparedReader(dataset) as reader,
    ):
        for (_index, x, arrival), (vendor_x, vendor_arrival), (
            _row,
            data,
        ) in zip(
            selected,
            vendor,
            reader.iter_rows(handle, first, rows),
            strict=True,
        ):
            np.testing.assert_array_equal(arrival, vendor_arrival)
            if mode == RAW_SINGLE_EVENT:
                words = np.frombuffer(data, dtype=">u2")
                shifted += np.count_nonzero(x != vendor_x)
                x = _closing_pixels(words, dataset)
            np.testing.assert_array_equal(x, vendor_x)
    if mode == RAW_SINGLE_EVENT:
        assert shifted == (238465, 493156)[sequence]


@pytest.mark.real_data
@pytest.mark.parametrize("sequence", (0, 1))
@pytest.mark.parametrize(
    ("source", "series", "suffix"),
    [(_D5, "Series001", _STANDARD), (_D3, "Series008", _RAW)],
)
def test_las_x_reflection_switch_keeps_ptu_payload(
    legacy_catalogues: dict[str, list[DatasetInfo]],
    source: str,
    series: str,
    suffix: str,
    sequence: int,
) -> None:
    """Compare every PTU record across each reflection on/off pair."""
    datasets = legacy_catalogues.get(source)
    if not datasets:
        pytest.skip("Optional legacy LIF is unavailable")
    dataset = next(
        item
        for item in datasets
        if item.acquisition_name == series and item.sequence_index == sequence
    )
    paths = [
        _ptu_path(dataset, setting, None)
        for setting in (suffix, f"{suffix}ReflectionFilterOn")
    ]
    if not all(path.is_file() for path in paths):
        pytest.skip("Optional paired reflection exports are unavailable")
    off, on = (inspect_ptu(path) for path in paths)
    assert off.record_sha256 == on.record_sha256
