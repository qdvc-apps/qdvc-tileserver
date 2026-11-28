"""PMTiles v3 writing helpers, plus three read helpers the region cutter needs.

Intended location: qdvc_tileserver/pmtiles_write.py (standard library only, Python 3.9+).

The read helpers work against the existing qdvc_tileserver.pmtiles.PMTilesReader without
changing it. If you prefer, move them into PMTilesReader as methods (locate, read_at,
metadata_raw); the region cutter only calls them through this module.
"""

from __future__ import annotations

import gzip
import struct
from typing import Optional, Sequence, Tuple

from .pmtiles import HEADER_LEN, MAGIC, MAX_DIRECTORY_DEPTH, PMTilesError, PMTilesReader

ROOT_MAX = 16384 - HEADER_LEN   # the spec wants header + root directory within the first 16 KiB


# ------------------------------------------------------------------ reading helpers

def locate(reader: PMTilesReader, tile_id: int) -> Optional[Tuple[int, int]]:
    """(absolute file offset, length) of the stored blob for tile_id, or None if absent.

    Same walk as PMTilesReader.get_tile, but returns where the bytes are instead of the
    bytes, so the cutter can deduplicate shared blobs and coalesce reads.
    """
    h = reader.header
    directory = reader.root
    for _ in range(MAX_DIRECTORY_DEPTH):
        found = directory.find(tile_id)
        if found is None:
            return None
        offset, length, run_length = found
        if run_length > 0:
            return h.tile_data_offset + offset, length
        directory = reader._leaf(h.leaf_dirs_offset + offset, length)  # noqa: SLF001 (same package)
    raise PMTilesError("directory nesting too deep")


def read_at(reader: PMTilesReader, offset: int, length: int) -> bytes:
    return reader._pread(offset, length)  # noqa: SLF001 (same package)


def metadata_raw(reader: PMTilesReader) -> bytes:
    """The metadata section exactly as stored (still internally compressed)."""
    h = reader.header
    return reader._pread(h.metadata_offset, h.metadata_length) if h.metadata_length else b""  # noqa: SLF001


# ------------------------------------------------------------------ writing

def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def encode_directory(ids: Sequence[int], runs: Sequence[int], lens: Sequence[int],
                     offs: Sequence[int]) -> bytes:
    """Inverse of pmtiles.deserialize_directory (parallel sequences sorted by tile id)."""
    n = len(ids)
    out = bytearray(varint(n))
    last = 0
    for t in ids:
        out += varint(t - last)
        last = t
    for r in runs:
        out += varint(r)
    for ln in lens:
        out += varint(ln)
    for i in range(n):
        if i > 0 and offs[i] == offs[i - 1] + lens[i - 1]:
            out += varint(0)          # "directly after the previous entry"
        else:
            out += varint(offs[i] + 1)
    return bytes(out)


def compress(data: bytes, compression: int) -> bytes:
    if compression == 1:
        return data
    if compression == 2:
        # mtime=0 keeps output byte-identical between runs (stable SHA-256 for the same cut).
        return gzip.compress(data, compresslevel=6, mtime=0)
    raise PMTilesError("cannot write internal compression %d (only none and gzip)" % compression)


def build_directories(ids, runs, lens, offs, compression: int,
                      leaf_size: int = 4096) -> Tuple[bytes, bytes]:
    """Return (root, leaves), compressed. Splits into leaf directories when the root
    would not fit in the first 16 KiB, doubling the leaf size until the root fits."""
    root = compress(encode_directory(ids, runs, lens, offs), compression)
    if len(root) <= ROOT_MAX and len(ids) <= leaf_size:
        return root, b""
    while True:
        leaves = bytearray()
        r_ids, r_runs, r_lens, r_offs = [], [], [], []
        for i in range(0, len(ids), leaf_size):
            sl = slice(i, i + leaf_size)
            enc = compress(encode_directory(ids[sl], runs[sl], lens[sl], offs[sl]), compression)
            r_ids.append(ids[i])
            r_runs.append(0)            # run length 0 = "this entry points at a leaf"
            r_lens.append(len(enc))
            r_offs.append(len(leaves))
            leaves += enc
        root = compress(encode_directory(r_ids, r_runs, r_lens, r_offs), compression)
        if len(root) <= ROOT_MAX:
            return root, bytes(leaves)
        leaf_size *= 2


def build_header(*, root_len: int, meta_len: int, leaves_len: int, data_len: int,
                 addressed: int, entries: int, contents: int, internal_compression: int,
                 tile_compression: int, tile_type: int, min_zoom: int, max_zoom: int,
                 bbox: Tuple[float, float, float, float]) -> bytes:
    """Header for the layout header | root | metadata | leaves | data (clustered)."""
    root_off = HEADER_LEN
    meta_off = root_off + root_len
    leaf_off = meta_off + meta_len
    data_off = leaf_off + leaves_len
    w, s, e, n = bbox
    center_zoom = min(max_zoom, max(min_zoom, 12))
    h = bytearray(MAGIC) + bytes([3])
    h += struct.pack("<11Q", root_off, root_len, meta_off, meta_len, leaf_off, leaves_len,
                     data_off, data_len, addressed, entries, contents)
    h += struct.pack("<6B", 1, internal_compression, tile_compression, tile_type, min_zoom, max_zoom)
    h += struct.pack("<4i", round(w * 1e7), round(s * 1e7), round(e * 1e7), round(n * 1e7))
    h += bytes([center_zoom]) + struct.pack("<2i", round((w + e) / 2 * 1e7), round((s + n) / 2 * 1e7))
    if len(h) != HEADER_LEN:
        raise AssertionError("header is %d bytes" % len(h))
    return bytes(h)
