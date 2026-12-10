"""Recorded tile identities, spatial grid and acquisition positions."""

from __future__ import annotations

from dataclasses import dataclass

MOSAIC_INTEGRATION_ERROR = (
    "Mosaic tiles represent different positions; "
    "choose split export to keep tiles separate"
)


@dataclass(frozen=True)
class TilePosition:
    """One native stage position and its display cell."""

    column: int
    row: int
    field_x: int
    field_y: int
    stage_x_m: float
    stage_y_m: float
    stage_z_m: float


@dataclass(frozen=True)
class MosaicLayout:
    """Tiles in photon-storage order, independent of display order."""

    columns: int
    rows: int
    tiles: tuple[TilePosition, ...]
    flip_x: bool = False
    flip_y: bool = False
    swap_xy: bool = False
    placement_source: str = "TileScanInfo fields"

    @property
    def grid_label(self) -> str:
        """Describe the display extent and count the recorded tiles."""
        shape = f"{self.columns} x {self.rows}"
        count = len(self.tiles)
        if self.placement_source == "Position list":
            return f"{count} stage positions (grid unavailable)"
        if count == self.columns * self.rows:
            return f"{shape} tiles"
        return f"{count} tiles in a {shape} grid"

    def tile_title(self, index: int) -> str:
        """Label a verified cell or an unplaced stage position."""
        tile = self.tiles[index]
        if self.placement_source == "Position list":
            return f"Stage position {index + 1}"
        return f"Tile {tile.row + 1}, {tile.column + 1}"

    def metadata(self, tile_index: int | None = None) -> dict:
        """Keep stage coordinates and matrix interpretation explicit."""
        return {
            "columns": self.columns,
            "rows": self.rows,
            "tileCount": len(self.tiles),
            "tileIndexZeroBased": tile_index,
            "displayMode": "separate unstitched tiles",
            "metadataSource": "TileScanInfo and RawData stage positions",
            "placementSource": self.placement_source,
            "flipX": self.flip_x,
            "flipY": self.flip_y,
            "swapXY": self.swap_xy,
            "tiles": [
                {
                    "indexZeroBased": index,
                    "columnZeroBased": tile.column,
                    "rowZeroBased": tile.row,
                    "fieldX": tile.field_x,
                    "fieldY": tile.field_y,
                    "stagePositionMetres": [
                        tile.stage_x_m,
                        tile.stage_y_m,
                        tile.stage_z_m,
                    ],
                }
                for index, tile in enumerate(self.tiles)
            ],
        }
