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
from dataclasses import dataclass
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from .pmtiles import PMTilesReader, zxy_to_tile_id
from .pmtiles_write import build_directories, build_header, locate, metadata_raw, read_at

MERCATOR_MAX_LAT = 85.05112878
DEFAULT_MAX_TILES = 4000000
EXACT_ESTIMATE_LIMIT = 600000      # above this, estimate() samples instead of planning
SAMPLE_SIZE = 20000
MAX_COALESCED_READ = 8 * 1024 * 1024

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
    tids = array("Q")
    for z, x0, x1, y0, y1 in tile_ranges(bbox, minzoom, maxzoom):
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                tids.append(zxy_to_tile_id(z, x, y))
    ordered = sorted(tids)       # 8 bytes per id in the array; sorted() makes a list briefly
    del tids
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
    got = 0
    seen: Dict[int, int] = {}
    for _ in range(SAMPLE_SIZE):
        z, x0, x1, y0, y1 = rng.choices(ranges, weights)[0]
        loc = locate(reader, zxy_to_tile_id(z, rng.randint(x0, x1), rng.randint(y0, y1)))
        if loc:
            got += loc[1] if loc[0] not in seen else 0
            seen.setdefault(loc[0], loc[1])
    result.update(bytes=int(got / SAMPLE_SIZE * total) + _overhead(total), exact=False)
    return result


def _overhead(entries: int) -> int:
    return 16384 + entries * 3   # header/root/metadata + rough compressed directory bytes


def write(reader: PMTilesReader, p: Plan, out_path: str, progress: Progress = None) -> dict:
    """Write the region archive atomically (temporary file, fsync, rename). Returns a summary."""
    if not len(p.ids):
        raise ExtractError("the dataset has no tiles in this area")
    h = reader.header
    new_off: Dict[int, int] = {}
    order: List[Tuple[int, int]] = []        # (source offset, length) in output order
    data_len = 0
    e_ids, e_runs, e_lens, e_offs = array("Q"), array("Q"), array("Q"), array("Q")
    for tid, so, ln in zip(p.ids, p.src_offs, p.lens):
        no = new_off.get(so)
        if no is None:
            no = new_off[so] = data_len
            order.append((so, ln))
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
        addressed=p.addressed, entries=len(e_ids), contents=len(order),
        internal_compression=h.internal_compression, tile_compression=h.tile_compression,
        tile_type=h.tile_type, min_zoom=p.minzoom, max_zoom=p.maxzoom, bbox=p.bbox)

    tmp = out_path + ".partial"
    try:
        with open(tmp, "wb") as f:
            f.write(header)
            f.write(root)
            f.write(meta)
            f.write(leaves)
            step = max(1, len(order) // 100)
            i = 0
            while i < len(order):
                start, length = order[i]
                j = i + 1
                while j < len(order) and order[j][0] == start + length and length < MAX_COALESCED_READ:
                    length += order[j][1]
                    j += 1
                f.write(read_at(reader, start, length))
                if progress and (i // step) != (j // step):
                    progress(0.5 + 0.5 * j / len(order))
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
            "contents": len(order), "minzoom": p.minzoom, "maxzoom": p.maxzoom}
