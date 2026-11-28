"""Read-only PMTiles v3 reader, implemented from the specification.

https://github.com/protomaps/PMTiles/blob/main/spec/v3/spec.md

Only the Python standard library is used. Directories and metadata must use
no compression or gzip (the only internal compressions the stdlib can decode);
tile payloads are returned exactly as stored, along with their compression, so
the web layer can pass them through or decompress them.

Must stay compatible with Python 3.9 (AlmaLinux 9).
"""

from __future__ import annotations

import gzip
import io
import json
import os
import struct
import threading
from array import array
from bisect import bisect_right
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

MAGIC = b"PMTiles"
HEADER_LEN = 127
MAX_DIRECTORY_DEPTH = 4  # root + up to 3 levels of leaves; real archives use 1

COMPRESSION_NAMES = {0: "unknown", 1: "none", 2: "gzip", 3: "br", 4: "zstd"}
TILE_TYPE_NAMES = {0: "unknown", 1: "mvt", 2: "png", 3: "jpeg", 4: "webp", 5: "avif", 6: "mlt"}

# URL extensions accepted for each tile type, first one is the canonical one.
TILE_EXTENSIONS = {
    1: ("mvt", "pbf"),
    2: ("png",),
    3: ("jpg", "jpeg"),
    4: ("webp",),
    5: ("avif",),
    6: ("mlt",),
}
TILE_CONTENT_TYPES = {
    1: "application/vnd.mapbox-vector-tile",
    2: "image/png",
    3: "image/jpeg",
    4: "image/webp",
    5: "image/avif",
    6: "application/vnd.maplibre-tile",
}

_HEADER_STRUCT = struct.Struct("<7sB QQ QQ QQ QQ QQQ BBBB BB iiii B ii")
assert _HEADER_STRUCT.size == HEADER_LEN


class PMTilesError(Exception):
    """The file is not a PMTiles v3 archive this reader can use."""


@dataclass(frozen=True)
class Header:
    spec_version: int
    root_offset: int
    root_length: int
    metadata_offset: int
    metadata_length: int
    leaf_dirs_offset: int
    leaf_dirs_length: int
    tile_data_offset: int
    tile_data_length: int
    addressed_tiles: int
    tile_entries: int
    tile_contents: int
    clustered: bool
    internal_compression: int
    tile_compression: int
    tile_type: int
    min_zoom: int
    max_zoom: int
    min_lon_e7: int
    min_lat_e7: int
    max_lon_e7: int
    max_lat_e7: int
    center_zoom: int
    center_lon_e7: int
    center_lat_e7: int

    @property
    def bounds(self) -> Tuple[float, float, float, float]:
        return (
            self.min_lon_e7 / 1e7,
            self.min_lat_e7 / 1e7,
            self.max_lon_e7 / 1e7,
            self.max_lat_e7 / 1e7,
        )

    @property
    def center(self) -> Tuple[float, float, int]:
        return (self.center_lon_e7 / 1e7, self.center_lat_e7 / 1e7, self.center_zoom)

    @property
    def tile_type_name(self) -> str:
        return TILE_TYPE_NAMES.get(self.tile_type, "unknown")

    @property
    def tile_compression_name(self) -> str:
        return COMPRESSION_NAMES.get(self.tile_compression, "unknown")

    @property
    def internal_compression_name(self) -> str:
        return COMPRESSION_NAMES.get(self.internal_compression, "unknown")


def parse_header(buf: bytes) -> Header:
    """Parse and sanity-check the fixed 127-byte header."""
    if len(buf) < HEADER_LEN:
        raise PMTilesError("file is shorter than a PMTiles header")
    fields = _HEADER_STRUCT.unpack_from(buf, 0)
    if fields[0] != MAGIC:
        if buf[:2] == b"PM":
            raise PMTilesError("this is a PMTiles v1/v2 archive; only v3 is supported")
        raise PMTilesError("not a PMTiles file (bad magic bytes)")
    if fields[1] != 3:
        raise PMTilesError("unsupported PMTiles spec version %d (need 3)" % fields[1])
    header = Header(
        spec_version=fields[1],
        root_offset=fields[2],
        root_length=fields[3],
        metadata_offset=fields[4],
        metadata_length=fields[5],
        leaf_dirs_offset=fields[6],
        leaf_dirs_length=fields[7],
        tile_data_offset=fields[8],
        tile_data_length=fields[9],
        addressed_tiles=fields[10],
        tile_entries=fields[11],
        tile_contents=fields[12],
        clustered=bool(fields[13]),
        internal_compression=fields[14],
        tile_compression=fields[15],
        tile_type=fields[16],
        min_zoom=fields[17],
        max_zoom=fields[18],
        min_lon_e7=fields[19],
        min_lat_e7=fields[20],
        max_lon_e7=fields[21],
        max_lat_e7=fields[22],
        center_zoom=fields[23],
        center_lon_e7=fields[24],
        center_lat_e7=fields[25],
    )
    if header.internal_compression not in (1, 2):
        raise PMTilesError(
            "directories use %s compression; only none and gzip are supported"
            % header.internal_compression_name
        )
    if header.min_zoom > header.max_zoom or header.max_zoom > 31:
        raise PMTilesError("invalid zoom range %d-%d" % (header.min_zoom, header.max_zoom))
    return header


def zxy_to_tile_id(z: int, x: int, y: int) -> int:
    """Hilbert-curve tile ID as defined by PMTiles v3."""
    if z < 0 or z > 31:
        raise ValueError("zoom out of range")
    n = 1 << z
    if not (0 <= x < n and 0 <= y < n):
        raise ValueError("x/y out of range for zoom")
    acc = ((1 << (2 * z)) - 1) // 3  # number of tiles in all lower zooms
    d = 0
    s = n >> 1
    while s > 0:
        rx = 1 if x & s else 0
        ry = 1 if y & s else 0
        d += s * s * ((3 * rx) ^ ry)
        if ry == 0:
            if rx == 1:
                x = n - 1 - x
                y = n - 1 - y
            x, y = y, x
        s >>= 1
    return acc + d


def _read_varint(stream: io.BytesIO) -> int:
    result = 0
    shift = 0
    while True:
        b = stream.read(1)
        if not b:
            raise PMTilesError("truncated varint in directory")
        byte = b[0]
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result
        shift += 7
        if shift > 63:
            raise PMTilesError("varint too long in directory")


class Directory:
    """A decoded directory, stored as compact parallel arrays."""

    __slots__ = ("tile_ids", "run_lengths", "lengths", "offsets")

    def __init__(self, tile_ids: array, run_lengths: array, lengths: array, offsets: array):
        self.tile_ids = tile_ids
        self.run_lengths = run_lengths
        self.lengths = lengths
        self.offsets = offsets

    def __len__(self) -> int:
        return len(self.tile_ids)

    def find(self, tile_id: int) -> Optional[Tuple[int, int, int]]:
        """Return (offset, length, run_length) of the matching entry, or None.

        A run_length of 0 means the entry points at a leaf directory.
        """
        i = bisect_right(self.tile_ids, tile_id) - 1
        if i < 0:
            return None
        run_length = self.run_lengths[i]
        if run_length == 0 or tile_id - self.tile_ids[i] < run_length:
            return (self.offsets[i], self.lengths[i], run_length)
        return None


def deserialize_directory(raw: bytes) -> Directory:
    stream = io.BytesIO(raw)
    count = _read_varint(stream)
    tile_ids = array("Q", bytes(8 * count))
    run_lengths = array("Q", bytes(8 * count))
    lengths = array("Q", bytes(8 * count))
    offsets = array("Q", bytes(8 * count))
    last_id = 0
    for i in range(count):
        last_id += _read_varint(stream)
        tile_ids[i] = last_id
    for i in range(count):
        run_lengths[i] = _read_varint(stream)
    for i in range(count):
        lengths[i] = _read_varint(stream)
    for i in range(count):
        value = _read_varint(stream)
        if value == 0 and i > 0:
            offsets[i] = offsets[i - 1] + lengths[i - 1]
        elif value == 0:
            raise PMTilesError("first directory entry has a relative offset")
        else:
            offsets[i] = value - 1
    return Directory(tile_ids, run_lengths, lengths, offsets)


class PMTilesReader:
    """Thread-safe reader for one archive.

    The file stays open for the reader's lifetime and closes when the reader is
    garbage-collected, so a request still holding an old reader during a
    dataset switch keeps reading the old file safely. Do not close it by hand
    while other threads may use it.
    """

    def __init__(self, path: str, leaf_cache_size: int = 256):
        self.path = path
        self._file = open(path, "rb", buffering=0)
        self._fd = self._file.fileno()
        st = os.fstat(self._fd)
        self.size = st.st_size
        if self.size < HEADER_LEN:
            self._file.close()
            raise PMTilesError("file is only %d bytes, too short to be a PMTiles archive" % self.size)
        try:
            self.header = parse_header(self._pread(0, HEADER_LEN))
            self._check_ranges()
        except PMTilesError:
            self._file.close()
            raise
        self.root = self._load_directory(self.header.root_offset, self.header.root_length)
        self._metadata: Optional[Dict[str, Any]] = None
        self._leaf_cache: "OrderedDict[Tuple[int, int], Directory]" = OrderedDict()
        self._leaf_cache_size = max(0, leaf_cache_size)
        self._lock = threading.Lock()

    def close(self) -> None:
        self._file.close()

    def __del__(self) -> None:
        # Runs once no request holds this reader any more (e.g. after a dataset switch).
        handle = getattr(self, "_file", None)
        if handle is not None:
            handle.close()

    def _check_ranges(self) -> None:
        h = self.header
        for name, offset, length in (
            ("root directory", h.root_offset, h.root_length),
            ("metadata", h.metadata_offset, h.metadata_length),
            ("leaf directories", h.leaf_dirs_offset, h.leaf_dirs_length),
            ("tile data", h.tile_data_offset, h.tile_data_length),
        ):
            if offset + length > self.size:
                raise PMTilesError(
                    "%s extends past end of file (file may be truncated or still uploading)" % name
                )

    def _pread(self, offset: int, length: int) -> bytes:
        chunks = []
        remaining = length
        while remaining > 0:
            chunk = os.pread(self._fd, remaining, offset)
            if not chunk:
                raise PMTilesError("unexpected end of file")
            chunks.append(chunk)
            offset += len(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _decompress_internal(self, data: bytes) -> bytes:
        if self.header.internal_compression == 2:
            try:
                return gzip.decompress(data)
            except (OSError, EOFError) as exc:
                raise PMTilesError("corrupt gzip data in directory or metadata") from exc
        return data

    def _load_directory(self, offset: int, length: int) -> Directory:
        return deserialize_directory(self._decompress_internal(self._pread(offset, length)))

    def _leaf(self, offset: int, length: int) -> Directory:
        key = (offset, length)
        with self._lock:
            cached = self._leaf_cache.get(key)
            if cached is not None:
                self._leaf_cache.move_to_end(key)
                return cached
        directory = self._load_directory(offset, length)
        with self._lock:
            self._leaf_cache[key] = directory
            self._leaf_cache.move_to_end(key)
            while len(self._leaf_cache) > self._leaf_cache_size:
                self._leaf_cache.popitem(last=False)
        return directory

    @property
    def metadata(self) -> Dict[str, Any]:
        """The archive's JSON metadata (empty dict if absent or unreadable)."""
        if self._metadata is None:
            h = self.header
            result: Dict[str, Any] = {}
            if h.metadata_length:
                raw = self._decompress_internal(self._pread(h.metadata_offset, h.metadata_length))
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed, dict):
                        result = parsed
                except (UnicodeDecodeError, ValueError):
                    result = {}
            self._metadata = result
        return self._metadata

    def get_tile(self, z: int, x: int, y: int) -> Optional[bytes]:
        """Return the stored tile bytes (still compressed), or None if absent."""
        tile_id = zxy_to_tile_id(z, x, y)
        h = self.header
        directory = self.root
        for _ in range(MAX_DIRECTORY_DEPTH):
            found = directory.find(tile_id)
            if found is None:
                return None
            offset, length, run_length = found
            if run_length > 0:
                return self._pread(h.tile_data_offset + offset, length)
            directory = self._leaf(h.leaf_dirs_offset + offset, length)
        raise PMTilesError("directory nesting too deep")


def inspect(path: str) -> Dict[str, Any]:
    """Open an archive and return a JSON-friendly summary. Raises PMTilesError."""
    reader = PMTilesReader(path, leaf_cache_size=0)
    try:
        return summarize(reader)
    finally:
        reader.close()


def summarize(reader: PMTilesReader) -> Dict[str, Any]:
    h = reader.header
    meta = reader.metadata
    return {
        "size_bytes": reader.size,
        "tile_type": h.tile_type_name,
        "tile_compression": h.tile_compression_name,
        "min_zoom": h.min_zoom,
        "max_zoom": h.max_zoom,
        "bounds": list(h.bounds),
        "center": list(h.center),
        "addressed_tiles": h.addressed_tiles,
        "basemap_version": _as_str(meta.get("version")),
        "osm_replication_time": _as_str(meta.get("planetiler:osm:osmosisreplicationtime")),
        "name": _as_str(meta.get("name")),
        "attribution": _as_str(meta.get("attribution")),
    }


def _as_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    return str(value)
