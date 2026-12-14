"""Legacy LMSRAW optical settings, recorded planes and packed rows."""

import mmap
import struct
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree as ET

import numpy as np
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog, QMessageBox
from pytestqt.qtbot import QtBot

import lif_flim_forensics as lif
from leica_flim_converter.catalog import scan_lif
from leica_flim_converter.catalog_index import _parse_memblock_record
from leica_flim_converter.dataset import DatasetInfo
from leica_flim_converter.event_flags import RAW_ALL_PHOTONS
from leica_flim_converter.gui import MainWindow
from leica_flim_converter.ics_export import IcsExportOptions, export_ics_blocks
from leica_flim_converter.native_decoder import decode_histogram_plane
from leica_flim_converter.raw_container import RawPreparedReader
from tests.sequence_fixture import _record, mixed_lif


def _set_legacy_metadata(root: ET.Element) -> None:
    raw = root.find(".//RawData")
    assert raw is not None
    ET.SubElement(raw, "FrameRepetitionsMarked").text = "true"
    for seq in raw.findall("Sequence/SequenceItem"):
        for tag, value in (
            ("LineRepetitions", "1"),
            ("FrameRepetitions", "16383"),
        ):
            repetitions = seq.find(tag)
            assert repetitions is not None
            repetitions.text = value
        for detector in seq.findall("Detectors/Detectors"):
            kind, excitation = (
                detector.find("DataType"),
                detector.find("Excitation"),
            )
            assert kind is not None and excitation is not None
            kind.text = "RisingEdge"
            detector.remove(excitation)
    sequence_list = root.find(".//LDM_Block_Sequential_List")
    assert sequence_list is not None
    for i, (setting, wavelength) in enumerate(
        zip(sequence_list, (488, 640), strict=True), 1
    ):
        del setting.attrib["IsEnabledForScanning"]
        setting.set("UserSettingName", f"Seq. {i}")
        ET.SubElement(
            setting,
            "LaserLineSetting",
            LaserLine=str(wavelength),
            IntensityDev="20",
        )
    sequence_list[:] = reversed(sequence_list)


def _legacy_stack(path: Path, populated_tail: bool) -> Path:
    mixed_lif(path, "SequentialStack")
    payloads = []
    with (
        path.open("rb") as handle,
        mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as source,
    ):
        xml, cursor = lif.parse_lif_header(source)
        cursor = source.find(lif.LIF_MARKER, cursor)
        for _ in range(4):
            record = _parse_memblock_record(source, cursor)
            assert record is not None
            _memory_id, size, start = record
            cursor = start + size
            payloads.append(source[start:cursor])
    root = ET.fromstring(xml)
    _set_legacy_metadata(root)
    # Sequence 1 has two full Z planes. Sequence 2 has a partial pass.
    rows = 17
    encoded = payloads[0][: rows * 20]
    intensity = np.frombuffer(payloads[1], dtype="<f4").copy().reshape(4, 4, 4)
    intensity[1, 2:] = int(populated_tail)
    intensity[2:] = 0
    lines = struct.pack("<5Q", 1, rows, len(encoded), 2, 0)
    lines += payloads[2][40 : 40 + rows * 16]
    frames = struct.pack("<5Q", 1, 3, 8, 16, rows)
    updated = (encoded, intensity.tobytes(), lines, frames)
    for memory, payload in zip(root.iter("Memory"), updated, strict=True):
        memory.set("Size", str(len(payload)))
    header_xml = ET.tostring(root, encoding="unicode").encode("utf-16le")
    header = struct.pack(
        "<IIBI", 112, 5 + len(header_xml), 42, len(header_xml) // 2
    )
    path.write_bytes(
        header
        + header_xml
        + b"".join(_record(i, p) for i, p in enumerate(updated, 1))
    )
    return path


@pytest.mark.parametrize("populated_tail", [False, True])
def test_legacy_stack_keeps_optics_and_proven_planes(
    tmp_path: Path, populated_tail: bool
) -> None:
    """Resolve numbered optics and corroborate shorter stacks."""
    source = _legacy_stack(tmp_path / "legacy.lif", populated_tail)
    first, _first_other, second, _second_other = scan_lif(source)
    assert first.excitation_wavelengths_nm == (488.0,)
    assert first.emission_filter_band == "470 - 510 nm"
    assert first.plane_row_ranges == ((0, 8), (8, 8))
    assert first.plane_count == 2
    assert second.excitation_wavelengths_nm == (640.0,)
    assert second.emission_filter_band == "480 - 520 nm"
    if populated_tail:
        assert second.repetition_storage_model == "unresolved"
        with pytest.raises(
            RuntimeError, match="Unverified short FrameOffsets"
        ):
            decode_histogram_plane(second, 0, bins=16)
    else:
        assert second.declared_plane_count == 4
        assert second.plane_count == 1
        assert second.plane_row_ranges == ((16, 1),)
        assert "incomplete frame pass" in second.dimension_status
        native = decode_histogram_plane(second, 0, bins=16)
        python = decode_histogram_plane(
            second, 0, bins=16, prefer_native=False
        )
        np.testing.assert_array_equal(native.counts, python.counts)
        np.testing.assert_array_equal(native.intensity, [[1, 1], [0, 0]])
        with pytest.raises(IndexError):
            second.plane_row_range(1)
        results = export_ics_blocks(
            [first, second], tmp_path / "ics", IcsExportOptions(bins=None)
        )
        assert [result["status"] for result in results] == ["exported"] * 3, (
            results
        )


def test_viewer_can_navigate_beyond_the_shorter_sequence(
    tmp_path: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep recorded planes viewable when a sequence ended early."""
    source = _legacy_stack(tmp_path / "legacy.lif", False)
    monkeypatch.setattr(
        QFileDialog, "getOpenFileNames", lambda *args: ([str(source)], "")
    )
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
    )
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    window.open_button.click()
    qtbot.waitUntil(lambda: window.scan_worker is None, timeout=10000)
    item = next(
        window.block_list.item(i)
        for i in range(window.block_list.count())
        if isinstance(
            window.block_list.item(i).data(Qt.ItemDataRole.UserRole),
            DatasetInfo,
        )
    )
    window.select_block(item)
    qtbot.waitUntil(lambda: window.decode_worker is None, timeout=10000)
    window.pair_selector.set_selection(
        d.key for d in window.datasets if d.detector_route == 0
    )
    qtbot.waitUntil(lambda: window.decode_worker is None, timeout=10000)
    assert len(window.current_channel_group()) == 2
    panels = window._multichannel_channel_panels  # pylint: disable=protected-access
    assert panels is not None and len(panels) == 2
    plane = window.plane_combo.findData(1)
    assert plane >= 0
    window.plane_combo.setCurrentIndex(plane)
    qtbot.waitUntil(lambda: window.decode_worker is None, timeout=10000)
    assert window.cube is not None
    assert window.cube.linear_plane == 1
    assert "plane not recorded" in window.fields["Photons"].text()


@pytest.mark.parametrize("counter", [2, 1])
def test_packed_rows_preserve_an_unrecorded_line(
    raw_dataset: DatasetInfo, counter: int
) -> None:
    """Recover recorded lines only when marker counters agree."""
    marker = 0xA001 | (counter << 8)
    packed = struct.pack(
        ">11H",
        0xA001,
        0xA001,
        0x1006,
        marker,
        0xA001,
        0x1008,
        0xA004,
        0xB004,
        0x100A,
        marker + 1,
        0xA002,
    )
    last = struct.pack(">5H", 0xA301, 0xA001, 0x1004, 0xA302, 0xA002)
    payload = packed + last
    index = struct.pack("<5Q", 1, 4, len(payload), 0, 0)
    index += struct.pack(
        "<8Q", len(packed), 0, len(packed), 0, len(packed), 0, 0, 0
    )
    raw_dataset.source.write_bytes(payload + index)
    dataset = replace(
        raw_dataset,
        block_start=0,
        block_end=len(payload),
        compressed_bytes=len(payload),
        line_offsets_start=len(payload),
        line_offsets_end=len(payload) + len(index),
        decoded_rows=4,
        height=4,
        detector_data_type="RisingEdge",
        detector_dead_time_s=2e-10,
    )
    if counter == 1:
        with pytest.raises(RuntimeError, match="ambiguous line counters"):
            RawPreparedReader(dataset)
        return
    for prefer_native in (False, True):
        cube = decode_histogram_plane(
            dataset,
            0,
            bins=16,
            prefer_native=prefer_native,
            event_flag_mask=RAW_ALL_PHOTONS,
        )
        np.testing.assert_array_equal(
            cube.intensity, [[1, 0], [0, 0], [1, 1], [1, 0]]
        )
