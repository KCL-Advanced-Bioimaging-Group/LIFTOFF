"""Index Leica XML ownership independently of binary record order."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

import lif_flim_forensics as lif
from leica_xml import parse_xml

from .catalog_detectors import raw_sequence_root


@dataclass(frozen=True)
class ElementScope:
    """Identify the exact Element owning a Memory declaration."""

    path: tuple[str, ...]
    ancestry: tuple[int, ...]
    memory_start: int

    def context(self, xml: str) -> str:
        """Return local metadata before the memory declaration."""
        return xml[self.ancestry[-1] : self.memory_start]


_TOKENS = re.compile(
    r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|"
    r"""<Element\b((?:"[^"]*"|'[^']*'|[^'">])*)>|(</Element\s*>)|"""
    r"""<Memory\b((?:"[^"]*"|'[^']*'|[^'">])*)/>""",
    re.DOTALL,
)


def element_scopes(xml: str) -> dict[str, ElementScope]:
    """Recover ownership from a header with XML fragments."""
    scopes: dict[str, ElementScope] = {}
    stack: list[tuple[str, int]] = []
    for token in _TOKENS.finditer(xml):
        opening, closing, memory = token.groups()
        if opening is not None and not opening.rstrip().endswith("/"):
            stack.append(
                (lif.parse_attrs(opening).get("Name", ""), token.start())
            )
        elif closing and stack:
            stack.pop()
        elif memory is not None and stack:
            if memory_id := lif.parse_attrs(memory).get("MemoryBlockID"):
                scopes[memory_id] = ElementScope(
                    tuple(name for name, _ in stack),
                    tuple(start for _, start in stack),
                    token.start(),
                )
    return scopes


def element_fragment(xml: str, start: int) -> str | None:
    """Return one complete Element at a known ancestry position."""
    depth = 0
    for token in _TOKENS.finditer(xml, start):
        opening, closing, _memory = token.groups()
        if opening is not None and not opening.rstrip().endswith("/"):
            depth += 1
        elif closing:
            depth -= 1
            if depth == 0:
                return xml[start : token.end()]
    return None


def parse_element(xml: str) -> ET.Element:
    """Parse a Leica Element fragment, or return an empty element."""
    try:
        return parse_xml(xml)
    except ET.ParseError:
        return ET.Element("Element")


def companion_reference(
    element: ET.Element, context: str, role: str
) -> str | None:
    """Use a role-specific memory ID when the source declares one."""
    raw = raw_sequence_root(context)
    matches = element.findall(f"Data/{role}")
    if raw is not None:
        matches.extend(raw.findall(role))
    ids = {node.get("MemoryBlockID") for node in matches} - {None}
    if len(ids) > 1:
        raise ValueError(f"Ambiguous {role} memory references")
    if ids:
        reference = ids.pop()
        if not reference:
            raise ValueError(f"Empty {role} memory reference")
        return reference
    return None
