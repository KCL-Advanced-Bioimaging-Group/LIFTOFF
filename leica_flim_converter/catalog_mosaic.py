"""Validate Navigator tile geometry against stage and frame indexes."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from dataclasses import replace

from leica_xml import parse_xml

from .dataset import DatasetInfo
from .mosaic import MosaicLayout, TilePosition

type Cell = tuple[int, int]
type StagePosition = tuple[float, float, float]


def _tile_attachment(acquisition: str | None) -> ET.Element:
    attachments = (
        parse_xml(acquisition).findall(
            "./Data/Image/Attachment[@Name='TileScanInfo']"
        )
        if acquisition
        else []
    )
    if not attachments:
        raise ValueError("TileScanInfo is missing from the acquisition image")
    if len(attachments) != 1:
        raise ValueError("TileScanInfo is ambiguous in the acquisition image")
    return attachments[0]


def _grid_extent(
    fields: list[Cell],
) -> tuple[int, int, int, int]:
    """Keep gaps in recorded field indices, including whole rows."""
    if len(set(fields)) != len(fields):
        raise ValueError("Mosaic grid cells are duplicated")
    xs, ys = zip(*fields, strict=True)
    min_x, min_y = min(xs), min(ys)
    return min_x, min_y, max(xs) - min_x + 1, max(ys) - min_y + 1


def _stage_axis(
    values: tuple[float, ...], pixel_size: float | None
) -> tuple[int, ...] | None:
    """Fit the observed pitch and retain skipped grid lines."""
    tolerance = max(1e-12, max(map(abs, values)) * 1e-9, (pixel_size or 0) / 2)
    groups: list[list[tuple[int, float]]] = []
    for index, value in sorted(enumerate(values), key=lambda item: item[1]):
        if not groups or value - groups[-1][0][1] > 2 * tolerance:
            groups.append([])
        groups[-1].append((index, value))
    if len(groups) == 1:
        return (0,) * len(values)
    levels = [group[0][1] / 2 + group[-1][1] / 2 for group in groups]
    pitch = min(
        right - left for left, right in zip(levels, levels[1:], strict=False)
    )
    if not math.isfinite(pitch) or pitch <= 4 * tolerance:
        return None
    origin = levels[0]
    span = levels[-1] - origin
    # A flat list cannot establish an arbitrarily large empty extent.
    if span / pitch >= len(values) - 0.5:
        return None
    offsets = [round((level - origin) / pitch) for level in levels]
    pitch = span / offsets[-1]
    cells = [0] * len(values)
    for group, cell in zip(groups, offsets, strict=True):
        for index, value in group:
            if abs(value - (origin + cell * pitch)) > tolerance:
                return None
            cells[index] = cell
    return tuple(cells)


def _display_grid(
    fields: list[Cell], positions: list[StagePosition], dataset: DatasetInfo
) -> tuple[list[Cell], str]:
    min_x, min_y, columns, rows = _grid_extent(fields)
    field_cells = [(x - min_x, y - min_y) for x, y in fields]
    if (columns, rows) not in ((len(fields), 1), (1, len(fields))):
        return field_cells, "TileScanInfo fields"
    xs, ys, _ = zip(*positions, strict=True)
    x_cells = _stage_axis(xs, dataset.pixel_size_x_m)
    y_cells = _stage_axis(ys, dataset.pixel_size_y_m)
    sizes = tuple(
        len(set(axis)) if axis is not None else 0
        for axis in (x_cells, y_cells)
    )
    if 1 in sizes:
        return field_cells, "TileScanInfo fields"
    if (
        x_cells is not None
        and y_cells is not None
        and max(sizes) < len(fields)
    ):
        stage_cells = list(zip(x_cells, y_cells, strict=True))
        if len(set(stage_cells)) == len(fields):
            return stage_cells, "Stage coordinates"
    return field_cells, "Position list"


def _layout(dataset: DatasetInfo, raw_context: str) -> MosaicLayout:
    attachment = _tile_attachment(dataset.source_acquisition_xml)
    records = attachment.findall("Tile")
    stages = [
        parse_xml(match.group())
        for match in re.finditer(
            r"<StagePositions\b[^>]*>.*?</StagePositions>",
            raw_context,
            re.DOTALL,
        )
    ]
    if (
        len(records) != dataset.stage_count
        or len(stages) != dataset.stage_count
    ):
        raise ValueError("Mosaic tile/stage counts differ from the S axis")
    fields = [
        (int(item.attrib["FieldX"]), int(item.attrib["FieldY"]))
        for item in records
    ]
    positions = [
        (
            float(record.attrib["PosX"]),
            float(record.attrib["PosY"]),
            float(record.attrib["PosZ"]),
        )
        for record in records
    ]
    stage_positions = [
        (
            float(stage.findtext("X", "nan")),
            float(stage.findtext("Y", "nan")),
            float(stage.findtext("Z", "nan")),
        )
        for stage in stages
    ]
    matched = _match_stages(positions, stage_positions)
    cells, placement = _display_grid(fields, positions, dataset)
    _min_x, _min_y, columns, rows = _grid_extent(cells)
    flip_x, flip_y, swap = _orientation(attachment)
    if swap:
        columns, rows = rows, columns
    tiles = []
    for index, position in zip(matched, stage_positions, strict=True):
        field_x, field_y = fields[index]
        column, row = cells[index]
        if swap:
            column, row = row, column
        if flip_x:
            column = columns - 1 - column
        if flip_y:
            row = rows - 1 - row
        tiles.append(TilePosition(column, row, field_x, field_y, *position))
    return MosaicLayout(
        columns, rows, tuple(tiles), flip_x, flip_y, swap, placement
    )


def _match_stages(
    positions: list[StagePosition], stages: list[StagePosition]
) -> list[int]:
    """Match each tile to the exact stage position in photon storage."""
    matched = set()
    order = []
    for position in stages:
        candidates = [
            index
            for index, other in enumerate(positions)
            if all(
                math.isfinite(value)
                and math.isclose(value, target, rel_tol=1e-9, abs_tol=1e-12)
                for value, target in zip(position, other, strict=True)
            )
        ]
        if len(candidates) != 1 or candidates[0] in matched:
            raise ValueError(
                "Mosaic stage positions are ambiguous or duplicated"
            )
        index = candidates[0]
        matched.add(index)
        order.append(index)
    return order


def _orientation(attachment: ET.Element) -> tuple[bool, bool, bool]:
    flags = [
        attachment.get(name, "0") for name in ("FlipX", "FlipY", "SwapXY")
    ]
    if any(value not in ("0", "1") for value in flags):
        raise ValueError("Invalid mosaic orientation flags")
    return flags[0] == "1", flags[1] == "1", flags[2] == "1"


def attach_mosaic(dataset: DatasetInfo, raw_context: str) -> DatasetInfo:
    """Validate each tile's owned rows before allowing decoding."""
    if dataset.stage_count <= 1:
        return dataset
    try:
        layout = _layout(dataset, raw_context)
        if dataset.repetition_storage_model == "unresolved":
            raise ValueError(dataset.dimension_status)
        if (
            dataset.storage_format == "lmsraw"
            and len(dataset.plane_row_starts) != dataset.plane_count
        ):
            raise ValueError("Mosaic FrameOffsets table is missing or invalid")
        ranges = tuple(
            dataset.plane_row_range(plane)
            for plane in range(dataset.plane_count)
        )
        if any(length != dataset.rows_per_plane for _start, length in ranges):
            raise ValueError("Mosaic frame index has an incomplete tile")
        if (
            any(
                first + length != following
                for (first, length), (following, _next_length) in zip(
                    ranges, ranges[1:], strict=False
                )
            )
            and dataset.sequence_count == 1
        ):
            raise ValueError(
                "Mosaic frame offsets do not bound distinct tiles"
            )
        if dataset.sequence_count == 1 and (
            ranges[0][0] != 0 or sum(ranges[-1]) != dataset.decoded_rows
        ):
            raise ValueError("Mosaic frame offsets do not cover the row table")
        if sum(length for _start, length in ranges) != dataset.indexed_rows:
            raise ValueError("Mosaic row ranges do not cover the acquisition")
        return replace(
            dataset,
            mosaic=layout,
            plane_row_ranges=ranges,
            plane_row_starts=tuple(first for first, _length in ranges),
        )
    except (ValueError, KeyError, ET.ParseError) as error:
        return replace(
            dataset,
            repetition_storage_model="unresolved",
            dimension_status=f"Mosaic: {error}",
        )
