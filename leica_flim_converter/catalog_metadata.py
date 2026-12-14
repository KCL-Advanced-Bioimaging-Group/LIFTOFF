"""Typed acquisition, layout and detector metadata construction."""

from __future__ import annotations

import mmap
import re
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from math import prod
from pathlib import Path

import numpy as np
from PIL import Image

import lif_flim_forensics as lif

from .catalog_detectors import raw_channels as _raw_channels
from .catalog_detectors import (
    raw_sequence_root,
    sequence_indices,
)
from .catalog_dimensions import (
    DimensionInfo,
    block_dimensions,
    raw_dimensions,
    reference_dimensions,
)
from .catalog_mosaic import attach_mosaic
from .catalog_sequences import attach_detector_metadata, attach_sequence_layout
from .catalog_structure import (
    ElementScope,
    companion_reference,
    element_fragment,
    parse_element,
)
from .catalog_timing import local_timing
from .compressed_index import compressed_index_error, has_compressed_signature
from .data_types import RawChannel
from .dataset import DatasetInfo
from .intensity_preview import (
    float16_preview,
    float32_preview,
    is_float16_preview,
)
from .linked_intensity import scope_intensity
from .partial_compressed import attach_recorded_prefix
from .raw_container import (
    LMSRAW_DETECTOR_TYPES,
    line_header_error,
    raw_format_error,
    validated_line_ends,
)
from .timing import AcquisitionTiming


def _last_text(pattern: str, context: str) -> str | None:
    values = re.findall(pattern, context, flags=re.IGNORECASE)
    return values[-1].strip() if values and values[-1].strip() else None


def _index_label(prefix: str, value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return f"{prefix}{int(float(value)) + 1}"
    except ValueError:
        return value


def _encoded_container_bytes(
    header: tuple[int, ...], declared_size: int
) -> int:
    stream_start, stream_size, table_size = map(int, header[1:4])
    encoded = stream_start + stream_size + table_size
    return (
        encoded
        if 64 <= stream_start <= encoded <= declared_size
        else declared_size
    )


def _resolve_repetition_model(
    decoded_rows: int,
    height: int,
    plane_count: int,
    line_repetitions: int,
    frame_repetitions: int,
) -> tuple[str, int, str]:
    in_row_expected = height * plane_count * frame_repetitions
    explicit_expected = in_row_expected * line_repetitions
    if line_repetitions > 1 and decoded_rows == explicit_expected:
        return (
            "explicit-line-repeat-rows",
            explicit_expected,
            "confirmed (line order inferred)",
        )
    if decoded_rows == in_row_expected:
        model = (
            "in-row-line-accumulation"
            if line_repetitions > 1
            else "frame-repeat-rows"
        )
        return (model, in_row_expected, "confirmed")
    return (
        "unresolved",
        explicit_expected,
        (
            "row-count mismatch: found "
            f"{decoded_rows}"
            "; expected "
            f"{explicit_expected}"
            " with explicit line repeats or "
            f"{in_row_expected}"
            " with in-row accumulation"
        ),
    )


def _preview(image: np.ndarray, size: int = 180) -> Image.Image:
    values = image.astype(np.float64, copy=False)
    nonzero = values[values > 0]
    if nonzero.size:
        low, high = np.percentile(nonzero, (1, 99.8), overwrite_input=True)
    else:
        low, high = (0.0, 1.0)
    scaled = np.clip(
        (values - low) * 255.0 / max(1e-12, high - low), 0, 255
    ).astype(np.uint8)
    result = Image.fromarray(scaled, mode="L")
    result.thumbnail((size, size), Image.Resampling.LANCZOS)
    return result


def _parse_offset_table(
    data: mmap.mmap, block: lif.MemoryBlock | None, payload_size: int
) -> tuple[int, tuple[int, int]]:
    if block is None:
        raise ValueError("Missing linked LMSRAW LineOffsets table")
    if block.declared_size < 40:
        raise ValueError("Damaged LMSRAW LineOffsets header: truncated")
    version, count, described_size, a, b = struct.unpack_from(
        "<5Q", data, block.data_start
    )
    if version != 1:
        raise ValueError(f"Unsupported LMSRAW LineOffsets version {version}")
    if count <= 0 or described_size != payload_size:
        raise ValueError(
            f"Damaged LMSRAW LineOffsets header: row count {count}, "
            f"payload size {described_size}; expected {payload_size} bytes"
        )
    if 40 + count * 16 > block.declared_size:
        raise ValueError(
            f"Damaged LMSRAW LineOffsets table: {count} rows do not fit"
        )
    return count, (a, b)


def _parse_frame_row_starts(
    data: mmap.mmap,
    block: lif.MemoryBlock | None,
    plane_count: int,
    decoded_rows: int,
) -> tuple[int, ...]:
    if block is None or block.declared_size < 16 + plane_count * 8:
        return ()
    version, count = struct.unpack_from("<2Q", data, block.data_start)
    if version != 1 or count != plane_count:
        return ()
    ends = struct.unpack_from(f"<{plane_count}Q", data, block.data_start + 16)
    if (
        not ends
        or ends[-1] != decoded_rows
        or ends[0] <= 0
        or any(
            left >= right for left, right in zip(ends, ends[1:], strict=False)
        )
    ):
        return ()
    return (0,) + tuple(int(value) for value in ends[:-1])


@dataclass(frozen=True)
class _CatalogueIndex:
    """Mapped block groups and shared sparse indexing callbacks."""

    source: Path
    data: mmap.mmap
    xml: str
    scopes: dict[str, ElementScope]
    formats: dict[str, str]
    intensities: list[lif.MemoryBlock]
    line_offset_blocks: list[lif.MemoryBlock]
    frame_offset_blocks: list[lif.MemoryBlock]

    def context(self, block: lif.MemoryBlock) -> str:
        """Return metadata belonging to this exact binary record."""
        scope = self.scopes.get(block.memory_id)
        return scope.context(self.xml) if scope is not None else ""


@dataclass(frozen=True)
class _BlockTiming:
    """Timing and acquisition metadata recovered from the XML
    context.
    """

    element_context: str
    element: ET.Element
    storage_format: str
    path_names: tuple[str, ...]
    acquisition: str
    series: str | None
    time_index: str | None
    z_index: str | None
    acquisition_xml: str | None
    calibration: AcquisitionTiming


@dataclass
class _BlockLayout:
    """Validated line indexes, repetitions and linked detector
    metadata.
    """

    intensity: lif.MemoryBlock | None = None
    frame_text: str | None = None
    line_text: str | None = None
    frame_repetitions: int = 1
    line_repetitions: int = 1
    line_offsets: lif.MemoryBlock | None = None
    line_offset_flags: tuple[int, int] = (0, 0)
    frame_offsets: lif.MemoryBlock | None = None
    plane_row_starts: tuple[int, ...] = ()
    decoded_rows: int = 0
    encoded_bytes: int = 0
    repetition_model: str = "unresolved"
    dimension_status: str = "empty"
    index_issue: str | None = None
    frame_count: int = 0
    default_channel: str | None = None
    default_detector: str | None = None
    raw_channels: list[RawChannel] = field(default_factory=list)
    channel_count: int = 1
    intensity_channels: list[dict] = field(default_factory=list)
    intensity_context: str = ""
    plane_bytes: int = 0


def _block_timing(
    index: _CatalogueIndex, block: lif.MemoryBlock
) -> _BlockTiming:
    scope = index.scopes[block.memory_id]
    context = index.context(block)
    owners = [
        (name, start)
        for name, start in zip(
            scope.path[:-1], scope.ancestry[:-1], strict=True
        )
        if name and name not in ("Project", "FLIM Compressed", "FLIM")
    ]
    acquisition = (
        element_fragment(index.xml, owners[-1][1]) if owners else None
    )
    element = parse_element(context + "</Element>")
    return _BlockTiming(
        context,
        element,
        index.formats[block.memory_id],
        scope.path,
        owners[-1][0] if owners else index.source.stem,
        owners[-2][0] if len(owners) > 1 else None,
        _last_text("<TimeIndex>([^<]+)</TimeIndex>", context),
        _last_text("<ZIndex>([^<]+)</ZIndex>", context),
        acquisition,
        local_timing(element, context, acquisition),
    )


def _companion(
    index: _CatalogueIndex,
    block: lif.MemoryBlock,
    role: str,
    element: ET.Element,
    context: str,
) -> lif.MemoryBlock | None:
    groups = {
        "Intensity": index.intensities,
        "LineOffsets": index.line_offset_blocks,
        "FrameOffsets": index.frame_offset_blocks,
    }
    owner = index.scopes[block.memory_id].ancestry
    siblings = [
        (item, index.scopes[item.memory_id].ancestry[:-1])
        for item in groups[role]
    ]
    if reference := companion_reference(element, context, role):
        for item, parent in siblings:
            if item.memory_id == reference and parent in (owner, owner[:-1]):
                return item
        raise ValueError(f"{role} reference {reference!r} has no owned block")
    choices = [item for item, parent in siblings if parent == owner]
    if not choices and len(owner) > 1:
        shared = [item for item, parent in siblings if parent == owner[:-1]]
        if shared:
            peers = sum(
                index.scopes[memory_id].ancestry[:-1] == owner[:-1]
                for memory_id in index.formats
            )
            if peers == 1:
                choices = shared
            elif role != "Intensity":
                raise ValueError(
                    f"Ambiguous {role} ownership among FLIM blocks"
                )
    if len(choices) > 1:
        raise ValueError(f"Ambiguous {role} ownership for {block.memory_id}")
    return choices[0] if choices else None


def _block_layout(
    index: _CatalogueIndex,
    block: lif.MemoryBlock,
    timing: _BlockTiming,
    dimensions: DimensionInfo,
    intensity: lif.MemoryBlock | None,
) -> _BlockLayout:
    """Resolve line boundaries and repetitions before constructing
    detectors.
    """
    layout = _BlockLayout()
    layout.intensity = intensity
    layout.frame_text = _last_text(
        "<FrameRepetitions>([^<]+)</FrameRepetitions>", timing.element_context
    )
    layout.line_text = _last_text(
        "<LineRepetitions>([^<]+)</LineRepetitions>", timing.element_context
    )
    layout.frame_repetitions = max(1, int(layout.frame_text or 1))
    layout.line_repetitions = max(1, int(layout.line_text or 1))
    layout.line_offsets = layout.frame_offsets = None
    layout.plane_row_starts = ()
    if timing.storage_format == "lmsraw":
        layout.line_offsets = _companion(
            index, block, "LineOffsets", timing.element, timing.element_context
        )
        layout.frame_offsets = _companion(
            index,
            block,
            "FrameOffsets",
            timing.element,
            timing.element_context,
        )
        try:
            layout.decoded_rows, layout.line_offset_flags = (
                _parse_offset_table(
                    index.data, layout.line_offsets, block.declared_size
                )
            )
        except ValueError as error:
            layout.index_issue = str(error)
        layout.encoded_bytes = block.declared_size
        layout.plane_row_starts = _parse_frame_row_starts(
            index.data,
            layout.frame_offsets,
            dimensions.plane_count,
            layout.decoded_rows,
        )
    else:
        if block.declared_size < 64:
            raise ValueError(
                "Damaged compressed acquisition header: truncated"
            )
        container_header = struct.unpack_from(
            "<8Q", index.data, block.data_start
        )
        layout.decoded_rows = int(container_header[5])
        layout.encoded_bytes = _encoded_container_bytes(
            container_header, block.declared_size
        )
    layout.repetition_model, _expected_rows, layout.dimension_status = (
        _resolve_repetition_model(
            layout.decoded_rows,
            dimensions.height,
            dimensions.plane_count,
            layout.line_repetitions,
            layout.frame_repetitions,
        )
    )
    if layout.decoded_rows == 0:
        layout.dimension_status = "empty"
    layout.frame_count = dimensions.plane_count if layout.decoded_rows else 0
    layout.intensity_context = index.context(intensity) if intensity else ""
    channels = re.findall(
        r"<ChannelDescription\b([^>]*)>",
        timing.element_context + layout.intensity_context,
    )
    channel_meta = lif.parse_attrs(channels[0]) if channels else {}
    layout.default_channel = (
        channel_meta.get("NameOfMeasuredQuantity")
        or channel_meta.get("Name")
        or None
    )
    layout.default_detector = _last_text(
        "<DetectorName>([^<]+)</DetectorName>", timing.element_context
    )
    layout.raw_channels = _raw_channels(timing.element_context)
    layout.channel_count = max(
        1,
        dimensions.raw_dimension_values.get(
            "C", len(layout.raw_channels) or 1
        ),
    )
    if not layout.raw_channels:
        layout.raw_channels = [
            {
                "index": 0,
                "name": layout.default_detector,
                "identifier": None,
                "color": layout.default_channel,
            }
        ]
    layout.intensity_channels = [
        lif.parse_attrs(match.group(1))
        for match in re.finditer(
            "<ChannelDescription\\b([^>]*)/>", layout.intensity_context
        )
    ]
    layout.plane_bytes = dimensions.width * dimensions.height * 4
    return layout


def _intensity_summary(
    dataset: DatasetInfo, data: mmap.mmap, layout: _BlockLayout
) -> DatasetInfo:
    """Build the linked preview from the applicable plane layout."""
    start, end = dataset.intensity_start, dataset.intensity_end
    if (
        (dataset.sequence_count > 1 or dataset.stage_count > 1)
        and layout.intensity is not None
        and start is not None
    ):
        return scope_intensity(
            dataset, data, layout.intensity, layout.intensity_context, _preview
        )
    if start is not None and end is not None:
        movie = np.frombuffer(
            data, dtype="<f4", count=(end - start) // 4, offset=start
        ).reshape(-1, dataset.height, dataset.width)
        if np.all(np.isfinite(movie)) and np.all(movie >= 0):
            return replace(
                dataset,
                total_photons=int(np.rint(movie).astype(np.uint64).sum()),
                thumbnail=_preview(movie.sum(axis=0, dtype=np.float64)),
            )
    for load in (float16_preview, float32_preview):
        preview = load(
            data,
            layout.intensity,
            layout.intensity_context,
            dataset.width,
            dataset.height,
            dataset.channel_index,
        )
        if preview is not None:
            return replace(dataset, thumbnail=_preview(preview))
    return dataset


def _channel_dataset(
    index: _CatalogueIndex,
    block: lif.MemoryBlock,
    timing: _BlockTiming,
    dimensions: DimensionInfo,
    layout: _BlockLayout,
    channel_index: int,
) -> DatasetInfo:
    """Build one detector's immutable metadata and linked-intensity
    thumbnail.
    """
    unknown_channel: RawChannel = {
        "index": channel_index,
        "name": None,
        "identifier": None,
        "color": None,
    }
    channel_record = next(
        (
            record
            for record in layout.raw_channels
            if record["index"] == channel_index
        ),
        unknown_channel,
    )
    channel_offset = 0
    if channel_index < len(layout.intensity_channels):
        channel_offset = int(
            layout.intensity_channels[channel_index].get("BytesInc", 0)
        )
    intensity_start = (
        layout.intensity.data_start + channel_offset
        if layout.intensity
        and not is_float16_preview(layout.intensity_context)
        else None
    )
    intensity_end = (
        intensity_start + layout.plane_bytes * dimensions.plane_count
        if intensity_start is not None
        else None
    )
    if (
        layout.intensity
        and intensity_end
        and (intensity_end > layout.intensity.data_end)
    ):
        intensity_start = intensity_end = None
    dataset = DatasetInfo(
        source=index.source,
        memory_id=block.memory_id,
        block_start=block.data_start,
        block_end=block.data_start + layout.encoded_bytes,
        compressed_bytes=layout.encoded_bytes,
        width=dimensions.width,
        height=dimensions.height,
        decoded_rows=layout.decoded_rows,
        intensity_memory_id=layout.intensity.memory_id
        if layout.intensity
        else None,
        intensity_start=intensity_start,
        intensity_end=intensity_end,
        total_photons=None,
        thumbnail=None,
        pixel_size_x_m=dimensions.pixel_x,
        pixel_size_y_m=dimensions.pixel_y,
        spatial_sources=dimensions.spatial_sources,
        clock_period_s=timing.calibration.clock.value,
        laser_frequency_hz=timing.calibration.laser_frequency.value,
        acquisition_name=timing.acquisition,
        series_name=timing.series,
        channel_name=str(channel_record.get("color") or layout.default_channel)
        if channel_record.get("color") or layout.default_channel
        else None,
        timepoint_name=_index_label("t", timing.time_index),
        z_name=_index_label("z", timing.z_index),
        detector_name=channel_record.get("name") or layout.default_detector,
        detector_identifier=channel_record.get("identifier") or None,
        channel_color=channel_record.get("color") or None,
        element_path=timing.path_names,
        frame_count=layout.frame_count,
        z_count=dimensions.z_count,
        t_count=dimensions.t_count,
        z_stride=dimensions.z_stride,
        t_stride=dimensions.t_stride,
        stage_count=dimensions.stage_count,
        stage_stride=dimensions.stage_stride,
        dimension_order=dimensions.dimension_order,
        dimension_status=layout.dimension_status,
        dimension_records=tuple(
            dict(item) for item in dimensions.dimensions_by_id.values()
        ),
        storage_format=timing.storage_format,
        channel_index=channel_index,
        channel_count=layout.channel_count,
        frame_repetitions=layout.frame_repetitions,
        line_repetitions=layout.line_repetitions,
        repetition_storage_model=layout.repetition_model,
        frame_repetitions_source="Leica XML element context"
        if layout.frame_text
        else "default",
        line_repetitions_source="Leica XML element context"
        if layout.line_text
        else "default",
        line_offsets_start=layout.line_offsets.data_start
        if layout.line_offsets
        else None,
        line_offsets_end=layout.line_offsets.data_end
        if layout.line_offsets
        else None,
        plane_row_starts=layout.plane_row_starts,
        excitation_wavelengths_nm=(excitation,)
        if (excitation := channel_record.get("excitation_nm")) is not None
        else (),
        sequence_index=channel_record.get("sequence_index", 0),
        sequence_count=channel_record.get("sequence_count", 1),
        local_detector_index=channel_record.get("detector_index"),
        sequence_detector_count=channel_record.get("detector_count"),
        source_acquisition_xml=timing.acquisition_xml,
        acquisition_timing=timing.calibration,
    )
    if timing.storage_format == "compressed":
        dataset = attach_detector_metadata(dataset, timing.element_context)
    if timing.storage_format == "compressed" and dataset.sequence_count > 1:
        model, _expected, status = _resolve_repetition_model(
            dataset.decoded_rows,
            dataset.height,
            dataset.plane_count,
            dataset.line_repetitions,
            dataset.frame_repetitions,
        )
        dataset = replace(
            dataset, repetition_storage_model=model, dimension_status=status
        )
    dataset = (
        attach_sequence_layout(
            dataset,
            timing.element_context,
            dimensions.raw_order,
            index.data,
            layout.frame_offsets,
            layout.intensity,
            layout.intensity_context,
        )
        if timing.storage_format == "lmsraw"
        else dataset
    )
    if dataset.stage_count > 1:
        dataset = attach_mosaic(dataset, timing.element_context)
    index_issue = _layout_index_issue(dataset, layout)
    if index_issue is not None:
        dataset = replace(
            dataset,
            repetition_storage_model="unresolved",
            dimension_status=index_issue,
        )
    if timing.storage_format == "compressed":
        error = compressed_index_error(index.data, block)
        if error is not None:
            dataset = replace(
                dataset,
                repetition_storage_model="unresolved",
                dimension_status=error,
            )
    dataset = _intensity_summary(dataset, index.data, layout)
    return attach_recorded_prefix(
        dataset,
        index.data,
        block,
        layout.intensity,
        layout.intensity_context,
    )


def _layout_index_issue(
    dataset: DatasetInfo, layout: _BlockLayout
) -> str | None:
    if layout.index_issue:
        return layout.index_issue
    if (
        layout.frame_offsets is not None
        and dataset.sequence_count == 1
        and not dataset.plane_row_starts
    ):
        return "Damaged or unsupported LMSRAW FrameOffsets table"
    if dataset.storage_format == "lmsraw":
        return line_header_error(
            layout.line_offset_flags, dataset.detector_data_type
        ) or raw_format_error(dataset)
    return None


_RAW_CANDIDATE = "undeclared LMSRAW candidate"


def _undeclared_raw_error(
    index: _CatalogueIndex, block: lif.MemoryBlock
) -> str | None:
    """Verify owned indexes and word alignment for undeclared LMSRAW."""
    try:
        context = index.context(block)
        element = parse_element(context + "</Element>")
        lines = _companion(index, block, "LineOffsets", element, context)
        rows, flags = _parse_offset_table(
            index.data, lines, block.declared_size
        )
        raw = raw_sequence_root(context)
        assert raw is not None
        detector_types = {
            detector.findtext("DataType", "").strip()
            for detector in raw.findall(
                "Sequence/SequenceItem/Detectors/Detectors"
            )
        }
        detector_type = (
            next(iter(detector_types)) if len(detector_types) == 1 else None
        )
        if issue := line_header_error(flags, detector_type):
            return issue
        assert lines is not None
        stored = np.frombuffer(
            index.data,
            dtype="<u8",
            count=2 * rows,
            offset=lines.data_start + 40,
        ).reshape(rows, 2)
        validated_line_ends(stored, block.declared_size)
        values = raw_dimensions(raw)
        if not {"X", "Y"} <= values.keys():
            return "Undeclared LMSRAW raster dimensions are incomplete"
        slots = prod(values.get(axis, 1) for axis in "TZS") * max(
            1, len(sequence_indices(context))
        )
        frames = _companion(index, block, "FrameOffsets", element, context)
        if (slots > 1 or frames is not None) and not _parse_frame_row_starts(
            index.data, frames, slots, rows
        ):
            return "Missing or invalid LMSRAW FrameOffsets table"
    except (ValueError, RuntimeError, OverflowError, struct.error) as error:
        return str(error)
    return None


def _catalogue_groups(
    source: Path,
    data: mmap.mmap,
    xml: str,
    blocks: list[lif.MemoryBlock],
    scopes: dict[str, ElementScope],
) -> tuple[_CatalogueIndex, list[lif.MemoryBlock]]:
    """Recognize FLIM storage and index companions by XML ownership."""
    roles: dict[str, list[lif.MemoryBlock]] = {
        name: [] for name in ("Intensity", "LineOffsets", "FrameOffsets")
    }
    formats = {}
    flim_blocks = []
    for block in blocks:
        scope = scopes.get(block.memory_id)
        if scope is None:
            continue
        name = scope.path[-1]
        if name in roles:
            roles[name].append(block)
            continue
        storage = _flim_format(data, block, name, scope.context(xml))
        if storage is not None:
            formats[block.memory_id] = storage
            flim_blocks.append(block)
    index = _CatalogueIndex(
        source,
        data,
        xml,
        scopes,
        formats,
        roles["Intensity"],
        roles["LineOffsets"],
        roles["FrameOffsets"],
    )
    classified = formats.copy()
    for block in flim_blocks:
        if formats[block.memory_id] != _RAW_CANDIDATE:
            continue
        error = _undeclared_raw_error(index, block)
        if error is None:
            classified[block.memory_id] = "lmsraw"
        elif scopes[block.memory_id].path[-1] == "FLIM":
            classified[block.memory_id] = (
                f"Undeclared LMSRAW could not be verified: {error}"
            )
        else:
            del classified[block.memory_id]
    return replace(index, formats=classified), [
        block for block in flim_blocks if block.memory_id in classified
    ]


def _flim_format(
    data: mmap.mmap, block: lif.MemoryBlock, name: str, context: str
) -> str | None:
    raw = raw_sequence_root(context)
    declaration = raw.findtext("Format", "").strip() if raw is not None else ""
    if declaration in ("LMSRAW", "LMSCOMPRESSED"):
        return "lmsraw" if declaration == "LMSRAW" else "compressed"
    conventional_name = name in ("FLIM", "FLIM Compressed")
    if not declaration and has_compressed_signature(data, block):
        return "compressed"
    if not declaration and raw is not None:
        detectors = raw.findall("Sequence/SequenceItem/Detectors/Detectors")
        if detectors and all(
            detector.findtext("DataType", "").strip() in LMSRAW_DETECTOR_TYPES
            for detector in detectors
        ):
            return _RAW_CANDIDATE
    if not conventional_name:
        return None
    if declaration:
        return f"Unsupported FLIM storage format {declaration!r}"
    return (
        "compressed"
        if name == "FLIM Compressed"
        else "Unsupported FLIM storage: no recognised format or container"
    )


def _failed_dataset(
    index: _CatalogueIndex,
    block: lif.MemoryBlock,
    timing: _BlockTiming,
    reason: Exception,
    channel: int = 0,
) -> DatasetInfo:
    """Keep the acquisition diagnostic without assigning a raster."""
    return DatasetInfo(
        source=index.source,
        memory_id=block.memory_id,
        block_start=block.data_start,
        block_end=block.data_end,
        compressed_bytes=block.declared_size,
        width=0,
        height=0,
        decoded_rows=0,
        intensity_memory_id=None,
        intensity_start=None,
        intensity_end=None,
        total_photons=None,
        thumbnail=None,
        pixel_size_x_m=None,
        pixel_size_y_m=None,
        clock_period_s=None,
        laser_frequency_hz=None,
        acquisition_name=timing.acquisition,
        series_name=timing.series,
        element_path=timing.path_names,
        channel_index=channel,
        storage_format=timing.storage_format,
        frame_count=0,
        repetition_storage_model="unresolved",
        dimension_status=f"{block.memory_id}: {reason}",
    )


_CATALOGUE_ERRORS = (
    ValueError,
    KeyError,
    OverflowError,
    struct.error,
    ET.ParseError,
)


def catalogue_block(
    index: _CatalogueIndex, block: lif.MemoryBlock
) -> list[DatasetInfo]:
    """Index one bounded payload and keep its diagnostic on failure."""
    timing = _block_timing(index, block)
    try:
        if timing.storage_format not in ("compressed", "lmsraw"):
            raise ValueError(timing.storage_format)
        intensity = _companion(
            index, block, "Intensity", timing.element, timing.element_context
        )
        reference = reference_dimensions(
            index.context(intensity) if intensity else "", intensity
        )
        dimensions = block_dimensions(
            timing.storage_format, timing.element_context, reference
        )
        incompatible_intensity = bool(reference) and (
            int(reference[1]["NumberOfElements"]) != dimensions.width
            or int(reference[2]["NumberOfElements"]) != dimensions.height
        )
        if incompatible_intensity:
            intensity = None
        layout = _block_layout(index, block, timing, dimensions, intensity)
    except _CATALOGUE_ERRORS as error:
        return [_failed_dataset(index, block, timing, error)]
    datasets = []
    for channel in range(layout.channel_count):
        try:
            dataset = _channel_dataset(
                index, block, timing, dimensions, layout, channel
            )
            if incompatible_intensity:
                dataset = replace(
                    dataset,
                    dimension_status=(
                        f"{dataset.dimension_status} | "
                        "Linked intensity and photon rasters differ"
                    ),
                )
            datasets.append(dataset)
        except _CATALOGUE_ERRORS as error:
            datasets.append(
                _failed_dataset(index, block, timing, error, channel)
            )
    return datasets
