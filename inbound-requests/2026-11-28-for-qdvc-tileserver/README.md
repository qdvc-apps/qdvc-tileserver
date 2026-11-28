# Feature request: offline regions for client apps

Requested 2026-11-28 by a client app that consumes QDVC Tileserver.

## Summary

Client apps that need maps **without a network connection** (for example on a phone away from the LAN) want to download a map area once, while on the LAN, and use it offline afterwards. For that they need QDVC Tileserver to cut regional `.pmtiles` files out of the live dataset, plus a small world overview so an offline map is never blank, and to hand over a style with its fonts and sprites in one download.

The request has two clearly separate parts:

| Part | What it is | State kept on the server |
|---|---|---|
| **A. Processing upstream data** (CDN-like) | Size estimates, cutting a region, the offline style bundle. Each is a pure function of the live dataset or assets and the request's parameters. | None |
| **B. Caching prepared responses** | Keeping a finished cut briefly in the service account's XDG cache directory, so a client can download it (and resume) without the server cutting again. | Disposable. Every entry can be deleted at any time and rebuilt identically. |

A request is defined by six parameters only: **dataset name, W, S, E, N, Z**. There are no ids, names, accounts or other client details. Tileserver stays a LAN-level CDN: it transforms and serves upstream data, and the cache is an optimisation, not a record.

Code for all of it is in `samples/`, written against this repository. It comes with `wiring.patch` for the existing files and two test files. Applied to a fresh checkout, `python3 -m unittest discover -s tests` passes 103 tests: 71 existing and 32 new. See "Samples" at the end.

## A. Processing upstream data

### A1. Cutting a region

Input: the live dataset, a bbox `W,S,E,N` (WGS84 degrees) and a max zoom `Z`. Output: a PMTiles v3 archive with every tile of the dataset inside the bbox from z0 to Z.

- **Tiles are copied byte for byte,** never decompressed or re-encoded.
- **Identical blobs are written once.** Planet builds store one blob for millions of identical ocean tiles.
- **Consecutive tile ids that share a blob become run-length entries,** and reads of blobs that sit next to each other are coalesced into large sequential reads.
- **Leaf directories are used when needed,** so the header plus root directory stay within the first 16 KiB.
- **The output is deterministic.** The same dataset file and parameters always give a byte-identical file (gzip `mtime=0`, stable ordering). Two servers holding the same verified build therefore produce the same file, which the caching part relies on.
- **Rules:**
  - west < east and south < north
  - latitudes clamped to ±85.0511
  - the 180° meridian can't be crossed (clients split such areas)
  - `Z` is 0–15, lowered to the dataset's max zoom
  - `minzoom` is always 0
- **Limit:** `max_tiles` (default 4,000,000, roughly a large country at z15) caps one request.

### A2. Size estimate

Returns the tile count and expected file size without cutting or storing anything. It's exact up to 600,000 tiles (it plans the cut and sums the unique blobs). Above that it samples 20,000 tiles, which tends to over-estimate ocean-heavy areas.

### A3. Offline style bundle

`GET /styles/<name>/offline.zip` returns one deterministic ZIP:

```
style.json                      glyphs = "fonts/{fontstack}/{range}.pbf"   (relative)
                                sprite = "sprites/v4/<flavour>"            (relative)
                                vector sources point at this server's TileJSON
fonts/<stack>/<range>.pbf       only the font stacks named in the style's text-font values
sprites/v4/<flavour>[@2x].{json,png}
bundle.json                     {"style": "<name>", "assets_commit": "…", "fonts": [...]}
```

- **What the client does with it:** rewrites the relative paths to absolute `file://` URLs (MapLibre Native needs absolute URLs) and swaps the vector source for its downloaded region files.
- **Why it's needed:** without it, labels offline would need hundreds of separate glyph requests.
- **Caching headers:** the response carries an `ETag` (SHA-256 of the ZIP) and answers `If-None-Match` with 304.
- **Nothing is stored;** the ZIP is built from local assets in well under a second.

## B. Caching prepared responses

### B1. What identifies a request

`(dataset, W, S, E, N, Z)`, normalised:
- coordinates rounded to 5 decimals (about 1 m) and formatted as `%.5f`
- `-0.0` written as `0.0`
- `Z` clamped to the dataset's max zoom

So `-10,35,30,60` and `-10.000001,35,30,60.0` are the same request.

A hidden **writer version** (`WRITER_VERSION` in `regions.py`) is part of the cache path. Bump it whenever the cutter's output bytes could change; folders of older versions are deleted at start-up.

### B2. Where the cache lives

`$XDG_CACHE_HOME/qdvc-tileserver/regions/`. If `XDG_CACHE_HOME` is unset or relative, the XDG Base Directory spec's default `~/.cache` applies. systemd doesn't set XDG variables for services, so in production this is:

```
/home/qdvc-tileserver/.cache/qdvc-tileserver/regions/w1/
    20261127_-0.25000_51.40000_0.10000_51.60000_z13/
        tiles.pmtiles     the prepared file
        manifest.json     what it is, its size and SHA-256
        last-download     empty marker; its mtime is the last download or prepare request
    .building-<same name>/    work in progress (removed at start-up if interrupted)
```

The folder names are readable on purpose: `ls` and the admin card show exactly what is stored, and nothing more. The existing `ReadWritePaths=/home/qdvc-tileserver` already covers this path, so the systemd unit doesn't change. The cache shares the service home's disk with the planets, rather than `/var/cache` on a possibly small root partition.

### B3. Endpoints

Public, like tiles: no login, CORS headers, `X-QDVC-Dataset` on every response. JSON errors use the existing `{"error": "<message>"}` format. The URL style matches the versioned tile URLs (`/{dataset}/{z}/{x}/{y}.mvt`): a dataset that isn't live gets 404.

| Method and path | Part | Purpose |
|---|---|---|
| `GET /{dataset}/regions/{W},{S},{E},{N}/{Z}/estimate` | A | Size estimate; nothing is cut or stored |
| `GET /{dataset}/regions/{W},{S},{E},{N}/{Z}` | B | Status: `absent`, `queued`, `running`, `failed` or `ready` (with the manifest) |
| `POST /{dataset}/regions/{W},{S},{E},{N}/{Z}` | A + B | Prepare it (idempotent): 202 while working, 200 once ready |
| `GET /{dataset}/regions/{W},{S},{E},{N}/{Z}/manifest.json` | B | The manifest |
| `GET /{dataset}/regions/{W},{S},{E},{N}/{Z}/tiles.pmtiles` | B | The file, with Range (206) and If-Range. The ETag is its SHA-256. |
| `DELETE /{dataset}/regions/{W},{S},{E},{N}/{Z}` | B | The client confirms it has the file: drop the cached copy (204) |
| `GET /styles/<name>/offline.zip` | A | The offline style bundle (A3) |

**The world overview** is the same set of calls with `-180,-85.05113,180,85.05113` and Z = 6.

**Status codes:**
- 400: a bad bbox or zoom, or an area too large
- 404: dataset not live, the feature is switched off, or the file isn't prepared
- 429: the queue is full (`max_queue`, default 8)
- 503: no dataset is live

Status bodies:

```json
{"state": "absent"}
{"state": "queued", "progress": 0.0, "error": null}
{"state": "running", "progress": 0.42, "error": null}
{"state": "failed", "progress": 0.1, "error": "area too large: …"}
{"state": "ready", "progress": 1.0, "manifest": {…}}
```

Manifest:

```json
{
  "format": "qdvc-region-pack",
  "format_version": 1,
  "key": "20261127_-0.25000_51.40000_0.10000_51.60000_z13",
  "dataset": "20261127",
  "bbox": [-0.25, 51.4, 0.1, 51.6],
  "minzoom": 0,
  "maxzoom": 13,
  "writer_version": 1,
  "created_at": "2026-11-28T09:15:00Z",
  "created_by": "QDVC Tileserver",
  "source": {"build": "20261127", "basemap_version": "4.13.0", "blake3": "<full hash or null>"},
  "role": "region",
  "attribution": "© OpenStreetMap",
  "files": [{"path": "tiles.pmtiles", "bytes": 52428800, "sha256": "<64 lowercase hex>"}]
}
```

- **`role`** is `basemap` for the world overview and `region` otherwise.
- **`source.build`** is the dataset name, the same value `/dataset` reports as `name`; clients compare them to offer updates.
- **Only listed files are served** (plus the manifest itself).

### B4. Lifetime of a cached entry

An entry is removed when:
1. **The client confirms** with `DELETE`.
2. **Another dataset goes live.** Its URLs can no longer be requested; activation calls `expire()`.
3. **Nobody has asked for it for `cache_days`** (default **7**), counted from the last download or prepare request, not from preparation. A slow or repeatedly interrupted download is never removed while in use, and a client that left mid-download can still finish after a weekend or a trip away. `0` means: only on confirmation, dataset switch or "Clear cache".
4. **The cache exceeds `cache_max_gb`** (optional; 0 = no limit). The least recently used entries go first.
5. **The admin clicks "Clear cache".**

A background thread runs these checks at start-up and then hourly.

**Deleting never breaks a client.**
- A download already in progress keeps reading the open file. On Linux a deleted file stays readable through an open descriptor.
- A later request simply prepares the identical file again, so a `Range` resume with `If-Range` still matches.

That's why `DELETE` needs no authentication beyond the LAN: its worst effect is recomputation. Two clients wanting the same area is also fine.

**What the cache still reveals:** an entry's name shows that someone on the LAN wanted that area. There is no label, no client identity and no access log (`accesslog = None`), and entries are short-lived. That keeps retention minimal, but not zero.

### B5. Admin card

A dashboard card "Offline regions (cache)" (`samples/admin_card.html`) lists each entry by:
- dataset
- west, south, east, north
- zoom range
- size
- last used
- state (with progress while cutting)

It also shows the total size and the cache folder, and a **Clear cache** button behind a confirmation checkbox labelled:

> Clear the cache. Clients that ask for these regions again will wait while they are prepared again (minutes for large areas). Downloads already running finish normally, and nothing is lost.

Clearing leaves a running cut alone.

### B6. Config (`config.ini`)

```ini
[regions]
enabled = true          # off: the /<dataset>/regions/... endpoints return 404 and no cache is created
max_tiles = 4000000     # largest region one request may ask for
max_queue = 8           # regions waiting or being cut at once; more get 429
cache_days = 7          # remove entries nobody has asked for in this many days (0 = never by age)
cache_max_gb = 0        # cache size limit; least recently used go first (0 = no limit)
```

## How clients will use it

1. On the LAN, the user picks an area and a detail level. The client calls `…/estimate` and shows the size.
2. The user confirms. The client sends `POST` for the world overview (once per dataset) and for the area, then polls the status URL every 1–2 s until `ready`.
3. It downloads `tiles.pmtiles` into a temporary file, resuming with `Range` and `If-Range` after interruptions. It checks the size and SHA-256 against the manifest, swaps the file in, then sends `DELETE`.
4. It downloads `/styles/<name>/offline.zip` (again when the ETag changes).
5. Offline, it draws the world overview first and the regions on top, with the bundled style.
6. Back on the LAN, it compares each region's `source.build` with `/dataset`'s `name`:
   - **live dataset newer:** offer to update, by repeating steps 2–3 with the same W,S,E,N,Z.
   - **live dataset older:** stay quiet.

## Constraints (matching this repository's design)

- **Dependencies:** standard library only, Python 3.9+, Flask 2.0 / gunicorn 20.1 compatible, nothing from PyPI. The samples were checked against the Python 3.9 grammar.
- **No network access:** no outbound network code; everything reads local files.
- **One gunicorn worker:** one in-process job thread (`ThreadPoolExecutor(max_workers=1)`) and an in-memory job table. A restart forgets queued jobs and removes unfinished work; clients just `POST` again.
- **Same reader rules as before:** never close a reader by hand while another thread may use it.

## Gotchas known in advance

- **Use a separate reader for each cut.** A big cut walks thousands of leaf directories and would flush the shared reader's leaf cache that live tile requests rely on. The sample opens its own reader for the job.
- **Dataset switched or deleted mid-cut.** The job's open descriptor keeps the old file readable until it finishes, so deleting a dataset during a long cut frees its ~130 GB only when the job ends. The finished entry is then removed by `expire()`.
- **Don't close a file descriptor another thread may `os.pread` from.** The number can be reused by a newly opened file, and the late read returns another file's bytes.
- **Use the content hash as the ETag.** `send_file`'s default ETag depends on mtime and size, which differ between servers and between rebuilds. Passing `etag=<sha256>` makes `If-Range` resumes valid after a rebuild and across servers holding the same dataset.
- **Release `send_file` responses in tests,** or file handles leak warnings. The existing `AppTestCase.get()` already does this.
- **Keep tests out of the real `~/.cache`.** `wiring.patch` makes `tests/helpers.py` point `XDG_CACHE_HOME` at each test's temporary home.
- **Don't nudge only one side of the bbox.** Edges exactly on tile boundaries would otherwise pull in a whole extra row or column at every zoom; `tile_ranges` nudges the east and south edges inwards.

## Samples

| File | Goes to | What it is |
|---|---|---|
| `pmtiles_write.py` | `qdvc_tileserver/` | PMTiles v3 writer (directories, leaf splitting, header), plus `locate`, `read_at` and `metadata_raw` helpers for the existing `PMTilesReader` |
| `region_extract.py` | `qdvc_tileserver/` | **Part A:** tile ranges, bbox validation, `plan`, `estimate` and atomic `write` |
| `offline_bundle.py` | `qdvc_tileserver/` | **Part A:** the style bundle ZIP |
| `regions.py` | `qdvc_tileserver/` | **Part B:** `cache_root()`, `RegionKey` (the six parameters), `RegionCache` (jobs, manifest and SHA-256, confirm, expiry, size cap, clear, janitor) |
| `regions_api.py` | `qdvc_tileserver/` | The public endpoints |
| `region_admin.py` | `qdvc_tileserver/` | Admin card data and the "Clear cache" action |
| `admin_card.html` | `qdvc_tileserver/templates/region_card.html` | The dashboard card |
| `wiring.patch` | repository root (`git apply`) | Changes to existing files, listed below |
| `test_regions.py` | `tests/` | 26 unit tests: cutting, determinism, estimates, limits, keys and normalisation, XDG path, cache lifecycle, expiry, size cap, clear, queue, restart clean-up, endpoints with Range/If-Range, routing next to the tile URLs, bundle |
| `test_regions_wiring.py` | `tests/` | 6 end-to-end tests through the real `create_app()` and admin flow |

`wiring.patch` changes existing files:
- `config.py`: the `[regions]` keys
- `app.py`: creates the cache and janitor, registers the blueprint, and adds CORS and `X-QDVC-Dataset` for it
- `admin.py`: the card context, the `/admin/regions/clear` route, and `expire()` after activation
- `assets.py`: the `/styles/<name>/offline.zip` route
- `templates/dashboard.html`: includes the card
- `tests/helpers.py`: sets `XDG_CACHE_HOME` for tests
- `deploy/config.ini.example`: the `[regions]` section

To apply, from the repository root:

```bash
git apply <this folder>/samples/wiring.patch
cp <this folder>/samples/{pmtiles_write,region_extract,offline_bundle,regions,regions_api,region_admin}.py qdvc_tileserver/
cp <this folder>/samples/admin_card.html qdvc_tileserver/templates/region_card.html
cp <this folder>/samples/test_regions.py <this folder>/samples/test_regions_wiring.py tests/
python3 -m unittest discover -s tests
```

**Verified** on a fresh checkout of this repository at its current `main` (6 commits):
- The patch applies cleanly.
- 103 tests pass on Python 3.13.
- The admin card renders correctly in a browser (`admin-card.png` in this folder).

**Not yet verified:**
- running on Python 3.9 itself, or under gunicorn
- a real planet build: all tests use small synthetic archives, so cutting speed and memory on a 130 GB planet are unmeasured. Planning holds about 8 bytes per requested tile plus a briefly sorted list, so the 4-million-tile cap means a few hundred MB at peak.

## Open decisions for the tile server

1. **Defaults:** are `max_tiles = 4000000`, `max_queue = 8` and `cache_days = 7` right for your hardware and habits?
2. **Size cap:** should `cache_max_gb` default to a value, rather than "no limit"?
3. **Fonts in the bundle:** should the style bundle accept `?fonts=all` for clients that switch fonts at runtime?
