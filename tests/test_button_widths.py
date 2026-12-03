"""Text buttons stay compact when their layouts gain room."""

from dataclasses import replace

import pytest
from PySide6.QtWidgets import QHeaderView, QPushButton, QToolButton
from pytestqt.qtbot import QtBot

from leica_flim_converter.dataset import DatasetInfo
from leica_flim_converter.gui import (
    IcsExportDialog,
    MainWindow,
    PtuExportDialog,
)
from tests.test_gui import workspace_fixture

preview_fixture = workspace_fixture


def test_workspace_buttons_fit_their_labels(
    workspace: MainWindow, qtbot: QtBot
) -> None:
    """Keep the file, ROI and graph buttons at their natural widths."""
    plot = workspace.histogram
    buttons = (
        workspace.open_button,
        workspace.clear_button,
        workspace.clear_roi_button,
        plot.reflection.manual_button,
        plot.reflection.detect_button,
        plot.reflection.clear_button,
        workspace.combine_rois_checkbox,
        workspace.image.contrast.log_scale_button,
    )
    for width in (1000, 1650):
        workspace.resize(width, 900)
        plot.grab()
        qtbot.waitUntil(
            lambda: all(
                button.width() == button.sizeHint().width()
                for button in buttons
            )
        )
        assert all(button.width() >= 80 for button in buttons)

    clear = workspace.clear_button
    original_width = clear.width()
    clear.setText("Clear all loaded LIF files")
    qtbot.waitUntil(lambda: clear.width() == clear.sizeHint().width())
    assert clear.width() > original_width

    contrast = workspace.image.contrast
    scale = contrast.log_scale_button
    original_height = scale.height()
    font = scale.font()
    font.setPixelSize(26)
    scale.setFont(font)
    qtbot.waitUntil(
        lambda: (
            scale.size() == scale.sizeHint()
            and contrast.rect().contains(scale.geometry())
        )
    )
    assert scale.height() > original_height


@pytest.mark.parametrize("dialog_type", [IcsExportDialog, PtuExportDialog])
def test_export_buttons_fit_their_labels(
    raw_dataset: DatasetInfo,
    qtbot: QtBot,
    dialog_type: type[IcsExportDialog] | type[PtuExportDialog],
) -> None:
    """Keep the T/Z menu compact when its table column grows."""
    dataset = replace(
        raw_dataset,
        z_count=3,
        decoded_rows=6,
        dimension_order=("Z",),
        z_stride=1,
    )
    dialog = dialog_type([dataset], {})
    qtbot.addWidget(dialog)
    dialog.show()
    header = dialog.table.horizontalHeader()
    header.setSectionResizeMode(7, QHeaderView.ResizeMode.Interactive)
    header.resizeSection(7, 300)
    axis_buttons = dialog.findChildren(QToolButton, "tzSelectionMenuButton")
    button = next(item for item in axis_buttons if item.isVisible())
    qtbot.waitUntil(
        lambda: button.width() == max(80, button.sizeHint().width())
    )
    assert button.width() < header.sectionSize(7)
    assert button.menu() is not None
    for action in dialog.findChildren(QPushButton):
        assert action.width() == max(80, action.sizeHint().width())
