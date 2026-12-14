"""Owned raster sizes, plane order and spatial calibration."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import lif_flim_forensics as lif
from leica_xml import parse_xml

from .catalog_detectors import raw_sequence_root
from .spatial_metadata import (
    dimension_calibration,
    reconcile_spatial_sources,
    voxel_calibration,
)


def _count(value: str | None, label: str) -> int:
    if value is None:
        raise ValueError(f"Missing {label}")
    try:
        count = int(value)
    except ValueError as error:
        raise ValueError(f"Invalid {label} {value!r}") from error
    if count < 1:
        raise ValueError(f"Invalid {label} {value!r}")
    return count


def raw_dimensions(raw: ET.Element) -> dict[str, int]:
    """Read unique recorded dimension counts in storage order."""
    values: dict[str, int] = {}
    for dimension in raw.findall("Dimensions/Dimension"):
        axis = (dimension.findtext("DimensionIdentifier") or "").strip()
        if not axis or axis in values:
            raise ValueError(f"Missing or duplicate LMSRAW dimension {axis!r}")
        values[axis] = _count(dimension.findtext("Size"), f"{axis} dimension")
    return values


def _image_dimensions(context: str) -> dict[int, dict]:
    """Read image dimensions inside the selected memory owner's XML."""
    descriptions = re.findall(
        r"<ImageDescription\b[^>]*(?<!/)>.*?</ImageDescription\s*>",
        context,
        re.DOTALL,
    )
    if not descriptions:
        return {}
    if len(descriptions) != 1:
        raise ValueError("Ambiguous ImageDescription in the memory element")
    records = {}
    for node in parse_xml(descriptions[0]).findall(
        "Dimensions/DimensionDescription"
    ):
        identifier = _count(node.get("DimID"), "image dimension ID")
        if identifier in records:
            raise ValueError(f"Duplicate image dimension ID {identifier}")
        records[identifier] = dict(node.attrib)
    return records


def reference_dimensions(
    context: str, intensity: lif.MemoryBlock | None
) -> dict[int, dict]:
    """Use an owned image whose raster fits its block."""
    if intensity is None:
        return {}
    try:
        records = _image_dimensions(context)
        width = _count(
            records[1].get("NumberOfElements"), "reference X dimension"
        )
        height = _count(
            records[2].get("NumberOfElements"), "reference Y dimension"
        )
        sample = int(records[1].get("BytesInc", 0))
        row_bytes = int(records[2].get("BytesInc", 0))
    except KeyError, ValueError, ET.ParseError:
        return {}
    if (
        sample not in (2, 4)
        or row_bytes != width * sample
        or width * height * sample > intensity.declared_size
    ):
        return {}
    return records


@dataclass
class DimensionInfo:
    """Spatial calibration and Leica's native T/Z dimension order."""

    dimensions_by_id: dict[int, dict] = field(default_factory=dict)
    raw_dimension_values: dict[str, int] = field(default_factory=dict)
    raw_order: tuple[str, ...] = ()
    width: int = 0
    height: int = 0
    z_count: int = 1
    t_count: int = 1
    stage_count: int = 1
    pixel_x: float | None = None
    pixel_y: float | None = None
    spatial_sources: tuple[dict, ...] = ()
    z_stride: int = 0
    t_stride: int = 0
    stage_stride: int = 0
    dimension_order: tuple[str, ...] = ()

    @property
    def plane_count(self) -> int:
        """Count independent T/Z/stage planes."""
        return self.z_count * self.t_count * self.stage_count


_IMAGE_AXES = {1: "X", 2: "Y", 3: "Z", 4: "T", 10: "S"}


def _compatible_reference(
    records: dict[int, dict],
    values: dict[str, int],
    reference: dict[int, dict],
) -> dict[int, dict]:
    """Check recorded dimensions before taking linked image metadata."""
    known = values.copy()
    for identifier, axis in _IMAGE_AXES.items():
        if identifier in records:
            count = _count(
                records[identifier].get("NumberOfElements"),
                f"{axis} dimension",
            )
            if axis in known and known[axis] != count:
                raise ValueError(f"Conflicting recorded {axis} dimensions")
            known[axis] = count
    if any(
        known[axis] != int(reference[identifier]["NumberOfElements"])
        for identifier, axis in ((1, "X"), (2, "Y"))
        if axis in known and identifier in reference
    ):
        return {}
    # Linked images can cover only a prefix of a reserved T/Z stack.
    return {
        identifier: record
        for identifier, record in reference.items()
        if (axis := _IMAGE_AXES.get(identifier)) is None
        or axis not in known
        or str(known[axis]) == record.get("NumberOfElements")
    }


def block_dimensions(
    storage_format: str, context: str, reference: dict[int, dict]
) -> DimensionInfo:
    """Preserve spatial calibration and verified plane strides."""
    raw = raw_sequence_root(context)
    values = raw_dimensions(raw) if raw is not None else {}
    local = _image_dimensions(context)
    linked = _compatible_reference(local, values, reference)
    records = linked | local
    _check_plane_order(local, values)
    if storage_format == "lmsraw":
        if raw is None:
            raise ValueError("Missing or damaged LMSRAW RawData metadata")
        dimensions = _raw_layout(raw, values, records, local)
    else:
        dimensions = _image_layout(records, values)
    raw_sources = tuple(
        voxel_calibration(
            axis,
            raw.findtext(f"VoxelSize{axis.upper()}")
            if raw is not None
            else None,
            "RawData",
        )
        for axis in ("x", "y", "z")
    )
    image_sources = tuple(
        reconcile_spatial_sources(
            dimension_calibration(axis, local.get(identifier, {})),
            dimension_calibration(axis, linked.get(identifier, {})),
        )
        for axis, identifier in (("x", 1), ("y", 2), ("z", 3))
    )
    if storage_format == "lmsraw":
        primary, alternate = raw_sources, image_sources
    else:
        primary, alternate = image_sources, raw_sources
    dimensions.spatial_sources = tuple(
        reconcile_spatial_sources(preferred, other)
        for preferred, other in zip(primary, alternate, strict=True)
    )
    dimensions.pixel_x = dimensions.spatial_sources[0]["spacingMetres"]
    dimensions.pixel_y = dimensions.spatial_sources[1]["spacingMetres"]
    return dimensions


def _check_plane_order(
    records: dict[int, dict], values: dict[str, int]
) -> None:
    """Compare explicit storage orders inside the photon owner."""
    stride = {
        axis: _count(records[i]["BytesInc"], f"{axis} plane byte stride")
        for i, axis in _IMAGE_AXES.items()
        if axis in "ZTS"
        and values.get(axis, 1) > 1
        and records.get(i, {}).get("BytesInc")
    }
    if len(stride) > 1 and (
        len(set(stride.values())) != len(stride)
        or tuple(sorted(stride, key=stride.__getitem__))
        != tuple(axis for axis in values if axis in stride)
    ):
        raise ValueError("Conflicting recorded T/Z/stage plane order")


def _raw_layout(
    raw: ET.Element,
    values: dict[str, int],
    records: dict[int, dict],
    local: dict[int, dict],
) -> DimensionInfo:
    if "X" not in values or "Y" not in values:
        _fill_raw_xy(raw, values, records)
    for axis in ("X", "Y"):
        if axis not in values:
            raise ValueError(f"Missing {axis} dimension in LMSRAW metadata")
    if any(
        axis not in values
        and int(local.get(i, {}).get("NumberOfElements", 1)) > 1
        for i, axis in ((3, "Z"), (4, "T"), (10, "S"))
    ):
        if len(raw.findall("Sequence/SequenceItem")) > 1:
            raise ValueError("Incomplete LMSRAW sequence dimension order")
        image_layout = _image_layout(local, values)
        for identifier, axis in _IMAGE_AXES.items():
            if axis in image_layout.dimension_order and axis not in values:
                values[axis] = int(local[identifier]["NumberOfElements"])
        order = image_layout.dimension_order
    else:
        order = tuple(axis for axis, size in values.items() if size > 1)
    dimensions = DimensionInfo(
        width=values["X"],
        height=values["Y"],
        z_count=values.get("Z", 1),
        t_count=values.get("T", 1),
        stage_count=values.get("S", 1),
        raw_dimension_values=values,
        raw_order=order,
        dimensions_by_id=local,
    )
    dimensions.dimension_order = tuple(
        axis
        for axis in dimensions.raw_order
        if axis in ("X", "Y", "Z", "T", "S")
    )
    _plane_strides(dimensions, dimensions.dimension_order)
    return dimensions


def _fill_raw_xy(
    raw: ET.Element, values: dict[str, int], reference: dict[int, dict]
) -> None:
    if not {1, 2} <= reference.keys() or any(
        raw.findtext(flag, "false").strip().lower() not in ("false", "0")
        for flag in ("SwapImageXY", "InvertImageX", "InvertImageY")
    ):
        return
    image = {
        axis: _count(
            reference[identifier].get("NumberOfElements"), f"{axis} dimension"
        )
        for identifier, axis in ((1, "X"), (2, "Y"))
    }
    if all(values.get(axis, count) == count for axis, count in image.items()):
        for axis, count in image.items():
            values.setdefault(axis, count)


def _image_layout(
    records: dict[int, dict], values: dict[str, int]
) -> DimensionInfo:
    dimensions = DimensionInfo(
        width=values.get("X")
        or _count(records.get(1, {}).get("NumberOfElements"), "X dimension"),
        height=values.get("Y")
        or _count(records.get(2, {}).get("NumberOfElements"), "Y dimension"),
        dimensions_by_id=records,
    )
    varying = set()
    strides = {}
    for identifier, axis, name in (
        (3, "Z", "z_count"),
        (4, "T", "t_count"),
        (10, "S", "stage_count"),
    ):
        record = records.get(identifier, {})
        count = values.get(axis) or _count(
            record.get("NumberOfElements", "1"), f"{axis} dimension"
        )
        setattr(dimensions, name, count)
        if count > 1:
            varying.add(axis)
            if stride := record.get("BytesInc"):
                strides[axis] = _count(stride, f"{axis} plane byte stride")
    if len(set(strides.values())) != len(strides):
        raise ValueError(
            "Ambiguous compressed plane order: duplicate byte strides"
        )
    raw_order = tuple(axis for axis in values if axis in varying)
    if len(varying) <= 1:
        order = tuple(varying)
    elif len(raw_order) == len(varying):
        order = raw_order
    elif len(strides) == len(varying):
        order = tuple(sorted(strides, key=strides.__getitem__))
    else:
        raise ValueError("Image plane order cannot be verified")
    dimensions.dimension_order = ("X", "Y") + order
    _plane_strides(dimensions, dimensions.dimension_order)
    return dimensions


def _plane_strides(dimensions: DimensionInfo, order: tuple[str, ...]) -> None:
    stride = 1
    for axis in order:
        if axis == "Z":
            dimensions.z_stride = stride
            stride *= dimensions.z_count
        elif axis == "T":
            dimensions.t_stride = stride
            stride *= dimensions.t_count
        elif axis == "S":
            dimensions.stage_stride = stride
            stride *= dimensions.stage_count
