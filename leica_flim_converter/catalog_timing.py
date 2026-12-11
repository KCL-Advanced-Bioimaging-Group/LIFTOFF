"""Read timing from detector, sequence, then acquisition scope."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from .catalog_detectors import positive_number
from .catalog_structure import parse_element
from .timing import AcquisitionTiming, TimingValue


def read_timing(
    raw: ET.Element,
    sequence: ET.Element,
    detector: ET.Element,
    context: str,
    fallback: AcquisitionTiming | None = None,
) -> AcquisitionTiming:
    """Retain exact values and the scope that supplied each field."""
    return _timing(
        ((detector, "Detector"), (sequence, "SequenceItem"), (raw, "RawData")),
        context,
        fallback or AcquisitionTiming(),
    )


def _data_scope(element: ET.Element) -> ET.Element:
    data = element.find("Data")
    return data if data is not None else ET.Element("Data")


def local_timing(
    element: ET.Element, context: str, acquisition: str | None
) -> AcquisitionTiming:
    """Read legacy timing from the owning elements' direct Data."""
    return _timing(
        (
            (_data_scope(element), "FLIM/Data"),
            (
                _data_scope(parse_element(acquisition or "")),
                "Acquisition/Data",
            ),
        ),
        context,
        AcquisitionTiming(),
    )


def _timing(
    scopes: tuple[tuple[ET.Element, str], ...],
    context: str,
    fallback: AcquisitionTiming,
) -> AcquisitionTiming:
    def quantity(tag: str, default: TimingValue) -> TimingValue:
        for scope, name in scopes:
            if nodes := scope.findall(tag):
                values = {
                    positive_number(node.text) if len(node) == 0 else None
                    for node in nodes
                }
                value = values.pop() if len(values) == 1 else None
                return TimingValue(
                    value,
                    default.units,
                    f"{name}/{tag}",
                    "recorded" if value is not None else "unavailable",
                )
        return default

    return AcquisitionTiming(
        clock=quantity("ClockPeriod", fallback.clock),
        laser_frequency=quantity(
            "LaserPulseFrequency", fallback.laser_frequency
        ),
        pixel_dwell=quantity("PixelTime", fallback.pixel_dwell),
        line_period=quantity("LineTime", fallback.line_period),
        frame_period=quantity("FrameTime", fallback.frame_period),
        timestamp_lists_xml=tuple(
            re.findall(
                r"<TimeStampList\b[^>]*(?:/>|>.*?</TimeStampList>)",
                context,
                re.DOTALL,
            )
        ),
    )
