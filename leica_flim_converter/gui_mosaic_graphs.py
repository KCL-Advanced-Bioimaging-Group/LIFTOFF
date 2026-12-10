"""Pool tile histograms without changing their underlying image data."""

import math

import numpy as np

from .reflection_processing import count_array


def extend_mosaic_graph(
    panel: dict, omitted: tuple[float, float] | None
) -> dict:
    """Show implicit trailing bins without padding the pixel cubes."""
    bins = panel["mosaic_arrival_bins"]

    def extend(values):
        """Use zero outside the marked interval."""
        if values.size == bins:
            return values
        padded = np.zeros(
            bins, dtype=np.float64 if omitted is not None else values.dtype
        )
        padded[: values.size] = values
        if omitted is not None:
            start = max(values.size, math.ceil(omitted[0]))
            padded[start : math.floor(omitted[1]) + 1] = np.nan
        return padded

    return {
        **panel,
        "values": extend(panel["values"]),
        "series": [
            (label, extend(values), color)
            for label, values, color in panel.get("series", ())
        ],
    }


def separated_mosaic_graphs(
    panels: list[dict], hovered_tile: int | None
) -> list[dict]:
    """Keep unhovered tiles on their all-pixel curves."""
    if hovered_tile is None:
        return panels
    return [
        panel
        if panel.get("mosaic_tile_index") in (None, hovered_tile)
        else {
            **panel,
            "series": [("All pixels", panel["values"], panel["color"])],
        }
        for panel in panels
    ]


def combined_mosaic_graphs(panels: list[dict]) -> list[dict]:
    """Sum matching tile curves separately for each recorded pair."""
    if not panels or any(not panel.get("mosaic_pair_key") for panel in panels):
        return panels
    groups: dict[str, list[dict]] = {}
    for panel in panels:
        groups.setdefault(panel["mosaic_pair_key"], []).append(panel)
    result = []
    for tiles in groups.values():
        first = tiles[0]
        dtype = (
            np.float64
            if any(
                np.asarray(tile["values"]).dtype.kind == "f" for tile in tiles
            )
            else np.uint64
        )
        bins = max(len(tile["values"]) for tile in tiles)
        values = np.zeros(bins, dtype=dtype)
        curves = {}
        for tile in tiles:
            values[: len(tile["values"])] += count_array(tile["values"])
            series = tile.get("series") or [
                ("All pixels", tile["values"], tile["color"])
            ]
            for label, counts, color in series:
                if label not in curves:
                    curves[label] = (
                        np.zeros(bins, dtype=dtype),
                        color,
                    )
                curves[label][0][: len(counts)] += count_array(counts)
        result.append(
            {
                **first,
                "title": first["mosaic_pair_title"],
                "values": values,
                "photons": sum(tile["photons"] for tile in tiles),
                "series": [
                    (label, counts, color)
                    for label, (counts, color) in curves.items()
                ],
            }
        )
    return result
