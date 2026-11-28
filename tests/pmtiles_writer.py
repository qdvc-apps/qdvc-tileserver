"""Minimal PMTiles v3 writer used only by the test suite.

Implements de-duplication, run-length entries and root/leaf splitting the same
way the reference writer does, so tests exercise every branch of the reader.
"""

from __future__ import annotations

import gzip
import io
import json
import struct

from qdvc_tileserver.pmtiles import zxy_to_tile_id

ROOT_LIMIT = 16384 - 127


def _varint(out: io.BytesIO, value: int) -> None:
    while value >= 0x80:
        out.write(bytes([(value & 0x7F) | 0x80]))
        value >>= 7
    out.write(bytes([value]))


def serialize_directory(entries) -> bytes:
    """entries: list of (tile_id, offset, length, run_length)."""
    out = io.BytesIO()
    _varint(out, len(entries))
    last = 0
    for tile_id, _, _, _ in entries:
        _varint(out, tile_id - last)
        last = tile_id
    for _, _, _, run_length in entries:
        _varint(out, run_length)
    for _, _, length, _ in entries:
        _varint(out, length)
    for i, (_, offset, _, _) in enumerate(entries):
        prev = entries[i - 1] if i > 0 else None
        if prev is not None and offset == prev[1] + prev[2]:
            _varint(out, 0)
        else:
            _varint(out, offset + 1)
    return gzip.compress(out.getvalue(), mtime=0)


def _roots_and_leaves(entries, leaf_size):
    root, leaves = [], b""
    for i in range(0, len(entries), leaf_size):
        chunk = entries[i : i + leaf_size]
        serialized = serialize_directory(chunk)
        root.append((chunk[0][0], len(leaves), len(serialized), 0))
        leaves += serialized
    return serialize_directory(root), leaves


def write_pmtiles(path, tiles, metadata=None, tile_type=1, gzip_tiles=True,
                  min_zoom=None, max_zoom=None, force_leaves=False, leaf_size=4096):
    """tiles: dict mapping (z, x, y) -> raw (uncompressed) tile bytes."""
    by_id = sorted((zxy_to_tile_id(z, x, y), data) for (z, x, y), data in tiles.items())
    tile_data = io.BytesIO()
    content_offsets = {}
    entries = []
    for tile_id, data in by_id:
        payload = gzip.compress(data, mtime=0) if gzip_tiles else data
        if payload in content_offsets:
            offset = content_offsets[payload]
        else:
            offset = tile_data.tell()
            content_offsets[payload] = offset
            tile_data.write(payload)
        last = entries[-1] if entries else None
        if (last is not None and last[1] == offset and last[0] + last[3] == tile_id):
            entries[-1] = (last[0], last[1], last[2], last[3] + 1)
        else:
            entries.append((tile_id, offset, len(payload), 1))

    root = serialize_directory(entries)
    leaves = b""
    if force_leaves or len(root) > ROOT_LIMIT:
        size = leaf_size
        while True:
            root, leaves = _roots_and_leaves(entries, size)
            if len(root) <= ROOT_LIMIT:
                break
            size *= 2

    meta_bytes = gzip.compress(json.dumps(metadata or {}).encode(), mtime=0)
    zooms = [z for (z, _, _) in tiles] or [0]
    min_z = min(zooms) if min_zoom is None else min_zoom
    max_z = max(zooms) if max_zoom is None else max_zoom

    root_off = 127
    meta_off = root_off + len(root)
    leaf_off = meta_off + len(meta_bytes)
    data_off = leaf_off + len(leaves)
    data = tile_data.getvalue()
    header = struct.pack(
        "<7sB QQ QQ QQ QQ QQQ BBBB BB iiii B ii",
        b"PMTiles", 3,
        root_off, len(root), meta_off, len(meta_bytes),
        leaf_off, len(leaves), data_off, len(data),
        len(by_id), len(entries), len(content_offsets),
        1, 2, 2 if gzip_tiles else 1, tile_type,
        min_z, max_z,
        -1800000000, -850000000, 1800000000, 850000000,
        min_z, 0, 0,
    )
    with open(path, "wb") as f:
        f.write(header + root + meta_bytes + leaves + data)
    return path
