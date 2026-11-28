"""Cut a regional PMTiles archive out of the live archive on local disk.

Intended location: qdvc_tileserver/region_extract.py (standard library only, Python 3.9+).

Algorithm (tiles are never decompressed or re-encoded):
1. Enumerate every tile (z, x, y) inside the bbox for z in [minzoom, maxzoom], convert to
   tile ids and sort them. Sorted lookups keep the leaf-directory cache warm.
2. Look each id up in the source. Absent tiles are simply skipped.
3. Give every distinct source blob a new offset in order of first use, so the output is
   clustered, and merge consecutive ids that share a blob into run-length entries. Planet
   builds store one blob for millions of identical ocean tiles, so this matters a lot.
4. Write header | root | metadata | leaves | data, copying blobs byte for byte and
   coalescing reads of blobs that sit next to each other in the source.
"""

from __future__ import annotations

import math
import os
import random
from array import array
from bisect import bisect_left
from dataclasses import dataclass
from typing import Callable, Dict, Iterator, Optional, Tuple

from .pmtiles import PMTilesReader, zxy_to_tile_id
from .pmtiles_write import build_directories, build_header, locate, metadata_raw, read_at

MERCATOR_MAX_LAT = 85.05112878
DEFAULT_MAX_TILES = 4000000
EXACT_ESTIMATE_LIMIT = 600000      # above this, estimate() samples instead of planning
SAMPLE_SIZE = 20000
MAX_COALESCED_READ = 8 * 1024 * 1024
# Largest group of tile ids sorted in one call. sorted() holds the GIL throughout, and the
# cutter shares its process with tile serving: one sort of 3.4 million ids stalled every
# tile request for 0.4-1.6 s. Groups of at most 4**8 ids sort in a few milliseconds.
SORT_GROUP_SHIFT = 16  # bits = 2 * 8 Hilbert levels

BBox = Tuple[float, float, float, float]
Progress = Optional[Callable[[float], None]]


class ExtractError(Exception):
    """A request the cutter can't satisfy (bad bbox, too large, nothing there)."""


def _tile_x(lon: float, z: int) -> int:
    n = 1 << z
    return min(max(int(math.floor((lon + 180.0) / 360.0 * n)), 0), n - 1)


def _tile_y(lat: float, z: int) -> int:
    n = 1 << z
    lat = min(max(lat, -MERCATOR_MAX_LAT), MERCATOR_MAX_LAT)
    r = math.radians(lat)
    return min(max(int(math.floor((1 - math.asinh(math.tan(r)) / math.pi) / 2 * n)), 0), n - 1)


def tile_ranges(bbox: BBox, minzoom: int, maxzoom: int) -> Iterator[Tuple[int, int, int, int, int]]:
    """Yield (z, x0, x1, y0, y1) inclusive ranges covering bbox at each zoom.

    The east and south edges are nudged inwards by one ulp so a bbox ending exactly on a
    tile boundary doesn't pull in a whole extra row or column of tiles.
    """
    w, s, e, n = bbox
    for z in range(minzoom, maxzoom + 1):
        x0 = _tile_x(w, z)
        x1 = _tile_x(math.nextafter(e, -math.inf) if e < 180 else 180.0, z)
        y0 = _tile_y(n, z)
        y1 = _tile_y(math.nextafter(s, math.inf), z)
        yield z, x0, x1, y0, y1


def count_tiles(bbox: BBox, minzoom: int, maxzoom: int) -> int:
    return sum((x1 - x0 + 1) * (y1 - y0 + 1) for _z, x0, x1, y0, y1 in tile_ranges(bbox, minzoom, maxzoom))


def validate_bbox(bbox) -> BBox:
    if (not isinstance(bbox, (list, tuple)) or len(bbox) != 4
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                       for v in bbox)):
        raise ExtractError("bbox must be [west, south, east, north] in degrees")
    w, s, e, n = (float(v) for v in bbox)
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
        raise ExtractError("bbox out of range (west < east, south < north; "
                           "the 180° meridian can't be crossed)")
    return w, s, e, n


@dataclass
class Plan:
    bbox: BBox
    minzoom: int
    maxzoom: int
    addressed: int        # tile ids covered by the bbox
    ids: array            # tile ids present in the source (sorted)
    src_offs: array       # absolute source offsets, parallel to ids
    lens: array           # blob lengths, parallel to ids

    @property
    def tiles_present(self) -> int:
        return len(self.ids)

    def unique_bytes(self) -> int:
        seen: Dict[int, int] = {}
        for off, ln in zip(self.src_offs, self.lens):
            seen.setdefault(off, ln)
        return sum(seen.values())


def clamp_zooms(reader: PMTilesReader, minzoom: int, maxzoom: int) -> Tuple[int, int]:
    h = reader.header
    lo, hi = max(minzoom, h.min_zoom), min(maxzoom, h.max_zoom)
    if lo > hi:
        raise ExtractError("zoom range %d-%d is outside the dataset's %d-%d"
                           % (minzoom, maxzoom, h.min_zoom, h.max_zoom))
    return lo, hi


def plan(reader: PMTilesReader, bbox, minzoom: int, maxzoom: int,
         max_tiles: int = DEFAULT_MAX_TILES, progress: Progress = None) -> Plan:
    bbox = validate_bbox(bbox)
    minzoom, maxzoom = clamp_zooms(reader, minzoom, maxzoom)
    total = count_tiles(bbox, minzoom, maxzoom)
    if total > max_tiles:
        raise ExtractError("area too large: %s tiles (limit %s); choose a smaller area or a "
                           "lower detail level" % (format(total, ","), format(max_tiles, ",")))
    ordered = array("Q")
    for z, x0, x1, y0, y1 in tile_ranges(bbox, minzoom, maxzoom):
        ordered.extend(_sorted_zoom_ids(z, x0, x1, y0, y1))   # zooms never interleave
    ids, offs, lens = array("Q"), array("Q"), array("Q")
    step = max(1, len(ordered) // 100)
    for i, tid in enumerate(ordered):
        loc = locate(reader, tid)
        if loc is not None:
            ids.append(tid)
            offs.append(loc[0])
            lens.append(loc[1])
        if progress and i % step == 0:
            progress(0.5 * i / max(1, len(ordered)))
    return Plan(bbox, minzoom, maxzoom, len(ordered), ids, offs, lens)


def _sorted_zoom_ids(z: int, x0: int, x1: int, y0: int, y1: int) -> array:
    """Tile ids of one zoom's x/y ranges, sorted, without one long GIL-holding sort.

    An id's high bits name its ancestor tile, so grouping ids by ancestor and sorting each
    group gives exactly the order of one big sort (ids of one ancestor are contiguous).
    """
    first = ((1 << (2 * z)) - 1) // 3          # ids of zoom z start here
    groups: Dict[int, array] = {}
    for x in range(x0, x1 + 1):
        for y in range(y0, y1 + 1):
            tid = zxy_to_tile_id(z, x, y)
            group = groups.get((tid - first) >> SORT_GROUP_SHIFT)
            if group is None:
                group = groups[(tid - first) >> SORT_GROUP_SHIFT] = array("Q")
            group.append(tid)
    out = array("Q")
    for key in sorted(groups):
        out.extend(sorted(groups.pop(key)))
    return out


def estimate(reader: PMTilesReader, bbox, minzoom: int, maxzoom: int,
             max_tiles: int = DEFAULT_MAX_TILES) -> dict:
    """Tile count and file size of a region. Exact up to EXACT_ESTIMATE_LIMIT tiles,
    sampled above (sampling can't see cross-region dedup, so it over-estimates
    ocean-heavy areas)."""
    bbox = validate_bbox(bbox)
    minzoom, maxzoom = clamp_zooms(reader, minzoom, maxzoom)
    total = count_tiles(bbox, minzoom, maxzoom)
    result = {"tiles": total, "minzoom": minzoom, "maxzoom": maxzoom,
              "too_large": total > max_tiles, "max_tiles": max_tiles}
    if total > max_tiles:
        result.update(bytes=None, exact=False)
        return result
    if total <= EXACT_ESTIMATE_LIMIT:
        p = plan(reader, bbox, minzoom, maxzoom, max_tiles)
        result.update(bytes=p.unique_bytes() + _overhead(p.tiles_present), exact=True)
        return result
    ranges = list(tile_ranges(bbox, minzoom, maxzoom))
    weights = [(x1 - x0 + 1) * (y1 - y0 + 1) for _z, x0, x1, y0, y1 in ranges]
    rng = random.Random(1234)   # deterministic: the same request gives the same estimate
    sample = []
    for _ in range(SAMPLE_SIZE):
        z, x0, x1, y0, y1 = rng.choices(ranges, weights)[0]
        sample.append(zxy_to_tile_id(z, rng.randint(x0, x1), rng.randint(y0, y1)))
    # Look the samples up in tile-id order: consecutive ids share leaf directories, so each
    # leaf is decoded once. In random order nearly every lookup decoded a different leaf
    # (63 s for a 3.4-million-tile area; about 2 s sorted).
    sample.sort()
    got = 0
    seen: Dict[int, int] = {}
    for i, tid in enumerate(sample):
        loc = locate(reader, tid)
        if loc:
            got += loc[1] if loc[0] not in seen else 0
            seen.setdefault(loc[0], loc[1])
    result.update(bytes=int(got / SAMPLE_SIZE * total) + _overhead(total), exact=False)
    return result


def output_bound(reader: PMTilesReader, p: Plan) -> int:
    """Upper bound on the size write() will produce for a plan, for disk-space checks:
    unique blobs + header + metadata + at most ~4 compressed directory bytes per entry."""
    return p.unique_bytes() + 127 + reader.header.metadata_length + 4 * p.tiles_present + 1024


def _overhead(entries: int) -> int:
    return 16384 + entries * 3   # header/root/metadata + rough compressed directory bytes


def write(reader: PMTilesReader, p: Plan, out_path: str, progress: Progress = None) -> dict:
    """Write the region archive atomically (temporary file, fsync, rename). Returns a summary."""
    if not len(p.ids):
        raise ExtractError("the dataset has no tiles in this area")
    h = reader.header
    blobs = _BlobTable()
    order_src, order_len = array("Q"), array("Q")   # unique blobs in output order
    data_len = 0
    e_ids, e_runs, e_lens, e_offs = array("Q"), array("Q"), array("Q"), array("Q")
    for i, (tid, so, ln) in enumerate(zip(p.ids, p.src_offs, p.lens)):
        no = blobs.get(so)
        if no is None:
            no = data_len
            blobs.add(so, no)
            order_src.append(so)
            order_len.append(ln)
            data_len += ln
        if e_ids and e_ids[-1] + e_runs[-1] == tid and e_offs[-1] == no:
            e_runs[-1] += 1
        else:
            e_ids.append(tid)
            e_runs.append(1)
            e_lens.append(ln)
            e_offs.append(no)
    root, leaves = build_directories(e_ids, e_runs, e_lens, e_offs, h.internal_compression)
    meta = metadata_raw(reader)
    header = build_header(
        root_len=len(root), meta_len=len(meta), leaves_len=len(leaves), data_len=data_len,
        addressed=p.addressed, entries=len(e_ids), contents=len(order_src),
        internal_compression=h.internal_compression, tile_compression=h.tile_compression,
        tile_type=h.tile_type, min_zoom=p.minzoom, max_zoom=p.maxzoom, bbox=p.bbox)

    tmp = out_path + ".partial"
    try:
        with open(tmp, "wb") as f:
            f.write(header)
            f.write(root)
            f.write(meta)
            f.write(leaves)
            count = len(order_src)
            step = max(1, count // 100)
            i = 0
            while i < count:
                start, length = order_src[i], order_len[i]
                j = i + 1
                while j < count and order_src[j] == start + length and length < MAX_COALESCED_READ:
                    length += order_len[j]
                    j += 1
                f.write(read_at(reader, start, length))
                if progress and (i // step) != (j // step):
                    progress(0.5 + 0.5 * j / count)
                i = j
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, out_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    if progress:
        progress(1.0)
    return {"bytes": os.path.getsize(out_path), "tiles": len(p.ids), "entries": len(e_ids),
            "contents": len(order_src), "minzoom": p.minzoom, "maxzoom": p.maxzoom}


class _BlobTable:
    """Source offset -> output offset for blobs already written, in ~16 bytes per blob.

    Planet builds are clustered (blobs stored in tile-id order) and plans are sorted by
    tile id, so most new blobs arrive at increasing source offsets: those go in two
    parallel arrays searched by bisection. The rare out-of-order ones go in a dict.
    A plain dict for everything cost ~100 bytes per blob (~400 MB at 4 million tiles).
    """

    __slots__ = ("_src", "_new", "_other")

    def __init__(self) -> None:
        self._src, self._new = array("Q"), array("Q")
        self._other: Dict[int, int] = {}

    def get(self, src_offset: int) -> Optional[int]:
        i = bisect_left(self._src, src_offset)
        if i < len(self._src) and self._src[i] == src_offset:
            return self._new[i]
        return self._other.get(src_offset)

    def add(self, src_offset: int, new_offset: int) -> None:
        if not self._src or src_offset > self._src[-1]:
            self._src.append(src_offset)
            self._new.append(new_offset)
        else:
            self._other[src_offset] = new_offset
