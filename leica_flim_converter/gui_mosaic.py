"""Compose Navigator tiles using their recorded grid cells."""

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter

from .gui_models import MosaicSlot

MOSAIC_TEXT_COLOR = "#f2f6f8"
TILE_CANCELLED = "Decoding cancelled"
TILE_ERROR = "Decoding error"


def _tile_title(dataset, multiple):
    title = dataset.mosaic.tile_title(dataset.tile_index)
    if multiple:
        title += (
            f"\nEx. {dataset.excitation_label}\n"
            f"Em. {dataset.emission_filter_band} ({dataset.detector_name})"
        )
    return title


def _label_font(lines, length, size=None):
    font = QFont("Arial")
    size = max(1, min(64, length // 12 if size is None else size))
    while True:
        font.setPixelSize(size)
        metrics = QFontMetrics(font)
        if size == 1 or all(
            metrics.horizontalAdvance(line) <= length * 0.9 for line in lines
        ):
            return font
        size -= 1


def _edge_tiles(layout):
    """Find the first occupied cell in each column and row."""
    top, left = {}, {}
    for index, tile in sorted(
        enumerate(layout.tiles), key=lambda pair: (pair[1].row, pair[1].column)
    ):
        top.setdefault(tile.column, index)
        left.setdefault(tile.row, index)
    return top, left


def compose_mosaic_images(panels) -> QImage:
    """Show one spatial matrix for each selected recorded pair."""
    first = panels[0]["dataset"]
    layout = first.mosaic
    if layout is None:
        raise ValueError("Mosaic composition requires recorded tile geometry")
    if any(
        panel["dataset"].tile_index is None
        or panel["dataset"].mosaic != layout
        for panel in panels
    ):
        raise ValueError("Mosaic panels have inconsistent tile identities")
    pairs = list(dict.fromkeys(panel["dataset"].pair_key for panel in panels))
    width, height = first.width, first.height
    gap = max(4, width // 128)
    multiple = len(pairs) > 1
    titles = [_tile_title(panel["dataset"], multiple) for panel in panels]
    top_font = _label_font(
        [line for title in titles for line in title.splitlines()], width
    )
    top, left = _edge_tiles(layout)
    side_font = _label_font(
        [layout.tile_title(index) for index in left.values()], height
    )
    header = QFontMetrics(top_font).height() * (3 if multiple else 1) + gap * 2
    gutter = QFontMetrics(side_font).height() + gap * 2
    matrix_stride = gutter + (width + gap) * layout.columns
    image = QImage(
        matrix_stride * len(pairs) - gap,
        header + (height + gap) * layout.rows - gap,
        QImage.Format.Format_RGB32,
    )
    image.fill(QColor("#080b0d"))
    painter = QPainter(image)
    painter.setFont(top_font)
    painter.setPen(QColor(MOSAIC_TEXT_COLOR))
    for panel, title in zip(panels, titles, strict=True):
        dataset = panel["dataset"]
        tile = layout.tiles[dataset.tile_index]
        matrix_left = pairs.index(dataset.pair_key) * matrix_stride
        x = matrix_left + gutter + tile.column * (width + gap)
        y = tile.row * (height + gap)
        if dataset.tile_index == top[tile.column]:
            painter.drawText(
                QRectF(x, 0, width, header),
                Qt.AlignmentFlag.AlignCenter,
                title,
            )
        if dataset.tile_index == left[tile.row]:
            painter.save()
            painter.setFont(side_font)
            painter.translate(matrix_left, y + header + height)
            painter.rotate(-90)
            painter.drawText(
                QRectF(0, 0, height, gutter),
                Qt.AlignmentFlag.AlignCenter,
                layout.tile_title(dataset.tile_index),
            )
            painter.restore()
        if panel["image"] is not None:
            painter.drawImage(x, y + header, panel["image"])
        # The image starts below the matrix-wide top heading.
        panel.update(composite_x=x, composite_y=y, header_height=header)
    painter.end()
    return image


def draw_mosaic_statuses(
    painter: QPainter,
    slots: dict[str, MosaicSlot],
    target: QRectF,
    source: QRectF,
) -> None:
    """Centre status text in each visible unfinished tile."""
    if not source.isValid():
        return
    scale = target.width() / source.width()
    painter.setPen(QColor(MOSAIC_TEXT_COLOR))
    for slot in slots.values():
        if not (status := slot.get("status")):
            continue
        dataset = slot["dataset"]
        x = slot["composite_x"] - source.left()
        y = slot["composite_y"] + slot["header_height"] - source.top()
        rect = QRectF(
            target.left() + x * scale,
            target.top() + y * scale,
            dataset.width * scale,
            dataset.height * scale,
        )
        if rect.intersects(target):
            lines = status.split(" ", 1)
            painter.setFont(
                _label_font(lines, int(rect.width()), int(rect.height() / 4))
            )
            painter.drawText(
                rect, Qt.AlignmentFlag.AlignCenter, "\n".join(lines)
            )


def mosaic_roi_fractions(panels, roi, target):
    """Intersect an ROI with each matching spatial tile."""
    x0, y0, x1, y1 = (float(value) for value in roi)
    left, right = sorted((x0, x1))
    top, bottom = sorted((y0, y1))
    center_x, center_y = (left + right) / 2, (top + bottom) / 2
    owner = min(
        panels,
        key=lambda panel: (
            (center_x - panel["composite_x"] - panel["dataset"].width / 2) ** 2
            + (
                center_y
                - panel.get("composite_y", 0)
                - panel["header_height"]
                - panel["dataset"].height / 2
            )
            ** 2
        ),
    )
    for panel in panels:
        dataset = panel["dataset"]
        if (
            dataset.pair_key != owner["dataset"].pair_key
            or dataset.tile_index != target["dataset"].tile_index
        ):
            continue
        x, y = (
            panel["composite_x"],
            panel.get("composite_y", 0) + panel["header_height"],
        )
        x0, x1 = max(0, left - x), min(dataset.width, right - x)
        y0, y1 = max(0, top - y), min(dataset.height, bottom - y)
        if x1 > x0 and y1 > y0:
            return [
                (
                    x0 / dataset.width,
                    y0 / dataset.height,
                    x1 / dataset.width,
                    y1 / dataset.height,
                )
            ]
    return []


def mosaic_roi_extent(panel, roi):
    """Retain image pixels independently of changing heading heights."""
    dataset = panel["dataset"]
    tile = dataset.mosaic.tiles[dataset.tile_index]
    gap = max(4, dataset.width // 128)
    cell_width = dataset.width + gap
    origin_x = panel["composite_x"] - tile.column * cell_width
    x0, y0, x1, y1 = roi
    return {
        "bounds": (x0 - origin_x, y0, x1 - origin_x, y1),
        "imageSize": (dataset.width, dataset.height),
        "header": panel["header_height"],
    }


def _remap_axis(
    value, old_size, old_header, old_gap, new_size, new_header, new_gap
):
    """Scale the outer heading, then tile pixels and gaps."""
    if old_header and value < old_header:
        return round(value / old_header * new_header, 9)
    cell, offset = divmod(value - old_header, old_size + old_gap)
    if offset <= old_size:
        mapped = offset / old_size * new_size
    else:
        mapped = new_size + (offset - old_size) / old_gap * new_gap
    # Avoid expanding an integer pixel boundary through round-off.
    return round(new_header + cell * (new_size + new_gap) + mapped, 9)


def restore_mosaic_extent(panel, extent):
    """Restore a retained region in the selected pair's tile matrix."""
    dataset = panel["dataset"]
    tile = dataset.mosaic.tiles[dataset.tile_index]
    gap = max(4, dataset.width // 128)
    cell_width = dataset.width + gap
    origin_x = panel["composite_x"] - tile.column * cell_width
    width, height = extent["imageSize"]
    old_gap = max(4, width // 128)
    x0, y0, x1, y1 = extent["bounds"]
    return (
        origin_x + _remap_axis(x0, width, 0, old_gap, dataset.width, 0, gap),
        _remap_axis(
            y0,
            height,
            extent["header"],
            old_gap,
            dataset.height,
            panel["header_height"],
            gap,
        ),
        origin_x + _remap_axis(x1, width, 0, old_gap, dataset.width, 0, gap),
        _remap_axis(
            y1,
            height,
            extent["header"],
            old_gap,
            dataset.height,
            panel["header_height"],
            gap,
        ),
    )


def _relative_bounds(source, roi):
    x0, y0, x1, y1 = roi
    left, right = sorted((x0 - source["x"], x1 - source["x"]))
    top, bottom = sorted((y0 - source["header"], y1 - source["header"]))
    return (
        min(source["width"], max(0.0, left)) / source["width"],
        min(source["height"], max(0.0, top)) / source["height"],
        min(source["width"], max(0.0, right)) / source["width"],
        min(source["height"], max(0.0, bottom)) / source["height"],
    )


def _mirror_parts(layout, roi, source_index):
    """Mirror every intersected tile piece within the source channel."""
    source = layout[source_index]
    sources = (
        [part for part in layout if part.get("pair") == source["pair"]]
        if source.get("tile") is not None and "pair" in source
        else [source]
    )
    mirrors = []
    for part in sources:
        left, top, right, bottom = _relative_bounds(part, roi)
        if right <= left or bottom <= top:
            continue
        for index, target in enumerate(layout):
            if target in sources or target.get("tile") != part.get("tile"):
                continue
            mirrors.append(
                (
                    index,
                    (
                        target["x"] + left * target["width"],
                        target["header"] + top * target["height"],
                        target["x"] + right * target["width"],
                        target["header"] + bottom * target["height"],
                    ),
                )
            )
    return mirrors


def mirror_rectangles(layout, roi):
    """Mirror ROI geometry only between matching spatial tiles."""
    if len(layout) < 2:
        return (None, [])
    try:
        x0, y0, x1, y1 = (float(value) for value in roi)
    except TypeError, ValueError:
        return (None, [])
    center_x = (x0 + x1) / 2.0
    center_y = (y0 + y1) / 2.0
    containing = [
        (index, panel)
        for index, panel in enumerate(layout)
        if panel["x"] <= center_x < panel["x"] + panel["width"]
        and panel["header"] <= center_y < panel["header"] + panel["height"]
    ]
    source_index, _source = (
        containing[0]
        if containing
        else min(
            enumerate(layout),
            key=lambda entry: (
                abs(center_x - (entry[1]["x"] + entry[1]["width"] / 2.0)) ** 2
                + abs(
                    center_y - (entry[1]["header"] + entry[1]["height"] / 2.0)
                )
                ** 2
            ),
        )
    )
    return (
        source_index,
        _mirror_parts(layout, (x0, y0, x1, y1), source_index),
    )
