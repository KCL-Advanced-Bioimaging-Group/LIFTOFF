"""Bounded validation of compressed row descriptors before preview."""

import mmap
import struct

import numpy as np

import lif_flim_forensics as lif
import patent_guided_deflate_attack as codec

from .dataset import DatasetInfo


def has_compressed_signature(data: mmap.mmap, block: lif.MemoryBlock) -> bool:
    """Recognize an unnamed version-1 stream and its row descriptors."""
    if block.declared_size < 66:
        return False
    version, start, size, _table, wrapper_bits, rows, a, b = (
        struct.unpack_from("<8Q", data, block.data_start)
    )
    if version != 1 or wrapper_bits != 16 or (a, b) != (0, 0):
        return False
    if start < 64 or start + 2 > block.declared_size or size < 2 or not rows:
        return False
    cmf, flags = data[block.data_start + start : block.data_start + start + 2]
    return (
        cmf & 15 == 8
        and cmf >> 4 <= 7
        and not flags & 32
        and ((cmf << 8) | flags) % 31 == 0
        and compressed_index_error(data, block) is None
    )


def compressed_index_error(
    data: mmap.mmap, block: lif.MemoryBlock
) -> str | None:
    """Validate the declared index without decompressing image data."""
    return _index_error(data, block.data_start, block.declared_size)


def _index_error(
    data: mmap.mmap, start: int, size: int, *, indexed_rows: int | None = None
) -> str | None:
    if size < 64:
        return "Compressed acquisition header is truncated"
    header = struct.unpack_from("<8Q", data, start)
    if header[0] != 1:
        return f"Unsupported compressed container version {header[0]}"
    if indexed_rows is not None and header[5] != indexed_rows:
        return "Compressed header row count differs from the catalogue"
    stream_start, stream_size, table_size = header[1:4]
    table_start = stream_start + stream_size
    if stream_start < 64 or table_size % 4 or table_start + table_size > size:
        return "Compressed stream or descriptor table exceeds its memory block"
    values = np.frombuffer(
        data,
        dtype="<u4",
        count=table_size // 4,
        offset=start + table_start,
    )
    return _descriptor_error(values, header[5], stream_size)


def validate_python_compressed_setup(dataset: DatasetInfo) -> None:
    """Check the index and group headers before decoding photons."""
    with (
        dataset.source.open("rb") as source,
        mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data,
    ):
        start, end = dataset.block_start, dataset.block_end
        if not 0 <= start < end <= len(data):
            raise ValueError("Compressed block lies outside the source file")
        if error := _index_error(
            data, start, end - start, indexed_rows=dataset.decoded_rows
        ):
            raise ValueError(error)
        with memoryview(data)[start:end] as block:
            _, stream, lengths, flags = codec.load_container_bytes(block)
            try:
                _, _, errors, _ = codec.decode_descriptor_rows(
                    stream, lengths, flags, keep_rows=False, row_range=(0, 0)
                )
            finally:
                if isinstance(stream, memoryview):
                    stream.release()
        if errors:
            raise ValueError(f"Invalid compressed group header: {errors[0]}")


def _descriptor_error(values, expected_rows, stream_size):
    lengths = values & 0x3FFFFFFF
    flags = values >> 30
    if not values.size or not np.any(lengths):
        return (
            "Compressed row descriptor table is empty; "
            "image rows cannot be located"
        )
    starts = np.flatnonzero(flags == 0)
    stops = np.r_[starts[1:], values.size]
    if not starts.size or starts[0] != 0 or np.any(stops - starts < 3):
        return "Compressed descriptor table has a group without row payload"
    if np.any(flags[starts + 1] != 3):
        return "Compressed descriptor table has invalid control flags"
    rows = values.size - 2 * starts.size
    if rows != expected_rows:
        return (
            f"Compressed descriptor table indexes {rows} rows; "
            f"header declares {expected_rows}"
        )
    if int(lengths.sum(dtype=np.uint64)) > stream_size * 8:
        return "Compressed descriptor bit lengths exceed the recorded stream"
    return None
