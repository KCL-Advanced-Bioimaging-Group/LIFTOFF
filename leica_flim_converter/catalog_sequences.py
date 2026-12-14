"""Validate sequence-local row ranges independently of T/Z identity."""

from __future__ import annotations

import mmap
import re
import struct
import xml.etree.ElementTree as ET
from dataclasses import replace

import numpy as np

import lif_flim_forensics as lif

from .catalog_detectors import (
    positive_number,
    raw_sequence_root,
    sequence_indices,
)
from .catalog_timing import read_timing
from .dataset import DatasetInfo
from .linked_intensity import validated_intensity_starts
from .spatial_metadata import (
    RAW_ORIENTATION_FIELDS,
    RecordedOrientation,
    raw_image_orientation,
    voxel_calibration,
)
from .timing import recorded_timing


def _frame_ranges(
    data: mmap.mmap,
    block: lif.MemoryBlock | None,
    count: int,
    rows: int,
    *,
    allow_prefix: bool,
) -> tuple[tuple[int, int], ...]:
    if block is None or block.declared_size < 16:
        raise ValueError("Missing or truncated sequence FrameOffsets table")
    version, found = struct.unpack_from("<2Q", data, block.data_start)
    if version != 1:
        raise ValueError(f"Unsupported LMSRAW FrameOffsets version {version}")
    if not 0 < found <= count or (found != count and not allow_prefix):
        raise ValueError(
            f"Damaged FrameOffsets: expected {count} entries, found {found}"
        )
    if block.declared_size < 16 + found * 8:
        raise ValueError("Truncated sequence FrameOffsets table")
    ends = struct.unpack_from(f"<{found}Q", data, block.data_start + 16)
    starts = (0,) + ends[:-1]
    if ends[-1] != rows or any(
        end <= start for start, end in zip(starts, ends, strict=True)
    ):
        raise ValueError(
            "Invalid or non-monotonic sequence FrameOffsets table"
        )
    return tuple(
        (start, end - start) for start, end in zip(starts, ends, strict=True)
    )


def _sequence_slots(
    dataset: DatasetInfo, order: tuple[str, ...], mode: str, ordinal: int
) -> tuple[int, ...]:
    if mode not in ("SequentialFrame", "SequentialStack"):
        raise ValueError(f"Unsupported sequence storage order {mode!r}")
    axes = [
        "Q" if axis == "C" else axis
        for axis in order
        if axis in ("C", "T", "Z", "S")
    ]
    if "Q" not in axes:
        axes = ["Q"] + [
            axis for axis in dataset.dimension_order if axis in ("T", "Z", "S")
        ]
        if mode == "SequentialStack" and "Z" in axes:
            axes.remove("Q")
            axes.insert(axes.index("Z") + 1, "Q")
    if len(set(axes)) != len(axes) or any(
        count > 1 and axis not in axes
        for axis, count in (
            ("T", dataset.t_count),
            ("Z", dataset.z_count),
            ("S", dataset.stage_count),
        )
    ):
        raise ValueError("Incomplete or duplicate sequence dimension order")
    if dataset.z_count > 1:
        stack_order = axes.index("Q") > axes.index("Z")
        if stack_order != (mode == "SequentialStack"):
            raise ValueError("Sequence mode conflicts with declared Z/C order")
    strides = {}
    stride = 1
    sizes = {
        "Q": dataset.sequence_count,
        "T": dataset.t_count,
        "Z": dataset.z_count,
        "S": dataset.stage_count,
    }
    for axis in axes:
        strides[axis] = stride
        stride *= sizes[axis]
    return tuple(
        ordinal * strides["Q"]
        + t * strides.get("T", 0)
        + z * strides.get("Z", 0)
        + stage * strides.get("S", 0)
        for stage, (t, z) in (
            (dataset.plane_stage_index(plane), dataset.plane_indices(plane))
            for plane in range(dataset.plane_count)
        )
    )


def _row_model(
    dataset: DatasetInfo, ranges: tuple[tuple[int, int], ...]
) -> tuple[str, str]:
    base = dataset.height * dataset.frame_repetitions
    explicit = base * dataset.line_repetitions
    lengths = [length for _first, length in ranges]
    if all(length == explicit for length in lengths):
        return (
            "explicit-line-repeat-rows"
            if dataset.line_repetitions > 1
            else "frame-repeat-rows"
        ), "confirmed"
    if all(length == base for length in lengths):
        return (
            "in-row-line-accumulation"
            if dataset.line_repetitions > 1
            else "frame-repeat-rows"
        ), "confirmed"
    if (
        dataset.line_repetitions > 1
        and any(length > base for length in lengths)
        and all(length <= explicit for length in lengths)
    ):
        return "explicit-line-repeat-rows", "partial indexed sequence"
    if dataset.line_repetitions == 1 and all(
        length <= base for length in lengths
    ):
        status = "partial indexed sequence"
        if any(length % dataset.height for length in lengths):
            status += " (incomplete frame pass)"
        return "frame-repeat-rows", status
    raise ValueError(
        f"Sequence {dataset.sequence_index + 1} row-count mismatch: "
        f"{lengths}; "
        f"expected {explicit} or {base} rows per T/Z plane"
    )


def _voxel_sources(*scopes: ET.Element) -> tuple[dict, ...]:
    sources = []
    for axis in ("x", "y", "z"):
        tag = f"VoxelSize{axis.upper()}"
        source = voxel_calibration(axis, None, "RawData")
        for scope, name in zip(
            scopes, ("Detector", "SequenceItem", "RawData"), strict=True
        ):
            if (text := scope.findtext(tag)) is not None:
                source = voxel_calibration(axis, text, name)
                break
        sources.append(source)
    return tuple(sources)


def attach_detector_metadata(
    dataset: DatasetInfo, context: str
) -> DatasetInfo:
    """Bind detector calibration independently of storage grammar."""
    raw = raw_sequence_root(context)
    if raw is None:
        if re.search(rf"<(?:{'|'.join(RAW_ORIENTATION_FIELDS)})\b", context):
            return replace(
                dataset,
                recorded_orientation=RecordedOrientation(
                    issue="FLIM orientation metadata could not be read."
                ),
            )
        return dataset
    fallback = recorded_timing(dataset)
    sequences = raw.findall("Sequence/SequenceItem")
    if not 0 <= dataset.sequence_index < len(sequences):
        timing = read_timing(
            raw,
            ET.Element("SequenceItem"),
            ET.Element("Detectors"),
            context,
            fallback,
        )
        return replace(
            dataset,
            acquisition_timing=timing,
            clock_period_s=timing.clock.value,
            laser_frequency_hz=timing.laser_frequency.value,
            recorded_orientation=raw_image_orientation(raw, dataset),
        )
    sequence = sequences[dataset.sequence_index]
    detector = next(
        (
            item
            for item in sequence.findall("Detectors/Detectors")
            if item.findtext("Detector") == str(dataset.detector_route)
        ),
        None,
    )
    if detector is None:
        return replace(
            dataset,
            acquisition_timing=read_timing(
                raw,
                sequence,
                ET.Element("Detectors"),
                context,
                fallback,
            ),
            clock_period_s=None,
            laser_frequency_hz=None,
            repetition_storage_model="unresolved",
            dimension_status="Sequence detector route is unavailable",
        )
    timing = read_timing(raw, sequence, detector, context, fallback)
    scoped = replace(
        dataset,
        acquisition_timing=timing,
        clock_period_s=timing.clock.value,
        laser_frequency_hz=timing.laser_frequency.value,
        detector_dead_time_s=positive_number(detector.findtext("DeadTime")),
        detector_data_type=detector.findtext("DataType"),
    )
    scoped = replace(
        scoped, recorded_orientation=raw_image_orientation(raw, scoped)
    )
    if scoped.spatial_sources:
        spatial = tuple(
            specific
            if specific["source"].split("/", 1)[0]
            in ("Detector", "SequenceItem")
            else current
            for current, specific in zip(
                scoped.spatial_sources,
                _voxel_sources(detector, sequence, raw),
                strict=True,
            )
        )
        scoped = replace(
            scoped,
            spatial_sources=spatial,
            pixel_size_x_m=spatial[0]["spacingMetres"],
            pixel_size_y_m=spatial[1]["spacingMetres"],
        )
    if dataset.sequence_count <= 1:
        return scoped
    return replace(
        scoped,
        line_repetitions=max(
            1, int(sequence.findtext("LineRepetitions", "1"))
        ),
        frame_repetitions=max(
            1, int(sequence.findtext("FrameRepetitions", "1"))
        ),
    )


def _check_reference_prefix(
    dataset: DatasetInfo,
    data: mmap.mmap,
    intensity: lif.MemoryBlock | None,
    context: str,
    recorded: int,
) -> None:
    """Corroborate absent trailing slots with owned intensity planes."""
    if intensity is None or dataset.intensity_start is None:
        raise ValueError("Short FrameOffsets lacks linked intensity")
    try:
        starts = validated_intensity_starts(dataset, intensity, context)
        for index, start in enumerate(starts[recorded - 1 :], recorded - 1):
            values = np.frombuffer(
                data,
                dtype="<f4",
                count=dataset.width * dataset.height,
                offset=start,
            )
            if (
                not np.all(np.isfinite(values))
                or np.any(values < 0)
                or bool(np.any(values)) != (index == recorded - 1)
            ):
                raise ValueError(
                    "linked intensity differs from indexed planes"
                )
    except (KeyError, ValueError, OverflowError) as error:
        raise ValueError(f"Unverified short FrameOffsets: {error}") from error


def attach_sequence_layout(
    dataset: DatasetInfo,
    context: str,
    order: tuple[str, ...],
    data: mmap.mmap,
    frames: lif.MemoryBlock | None,
    intensity: lif.MemoryBlock | None,
    intensity_context: str,
) -> DatasetInfo:
    """Bind calibration and indexed LMSRAW intervals to a detector."""
    scoped = attach_detector_metadata(dataset, context)
    raw = raw_sequence_root(context)
    if (
        raw is None
        or dataset.sequence_count <= 1
        or scoped.dimension_status == "Sequence detector route is unavailable"
    ):
        return scoped
    try:
        slot_count = dataset.sequence_count * dataset.plane_count
        allow_prefix = (
            scoped.detector_data_type == "RisingEdge"
            and scoped.stage_count == 1
            and scoped.line_repetitions == 1
            and raw.findtext("FrameRepetitionsMarked", "").strip().lower()
            in ("true", "1")
        )
        indexed = _frame_ranges(
            data,
            frames,
            slot_count,
            dataset.decoded_rows,
            allow_prefix=allow_prefix,
        )
        if len(indexed) < slot_count and any(
            length % scoped.height for _, length in indexed[:-1]
        ):
            raise ValueError(
                "Short FrameOffsets has an incomplete nonterminal pass"
            )
        slots = _sequence_slots(
            scoped,
            order,
            raw.findtext("SequentialMode", ""),
            sequence_indices(context).index(dataset.sequence_index),
        )
        recorded = sum(slot < len(indexed) for slot in slots)
        if not recorded or any(
            slot >= len(indexed) for slot in slots[:recorded]
        ):
            raise ValueError(
                "Short FrameOffsets lacks a contiguous recorded sequence"
            )
        ranges = tuple(indexed[slot] for slot in slots[:recorded])
        model, status = _row_model(scoped, ranges)
        if recorded < dataset.plane_count:
            _check_reference_prefix(
                scoped, data, intensity, intensity_context, recorded
            )
            scoped = replace(
                scoped, recorded_plane_count=recorded, frame_count=recorded
            )
            status += f" | {recorded} of {dataset.plane_count} planes recorded"
        return replace(
            scoped,
            plane_row_ranges=ranges,
            plane_row_starts=tuple(first for first, _length in ranges),
            repetition_storage_model=model,
            dimension_status=status,
        )
    except (ValueError, IndexError) as exc:
        return replace(
            scoped,
            repetition_storage_model="unresolved",
            dimension_status=str(exc),
        )
