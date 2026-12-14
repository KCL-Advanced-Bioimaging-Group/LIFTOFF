"""Strict indexed LMSRAW reader and bounded byte batches."""

from __future__ import annotations

import struct

import numpy as np

from .histogram_core import DecodeCancelled
from .linked_intensity import read_intensity_plane

LMSRAW_DETECTOR_TYPES = ("PulseVersion2", "RisingEdge")


def raw_format_error(dataset) -> str | None:
    """Identify unsupported photon words before decoding."""
    if dataset.detector_data_type not in (None, *LMSRAW_DETECTOR_TYPES):
        return (
            "Unsupported LMSRAW detector data type "
            f"{dataset.detector_data_type!r}"
        )
    if not 1 <= dataset.detector_route_count <= 4:
        return (
            f"LMSRAW supports 1-4 routes, found {dataset.detector_route_count}"
        )
    if not 0 <= dataset.detector_route < dataset.detector_route_count:
        return (
            f"LMSRAW detector route {dataset.detector_route} is outside "
            f"the {dataset.detector_route_count} recorded routes"
        )
    return None


def line_header_error(
    flags: tuple[int, int], detector_type: str | None
) -> str | None:
    """Allow the observed legacy flags for the same row-table layout."""
    if flags == (0, 0) or (detector_type == "RisingEdge" and flags == (2, 0)):
        return None
    return (
        f"Unsupported LMSRAW LineOffsets header flags {flags[0]}, {flags[1]}"
    )


def validated_line_ends(
    stored: np.ndarray, payload_size: int, *, allow_repeated: bool = False
) -> np.ndarray:
    """Decode the offset table's validated exclusive row ends."""
    if np.any(stored[:, 1]):
        row = int(np.flatnonzero(stored[:, 1])[0])
        raise RuntimeError(
            f"Unsupported LMSRAW line-offset flags {stored[row, 1]} "
            f"at row {row}"
        )
    if stored[-1, 0] not in (0, payload_size):
        raise RuntimeError(
            "LMSRAW final line offset conflicts with the photon block"
        )
    ends = np.empty(len(stored), dtype=np.uint64)
    ends[:-1] = stored[:-1, 0]
    ends[-1] = payload_size
    if (
        ends[0] == 0
        or np.any(ends[1:] < ends[:-1])
        or (not allow_repeated and np.any(ends[1:] == ends[:-1]))
    ):
        raise RuntimeError("Invalid or non-monotonic LMSRAW line offsets")
    if np.any(ends & 1):
        raise RuntimeError("LMSRAW line offsets do not align to photon words")
    return ends


def _packed_row_ends(payload: bytes, start: int, rows: int) -> np.ndarray:
    """Split a legacy packed span using paired line markers."""
    words = np.frombuffer(payload, dtype=">u2")
    high = words >> 12
    markers = np.flatnonzero(
        ((high == 10) | (high == 11)) & ((words & 15) == 1)
    )
    if markers.size < 4 or markers.size % 2 or markers[0] != 0:
        raise RuntimeError("Repeated LMSRAW offsets lack paired line markers")
    first = markers[::2]
    second = markers[1::2]
    if (
        np.any(second != first + 1)
        or np.any(high[second] != high[second[0]])
        or not np.array_equal(words[-2:], words[[first[-1], second[-1]]] + 1)
    ):
        raise RuntimeError("Repeated LMSRAW offsets lack paired line markers")
    # The first marker carries the low five Y bits. The next marker
    # carries the rest in bits 4-11, independently of the scan tag.
    coordinates = ((words[second] & 0xFF0) * 2) | ((words[first] >> 8) & 31)
    slots = coordinates.astype(np.int32) - int(coordinates[0])
    if slots[-1] != rows - 1 or np.any(np.diff(slots) <= 0):
        raise RuntimeError(
            "Repeated LMSRAW offsets have ambiguous line counters"
        )

    # A counter jump leaves that raster line empty. Use the next marker
    # to end the preceding line without shifting pixels.
    ends = start + np.r_[first[1:] * 2, len(payload)].astype(np.uint64)
    return ends[np.searchsorted(slots, np.arange(rows), side="right") - 1]


def _restore_packed_rows(handle, dataset, ends: np.ndarray) -> None:
    repeated = np.flatnonzero(ends[1:] == ends[:-1]) + 1
    if not repeated.size:
        return
    breaks = np.flatnonzero(np.diff(repeated) != 1) + 1
    for run in np.split(repeated, breaks):
        first, last = int(run[0]) - 1, int(run[-1])
        start = int(ends[first - 1]) if first else 0
        size = int(ends[last]) - start
        rows = last - first + 1
        if (
            rows > 32
            or size > 8 * 1024 * 1024
            or any(first < plane <= last for plane in dataset.plane_row_starts)
        ):
            raise RuntimeError(
                "Repeated LMSRAW offsets span an ambiguous range"
            )
        handle.seek(dataset.block_start + start)
        if len(payload := handle.read(size)) != size:
            raise RuntimeError("Truncated LMSRAW packed row span")
        ends[first : last + 1] = _packed_row_ends(payload, start, rows)


class RawPreparedReader:
    """Hold the compact row table while reading only requested photon
    rows.
    """

    def __init__(self, dataset) -> None:
        if dataset.storage_format != "lmsraw":
            raise ValueError("RawPreparedDecoder requires an LMSRAW dataset")
        if error := raw_format_error(dataset):
            raise RuntimeError(error)
        if dataset.line_offsets_start is None:
            raise RuntimeError("LMSRAW block has no linked LineOffsets table")
        self.dataset = dataset
        with dataset.source.open("rb") as handle:
            handle.seek(dataset.line_offsets_start)
            header = handle.read(40)
            if len(header) != 40:
                raise RuntimeError("Truncated LMSRAW LineOffsets header")
            version, row_count, payload_size, reserved_a, reserved_b = (
                struct.unpack("<5Q", header)
            )
            if version != 1:
                raise RuntimeError(
                    f"Unsupported LMSRAW LineOffsets version {version}"
                )
            if error := line_header_error(
                (reserved_a, reserved_b), dataset.detector_data_type
            ):
                raise RuntimeError(error)
            if (
                not row_count
                or row_count != dataset.decoded_rows
                or payload_size != dataset.compressed_bytes
            ):
                raise RuntimeError(
                    f"Damaged LMSRAW LineOffsets header: "
                    f"{row_count} rows, {payload_size} bytes"
                )
            if (
                dataset.line_offsets_end is not None
                and dataset.line_offsets_start + 40 + row_count * 16
                > dataset.line_offsets_end
            ):
                raise RuntimeError(
                    "Damaged LMSRAW LineOffsets table exceeds its block"
                )
            table = handle.read(row_count * 16)
            if len(table) != row_count * 16:
                raise RuntimeError("Truncated LMSRAW LineOffsets table")
            stored = np.frombuffer(table, dtype="<u8").reshape(row_count, 2)
            rising_edge = dataset.detector_data_type == "RisingEdge"
            self.ends = validated_line_ends(
                stored, payload_size, allow_repeated=rising_edge
            )
            if rising_edge:
                _restore_packed_rows(handle, dataset, self.ends)

    def close(self) -> None:
        """Release owned native handles and mapped source resources."""

    def __enter__(self):
        return self

    def __exit__(self, _type, _value, _traceback) -> None:
        self.close()

    def _plane_rows(self, linear_plane: int) -> tuple[int, int]:
        return self.dataset.plane_row_range(linear_plane)

    def reference_events(self, linear_plane: int | None) -> int | None:
        """Reference events."""
        if linear_plane is None:
            return self.dataset.total_photons
        values = read_intensity_plane(self.dataset, linear_plane)
        if values is None:
            return None
        return int(np.rint(values).astype(np.uint64).sum())

    def iter_batches(
        self, handle, first_row: int, row_count: int, cancelled=None
    ):
        """Read consecutive rows in bounded batches, including on
        network shares.
        """
        limit = first_row + row_count
        row = first_row
        while row < limit:
            if cancelled and cancelled():
                raise DecodeCancelled("LMSRAW histogram decode cancelled")
            start = 0 if row == 0 else int(self.ends[row - 1])
            stop = min(
                limit,
                max(
                    row + 1,
                    int(
                        np.searchsorted(
                            self.ends, start + 8 * 1024 * 1024, side="right"
                        )
                    ),
                ),
            )
            end = int(self.ends[stop - 1])
            handle.seek(self.dataset.block_start + start)
            block = handle.read(end - start)
            if len(block) != end - start:
                raise RuntimeError(
                    f"Truncated LMSRAW photon batch at row {row}"
                )
            yield (row, stop, start, block)
            row = stop

    def iter_rows(
        self, handle, first_row: int, row_count: int, cancelled=None
    ):
        """Compute iter rows."""
        for row, stop, start, block in self.iter_batches(
            handle, first_row, row_count, cancelled
        ):
            view = memoryview(block)
            while row < stop:
                if cancelled and cancelled():
                    raise DecodeCancelled("LMSRAW histogram decode cancelled")
                row_start = 0 if row == 0 else int(self.ends[row - 1])
                row_end = int(self.ends[row])
                yield (row, view[row_start - start : row_end - start])
                row += 1
