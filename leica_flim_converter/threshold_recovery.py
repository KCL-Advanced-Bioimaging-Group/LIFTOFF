"""Verify recorded frame passes in photon-threshold acquisitions."""

from __future__ import annotations

import struct
import xml.etree.ElementTree as ET
from dataclasses import replace

import numpy as np

from leica_xml import parse_xml

from .catalog_detectors import raw_sequence_root
from .catalog_index import CancelCheck, IndexCancelled, IndexProgress
from .dataset import DatasetInfo, PhotonThresholdStop
from .event_flags import ALL_EVENT_FLAGS
from .histogram_core import DecodeCancelled
from .linked_intensity import read_intensity_plane, validated_intensity_starts
from .native_decoder import decode_histogram_plane
from .source_acquisition import photon_stop_threshold


def _check_recorded_layout(dataset: DatasetInfo, raw_context: str) -> None:
    """Require one recorded raster and a known frame-pass layout."""
    if (
        dataset.declared_plane_count != 1
        or dataset.sequence_count != 1
        or dataset.channel_count != 1
        or dataset.detector_route_count != 1
        or dataset.line_repetitions != 1
    ):
        raise ValueError(
            "Only single-plane, single-detector frame passes are supported"
        )
    orientation = dataset.recorded_orientation
    if orientation is not None and orientation.transform != "identity":
        raise ValueError("The encoded raster orientation is unsupported")
    raw = raw_sequence_root(raw_context)
    if raw is None:
        raise ValueError("The recorded raw layout is unavailable")
    marked = raw.findall("FrameRepetitionsMarked")
    if len(marked) != 1 or (marked[0].text or "").strip().lower() not in (
        "true",
        "1",
    ):
        raise ValueError(
            "The source does not identify recorded frame repetitions"
        )
    sequences = {
        index: item
        for index, item in enumerate(raw.findall("Sequence/SequenceItem"))
        if item.findtext("HasRawData", "true").strip().lower()
        not in ("false", "0")
    }
    if list(sequences) != [dataset.sequence_index]:
        raise ValueError("The recorded sequence is ambiguous")
    sequence = sequences[dataset.sequence_index]
    if (
        int(sequence.findtext("FrameRepetitions", "0"))
        != dataset.frame_repetitions
        or int(sequence.findtext("LineRepetitions", "0")) != 1
    ):
        raise ValueError("The saved repetition settings are ambiguous")
    dimensions = {}
    for axis in raw.findall("Dimensions/Dimension"):
        name = axis.findtext("DimensionIdentifier", "").strip()
        if not name or name in dimensions:
            raise ValueError("The recorded raster dimensions are ambiguous")
        dimensions[name] = int(axis.findtext("Size", "0"))
    if (
        dimensions.pop("X", None) != dataset.width
        or dimensions.pop("Y", None) != dataset.height
        or any(size != 1 for size in dimensions.values())
    ):
        raise ValueError(
            "The recorded raw dimensions do not identify one raster"
        )


def _reference(dataset, intensity, context: str) -> np.ndarray:
    """Require an original, bounded float32 photon-count image."""
    if intensity is None:
        raise ValueError("The owned Leica intensity image is unavailable")
    channels = parse_xml(context + "</Element>").findall(
        "./Data/Image/ImageDescription/Channels/ChannelDescription"
    )
    if len(channels) != 1:
        raise ValueError("The Leica intensity channel is ambiguous")
    channel = channels[0]
    if (
        channel.get("DataType") != "1"
        or channel.get("Resolution") != "32"
        or int(channel.get("BitInc", "0")) != 0
    ):
        raise ValueError(
            "The Leica intensity image has an unsupported sample type"
        )
    starts = validated_intensity_starts(dataset, intensity, context)
    values = read_intensity_plane(
        replace(
            dataset,
            intensity_start=intensity.data_start,
            intensity_end=intensity.data_end,
            intensity_plane_starts=starts,
        ),
        0,
    )
    # Above 2**24 float32 cannot distinguish all consecutive counts.
    if (
        values is None
        or not np.all(np.isfinite(values))
        or np.any(values < 0)
        or np.any(values >= 2**24)
        or not np.array_equal(values, np.floor(values))
    ):
        raise ValueError(
            "The Leica intensity does not contain exact photon counts"
        )
    return values


def _projection(dataset, report, cancelled) -> np.ndarray:
    return decode_histogram_plane(
        dataset,
        0,
        bins=1,
        event_flag_mask=ALL_EVENT_FLAGS,
        progress=report,
        cancelled=cancelled,
    ).intensity


def _verify_passes(dataset, reference, frames, threshold, report, cancelled):
    candidate = replace(
        dataset,
        frame_repetitions=frames,
        repetition_storage_model="frame-repeat-rows",
        plane_row_starts=(0,),
        plane_row_ranges=((0, dataset.decoded_rows),),
    )
    # Keep every encoded event class in one count bin. Detaching the
    # reference also prevents alignment inference during verification.
    probe = replace(
        candidate,
        clock_period_s=None,
        laser_frequency_hz=None,
        intensity_start=None,
        intensity_end=None,
        intensity_plane_starts=(),
        total_photons=None,
    )
    counts = _projection(probe, report, cancelled)
    if not np.array_equal(counts, reference):
        raise ValueError(
            "The photon raster differs from the Leica intensity image"
        )
    final = int(counts.max())
    before = 0
    if frames > 1:
        last = _projection(
            replace(
                probe,
                plane_row_ranges=(
                    (probe.decoded_rows - probe.height, probe.height),
                ),
            ),
            report,
            cancelled,
        )
        if np.any(last > counts):
            raise ValueError(
                "The final indexed pass is inconsistent with the full image"
            )
        before = int((counts - last).max())
    if not before < threshold <= final:
        raise ValueError(
            f"The brightest pixel did not cross {threshold} photons on the "
            f"final pass ({before} before; {final} after)"
        )
    return replace(
        candidate,
        dimension_status=(
            f"Photon threshold verified at frame pass {frames} "
            f"(saved repetition setting {dataset.frame_repetitions})"
        ),
        frame_repetitions_source="Compressed index and Leica intensity",
        photon_threshold_stop=PhotonThresholdStop(
            dataset.frame_repetitions, threshold, before, final
        ),
    )


def attach_threshold_passes(
    dataset: DatasetInfo,
    raw_context: str,
    intensity,
    intensity_context: str,
    report: IndexProgress,
    cancelled: CancelCheck,
) -> DatasetInfo:
    """Recover complete passes after a brightest-pixel stop."""
    # Catalogue failures with a damaged index use their own diagnostic.
    if (
        dataset.storage_format != "compressed"
        or dataset.repetition_storage_model != "unresolved"
        or not dataset.dimension_status.startswith("row-count mismatch:")
    ):
        return dataset
    threshold = photon_stop_threshold(dataset)
    if threshold is None:
        return dataset
    try:
        _check_recorded_layout(dataset, raw_context)
        frames, remainder = divmod(dataset.decoded_rows, dataset.height)
        if remainder or frames <= 0:
            raise ValueError(
                "The index does not contain complete early-stop passes"
            )
        reference = _reference(dataset, intensity, intensity_context)
        if int(reference.max()) < threshold:
            raise ValueError(
                "The stored image never reached the photon threshold"
            )
        report(f"Verifying the photon threshold for {dataset.display_name}")
        if cancelled():
            raise DecodeCancelled("Threshold verification cancelled")
        recovered = _verify_passes(
            dataset, reference, frames, threshold, report, cancelled
        )
        if cancelled():
            raise DecodeCancelled("Threshold verification cancelled")
        return recovered
    except DecodeCancelled as exc:
        raise IndexCancelled("LIF indexing cancelled") from exc
    except IndexCancelled:
        raise
    except (
        ET.ParseError,
        KeyError,
        OSError,
        RuntimeError,
        ValueError,
        struct.error,
    ) as exc:
        return replace(
            dataset,
            dimension_status=(
                f"{dataset.dimension_status}. Threshold stop unverified. {exc}"
            ),
        )
