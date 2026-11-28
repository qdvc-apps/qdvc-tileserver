"""Prepared-region cache: cut on request, kept briefly, always safe to delete.

Intended location: qdvc_tileserver/regions.py (standard library only, Python 3.9+).

Two kinds of work live here, deliberately separated:

* Processing upstream data (CDN-like): `region_extract` turns (live dataset, W,S,E,N,Z)
  into a PMTiles file. It's a pure function: the same inputs always give the same bytes.
* Caching prepared responses: this module keeps those files for a short while, so a
  client can download (and resume) without the server cutting again. Nothing in the
  cache is information: every entry can be rebuilt from the dataset at any time.

A request is identified only by the dataset name and the bbox and max zoom, normalised
(5 decimals, about 1 m). There are no ids, names or client details. Layout, under the
service account's XDG cache directory:

    $XDG_CACHE_HOME/qdvc-tileserver/regions/w<WRITER_VERSION>/<dataset>_<W>_<S>_<E>_<N>_z<Z>/
        tiles.pmtiles     the prepared file
        manifest.json     what it is, plus its size and SHA-256
        last-download     empty marker; its mtime is the last download (or prepare) request
    .../w<WRITER_VERSION>/.building-<same name>/    work in progress

An entry is removed when the client confirms it has the file (DELETE), when another dataset
becomes live, when it hasn't been downloaded for `cache_days`, when the cache exceeds
`max_bytes` (least recently downloaded first), or when the admin clears the cache.
Deleting an entry never breaks a client: downloads in progress keep reading the open
file, and a later request simply rebuilds the identical file.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Mapping, Optional

from . import region_extract as rx
from .pmtiles import PMTilesReader

# Bump whenever the cutter's output bytes could change; older cache folders are deleted.
WRITER_VERSION = 1
MANIFEST_FORMAT = "qdvc-region-pack"
MANIFEST_VERSION = 1
MAX_REQUEST_ZOOM = 15
WORLD_BBOX = (-180.0, -85.05113, 180.0, 85.05113)
BASEMAP_MAXZOOM = 6
DEFAULT_CACHE_DAYS = 7
_DATASET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")   # as datasets.FILENAME_RE
DEFAULT_MIN_FREE_BYTES = 10 * 10**9



class NoDataset(rx.ExtractError):
    """No dataset is live, so nothing can be cut (503)."""


class NotLive(rx.ExtractError):
    """The request names a dataset that isn't the live one (404)."""


class QueueFull(rx.ExtractError):
    """Too many regions are already waiting (429)."""


class NoSpace(rx.ExtractError):
    """Cutting the region would leave too little disk space (reported as a failed job)."""


def cache_root(env: Optional[Mapping[str, str]] = None) -> str:
    """$XDG_CACHE_HOME/qdvc-tileserver/regions, falling back to ~/.cache as the XDG Base
    Directory spec says. systemd doesn't set XDG variables for services, so in production
    this is /home/qdvc-tileserver/.cache/qdvc-tileserver/regions (already writable under
    the unit's ReadWritePaths=/home/qdvc-tileserver)."""
    env = os.environ if env is None else env
    base = env.get("XDG_CACHE_HOME", "")
    if not os.path.isabs(base):          # the spec says relative values must be ignored
        base = os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "qdvc-tileserver", "regions")


@dataclass(frozen=True)
class RegionKey:
    """The six parameters that define a client request."""
    dataset: str
    w: float
    s: float
    e: float
    n: float
    z: int

    @classmethod
    def parse(cls, dataset: str, bbox, z) -> "RegionKey":
        """bbox: "W,S,E,N" text (from a URL) or a 4-sequence. Normalises to 5 decimals."""
        if not isinstance(dataset, str) or not _DATASET_RE.match(dataset):
            raise NotLive("unknown dataset")
        if isinstance(bbox, str):
            try:
                bbox = [float(v) for v in bbox.split(",")]
            except ValueError:
                raise rx.ExtractError("bbox must be W,S,E,N in degrees") from None
        if not isinstance(z, int) or isinstance(z, bool) or not 0 <= z <= MAX_REQUEST_ZOOM:
            raise rx.ExtractError("maxzoom must be an integer 0-%d" % MAX_REQUEST_ZOOM)
        w, s, e, n = rx.validate_bbox(bbox)
        # Web Mercator stops at ±85.0511°: clamp, so -90..90 and the world overview's
        # ±85.05113 are the same request (and the stored bbox says what was really cut).
        s, n = max(s, -rx.MERCATOR_MAX_LAT), min(n, rx.MERCATOR_MAX_LAT)
        if s >= n:
            raise rx.ExtractError("the area lies beyond the map's ±85.0511° latitude limit")
        w, s, e, n = (round(v, 5) + 0.0 for v in (w, s, e, n))   # + 0.0 turns -0.0 into 0.0
        rx.validate_bbox((w, s, e, n))                           # rounding may close a tiny box
        return cls(dataset, w, s, e, n, z)

    @property
    def bbox(self):
        return (self.w, self.s, self.e, self.n)

    @property
    def bbox_text(self) -> str:
        return "%.5f,%.5f,%.5f,%.5f" % self.bbox

    @property
    def name(self) -> str:
        """Readable folder name: shows exactly what is stored and nothing more."""
        return "%s_%.5f_%.5f_%.5f_%.5f_z%d" % (self.dataset, self.w, self.s, self.e, self.n, self.z)

    @classmethod
    def from_name(cls, name: str) -> Optional["RegionKey"]:
        parts = name.rsplit("_", 5)
        if len(parts) != 6 or not parts[5].startswith("z"):
            return None
        try:
            return cls.parse(parts[0], [float(v) for v in parts[1:5]], int(parts[5][1:]))
        except (ValueError, rx.ExtractError):
            return None

    @property
    def is_world(self) -> bool:
        return self.w <= -179.9 and self.e >= 179.9


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RegionCache:
    """get_active: returns the DatasetManager's live dataset (or None), e.g.
    ``lambda: manager.active``. Only .name, .reader, .summary and .blake3 are used."""

    def __init__(self, root: str, get_active: Callable[[], Any],
                 max_tiles: int = rx.DEFAULT_MAX_TILES, max_queue: int = 8,
                 cache_days: int = DEFAULT_CACHE_DAYS, max_bytes: Optional[int] = None,
                 min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
                 clock: Callable[[], float] = time.time):
        self.root = os.path.join(root, "w%d" % WRITER_VERSION)
        self.get_active = get_active
        self.max_tiles = max_tiles
        self.max_queue = max_queue
        self.cache_days = cache_days
        self.max_bytes = max_bytes
        self.min_free_bytes = min_free_bytes
        self.clock = clock
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="region")
        os.makedirs(self.root, exist_ok=True)
        for name in os.listdir(root):                    # output of older cutter versions
            if re.match(r"^w\d+$", name) and name != "w%d" % WRITER_VERSION:
                shutil.rmtree(os.path.join(root, name), ignore_errors=True)
        for name in os.listdir(self.root):               # interrupted by a restart
            if name.startswith(".building-"):
                shutil.rmtree(os.path.join(self.root, name), ignore_errors=True)
        self.expire()

    # -------------------------------------------------- keys and the live dataset

    def _active(self):
        active = self.get_active()
        if active is None:
            raise NoDataset("no dataset is live on this server")
        return active

    def resolve(self, dataset: str, bbox, z) -> RegionKey:
        """Validate a request against the live dataset; clamp Z to the dataset's max zoom."""
        key = RegionKey.parse(dataset, bbox, z)
        active = self._active()
        if key.dataset != active.name:
            raise NotLive("dataset %s is not being served (current: %s)" % (key.dataset, active.name))
        return replace(key, z=min(key.z, active.reader.header.max_zoom))

    def _dir(self, key: RegionKey) -> str:
        return os.path.join(self.root, key.name)

    # -------------------------------------------------- processing (no cache involved)

    def estimate(self, key: RegionKey) -> dict:
        # A private reader, as for cuts: an estimate walks many leaf directories and would
        # otherwise flush the leaf cache that live tile requests rely on.
        reader = PMTilesReader(self._active().reader.path, leaf_cache_size=64)
        est = rx.estimate(reader, key.bbox, 0, key.z, self.max_tiles)
        est.update(dataset=key.dataset, bbox=list(key.bbox), ready=self.is_ready(key))
        return est

    # -------------------------------------------------- the cache

    def is_ready(self, key: RegionKey) -> bool:
        return os.path.isfile(os.path.join(self._dir(key), "manifest.json"))

    def manifest(self, key: RegionKey) -> Optional[dict]:
        try:
            with open(os.path.join(self._dir(key), "manifest.json"), encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return None

    def status(self, key: RegionKey) -> dict:
        with self._lock:
            return self._status_locked(key)

    def _status_locked(self, key: RegionKey) -> dict:
        m = self.manifest(key)
        if m:
            return {"state": "ready", "progress": 1.0, "manifest": m}
        job = self._jobs.get(key.name)
        if not job:
            return {"state": "absent"}
        return {"state": job["state"], "progress": round(job["progress"], 3), "error": job["error"]}

    def prepare(self, key: RegionKey) -> dict:
        """Start cutting (idempotent). A ready entry counts as recently used."""
        if self.is_ready(key):
            self.touch(key)
            return self.status(key)
        active = self._active()
        total = rx.count_tiles(key.bbox, 0, key.z)        # arithmetic only, no I/O
        if total > self.max_tiles:
            raise rx.ExtractError("area too large: %s tiles (limit %s); choose a smaller area or a "
                                  "lower detail level" % (format(total, ","), format(self.max_tiles, ",")))
        with self._lock:
            job = self._jobs.get(key.name)
            if job and job["state"] in ("queued", "running"):
                return self._status_locked(key)
            waiting = sum(1 for j in self._jobs.values() if j["state"] in ("queued", "running"))
            if waiting >= self.max_queue:
                raise QueueFull("%d regions are already being prepared; try again later" % waiting)
            self._jobs[key.name] = {"state": "queued", "progress": 0.0, "error": None}
        # The job opens its own reader on this dataset's file. If the admin switches or
        # deletes the dataset meanwhile, the open descriptor keeps the old file readable
        # until the job ends; the finished entry is then removed by expire().
        self._pool.submit(self._run, key, active.reader.path, dict(active.summary or {}), active.blake3)
        return self.status(key)

    def file_path(self, key: RegionKey, rel: str) -> Optional[str]:
        m = self.manifest(key)
        if not m or not (rel == "manifest.json" or any(f["path"] == rel for f in m["files"])):
            return None
        return os.path.join(self._dir(key), rel)

    def touch(self, key: RegionKey) -> None:
        """Record a download (or prepare) request: expiry counts from the last one."""
        marker = os.path.join(self._dir(key), "last-download")
        try:
            with open(marker, "a"):
                pass
            now = self.clock()
            os.utime(marker, (now, now))
        except FileNotFoundError:
            pass                                   # removed meanwhile; nothing to record

    def confirm(self, key: RegionKey) -> bool:
        """The client has the file: drop the entry. Safe while others are downloading it."""
        if not self.is_ready(key):
            return False
        shutil.rmtree(self._dir(key), ignore_errors=True)
        with self._lock:
            self._jobs.pop(key.name, None)
        return True

    def entries(self) -> List[dict]:
        """Everything in the cache, for the admin card: key fields, size, times, state."""
        out = []
        for name in sorted(os.listdir(self.root)):
            key = RegionKey.from_name(name)
            m = self.manifest(key) if key else None
            if not m:
                continue
            out.append({"key": key, "bytes": sum(f["bytes"] for f in m["files"]),
                        "prepared_at": m.get("created_at"),
                        "last_used_at": _iso(self._last_used(key)), "state": "ready"})
        with self._lock:
            for name, job in self._jobs.items():
                if job["state"] in ("queued", "running", "failed"):
                    out.append({"key": RegionKey.from_name(name), "bytes": None, "prepared_at": None,
                                "last_used_at": None, "state": job["state"],
                                "progress": job["progress"], "error": job["error"]})
        return out

    def disk_usage(self) -> int:
        return sum(e["bytes"] or 0 for e in self.entries())

    def clear(self) -> int:
        """Remove every prepared entry. Jobs in progress are left to finish."""
        removed = 0
        for e in self.entries():
            if e["state"] == "ready" and self.confirm(e["key"]):
                removed += 1
        with self._lock:
            for name in [n for n, j in self._jobs.items() if j["state"] == "failed"]:
                del self._jobs[name]
        return removed

    def _last_used(self, key: RegionKey) -> float:
        times = []
        for fname in ("manifest.json", "last-download"):
            try:
                times.append(os.stat(os.path.join(self._dir(key), fname)).st_mtime)
            except FileNotFoundError:
                pass
        return max(times) if times else 0.0

    def expire(self) -> List[str]:
        """Remove entries that are no longer useful; call at start-up, after a dataset
        switch, and periodically (see start_janitor). Returns the removed names."""
        active = self.get_active()
        live = active.name if active is not None else None
        now = self.clock()
        removed = []
        ready = [e for e in self.entries() if e["state"] == "ready"]
        keep = []
        for e in ready:
            key = e["key"]
            too_old = self.cache_days and now - self._last_used(key) > self.cache_days * 86400
            if key.dataset != live or too_old:
                if self.confirm(key):
                    removed.append(key.name)
            else:
                keep.append(e)
        if self.max_bytes is not None:
            keep.sort(key=lambda e: self._last_used(e["key"]))   # least recently used first
            total = sum(e["bytes"] for e in keep)
            for e in keep:
                if total <= self.max_bytes:
                    break
                if self.confirm(e["key"]):
                    removed.append(e["key"].name)
                    total -= e["bytes"]
        return removed

    def start_janitor(self, interval: float = 3600.0) -> threading.Thread:
        """Run expire() every `interval` seconds in a daemon thread."""
        def loop():
            while True:
                time.sleep(interval)
                try:
                    self.expire()
                except Exception:   # never let housekeeping kill the thread
                    pass
        t = threading.Thread(target=loop, name="region-janitor", daemon=True)
        t.start()
        return t

    # -------------------------------------------------- worker

    def _set(self, key: RegionKey, **kw) -> None:
        with self._lock:
            if key.name in self._jobs:
                self._jobs[key.name].update(kw)

    def _run(self, key: RegionKey, src_path: str, summary: dict, blake3: Optional[str]) -> None:
        self._set(key, state="running")
        work = os.path.join(self.root, ".building-" + key.name)
        try:
            shutil.rmtree(work, ignore_errors=True)
            os.makedirs(work)
            # A private reader: a big cut walks thousands of leaf directories and would
            # otherwise flush the shared reader's leaf cache that live tile requests rely on.
            reader = PMTilesReader(src_path, leaf_cache_size=64)
            p = rx.plan(reader, key.bbox, 0, key.z, self.max_tiles,
                        progress=lambda f: self._set(key, progress=f))
            self._check_space(rx.output_bound(reader, p))
            out = os.path.join(work, "tiles.pmtiles")
            result = rx.write(reader, p, out, progress=lambda f: self._set(key, progress=f))
            del reader
            manifest = {
                "format": MANIFEST_FORMAT, "format_version": MANIFEST_VERSION,
                "key": key.name, "dataset": key.dataset, "bbox": list(key.bbox),
                "minzoom": result["minzoom"], "maxzoom": result["maxzoom"],
                "writer_version": WRITER_VERSION,
                "created_at": _iso(self.clock()), "created_by": "QDVC Tileserver",
                "source": {"build": key.dataset, "basemap_version": summary.get("basemap_version"),
                           "blake3": blake3},
                "role": "basemap" if key.is_world else "region",
                "attribution": summary.get("attribution") or "© OpenStreetMap contributors",
                "files": [{"path": "tiles.pmtiles", "bytes": result["bytes"], "sha256": _sha256(out)}],
            }
            with open(os.path.join(work, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f, indent=2)
                f.write("\n")
            dest = self._dir(key)
            shutil.rmtree(dest, ignore_errors=True)
            os.rename(work, dest)        # the manifest appears together with the file
        except Exception as exc:         # report every failure; never leave a job "running"
            shutil.rmtree(work, ignore_errors=True)
            self._set(key, state="failed", error=str(exc))
            return
        # Apply the size cap now rather than at the next hourly check, and drop the entry
        # at once if another dataset went live while it was being cut. Done before the job
        # leaves the table, so "no job" always means the outcome is settled.
        try:
            self.expire()
        except Exception:
            pass
        with self._lock:
            self._jobs.pop(key.name, None)

    def _check_space(self, needed: int) -> None:
        """Refuse a cut that would break the size cap or eat the disk the planets need."""
        if self.max_bytes is not None and needed > self.max_bytes:
            raise NoSpace("this region (~%.1f GB) is larger than the cache limit (%.1f GB)"
                          % (needed / 1e9, self.max_bytes / 1e9))
        free = shutil.disk_usage(self.root).free
        if free - needed < self.min_free_bytes:
            raise NoSpace("not enough disk space: the region needs ~%.1f GB, %.1f GB is free and "
                          "%.1f GB must stay free" % (needed / 1e9, free / 1e9, self.min_free_bytes / 1e9))
