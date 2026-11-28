# Design notes

Started 2026-11-28. Records what was decided and why. For setup, see [install.md](install.md).

## Decisions

- **Port 8450, HTTPS, self-signed certificate.** Downstream apps are responsible for trusting it. The server offers the public certificate at `/certificate.pem`, and the dashboard shows its SHA-256 fingerprint.
- **Off-grid LAN; never contacts the internet.** The app contains no outbound network code. The systemd unit also sets `IPAddressDeny=any`, with `IPAddressAllow=` limited to loopback and private/link-local ranges. The server firewall simply opens port 8450.
- **Distribution packages only.** Dependencies are Python ≥ 3.9, Flask, gunicorn and `b3sum`, via apt (Ubuntu/Debian) or dnf with EPEL (AlmaLinux). Nothing comes from PyPI. The code targets the oldest versions in scope: Python 3.9, Flask 2.0 and gunicorn 21 on AlmaLinux 9, and gunicorn 20.1 on Ubuntu 24.04.
- **Config is INI** (`configparser`), because `tomllib` needs Python 3.11. State the app writes is JSON.
- **No third-party HTML, CSS or JS.** The admin UI is hand-written HTML and CSS with no JavaScript. A meta refresh updates the page during a hash check. There is no preview map.
- **Single admin account,** created on first run with a one-time setup code that is printed to the service log.
- **The hash is pasted in by hand,** copied from the Protomaps builds page. The page's table shows only the first 8 hex characters of each BLAKE3 hash (`b3:d78ac30a`); the full value is only in a hover tooltip and in `builds.json`.
  - **Accepted input:** a full 64-character hash, `b3sum` output, a `b3:` value or a whole table row.
  - **Short input** (8–63 characters) is checked as a prefix of the computed hash and labelled as a short check throughout the UI.
  - **The full computed hash is always recorded.**
- **`.local` names via Avahi.** Avahi publishes the host name; the app's part is getting three things right:
  - It listens on IPv6 as well as IPv4, since Avahi publishes both.
  - The install guide puts the `.local` name in the certificate.
  - The dashboard shows which names the certificate covers, and warns when it's opened under a name it doesn't.
  An optional Avahi service file advertises `_https._tcp` and `_qdvc-tiles._tcp` for discovery.
- **Map assets are uploaded through the admin UI.**
  - **Fonts and sprites:** the unmodified GitHub "Download ZIP" of basemaps-assets. Members are whitelisted by pattern, sizes are capped, and `fonts/` and `sprites/` are swapped in by rename. The commit comes from the ZIP comment.
  - **Styles:** single style JSON files, e.g. saved from `npm-style.protomaps.dev`.
  - **Form size:** the app-wide request limit is 64 MB for these uploads; every other admin form is limited to 256 KB.
- **Firewall.** On AlmaLinux it's configured through Cockpit (preferred) or `firewall-cmd`, and must allow `mdns` as well as TCP 8450, because the default `public` zone blocks mDNS.

## Architecture

| Module | Role |
|---|---|
| `pmtiles.py` | PMTiles v3 reader written from the spec: header, varint directories, Hilbert tile IDs, leaf directories, run-length entries. Cross-checked against the official Python reader on its fixtures, on 287,381 tile IDs and on archives with leaf directories. |
| `datasets.py` | Live dataset, inbox scan, verification records, activation, rollback and deletion. |
| `hashing.py` | Background `b3sum -` job that streams the file in for exact progress and can be cancelled. It drops hashed pages from the page cache so the live dataset stays cached. |
| `state.py` | JSON state with `flock` and atomic replace, so the CLI can safely edit it while the server runs. |
| `auth.py` | PBKDF2-SHA256 (600,000 iterations), setup codes, login back-off. Standard library only. |
| `public.py`, `assets.py`, `admin.py` | Flask blueprints. |
| `certinfo.py` | Reads subjectAltName names, expiry and fingerprint from `tls/cert.pem` with a minimal DER walker (stdlib has no public X.509 parser). Checked against `openssl` output. |
| `gunicorn_conf.py` | gunicorn settings. Picks listening addresses at start-up (`[::]` dual-stack, `0.0.0.0` without IPv6, both if `bindv6only=1`; override with `QDVC_TILESERVER_BIND`). Also restores `ssl.wrap_socket` on Python ≥ 3.12 for unpatched gunicorn 20.1. |
| `asset_upload.py` | Safe installation of the basemaps-assets ZIP and style JSON uploads. |
| `__main__.py` | CLI: `reset-password`, `status`, `inspect FILE`. |

### Process model

gunicorn runs with **one worker process and 16 threads**. The live dataset is an object reference: switching opens the new file and swaps the reference. Requests already in flight finish on the old reader, which closes its file when the last reference goes away. No restart or `systemctl reload` is needed.

### gunicorn 20.1 on Python ≥ 3.12

Upstream gunicorn 20.1.0 calls `ssl.wrap_socket()`, which Python 3.12 removed, so every HTTPS connection fails. Ubuntu 24.04 shipped exactly that combination and fixed it only in an update (20.1.0-6ubuntu0.1, LP #2147117). `gunicorn_conf.py` recreates the function on `SSLContext` when it's missing. Both gunicorn 20.1.0 and 21.2.0 were run from source with this config and served HTTPS correctly.

### Session cookie scoped to `/admin`

Flask refreshes a permanent session on every request that carries the cookie, adding `Set-Cookie` and `Vary: Cookie`. Scoping the cookie to `/admin` keeps tile and asset responses cookie-free and cacheable, even in the admin's own browser.

## Server layout

```
/opt/qdvc-tileserver/          code (root-owned, read-only to the service)
/home/qdvc-tileserver/
  inbox/    uploads land here (you write, service reads/moves)
  data/     activated .pmtiles builds, unmodified upstream files
  assets/   fonts/, sprites/v4/, styles/
  config/   config.ini (optional; hand-edited)
  state/    state.json (admin credentials, session secret, hash results, current/previous dataset)
  tls/      cert.pem, key.pem
```

## Endpoints

| Path | Purpose |
|---|---|
| `GET /{z}/{x}/{y}.mvt` (also `.pbf`) | Tile. Passes gzip through when the client accepts it, otherwise decompresses. 204 if absent; 404 outside the zoom range. |
| `GET /{dataset}/{z}/{x}/{y}.mvt` | Versioned tile URL, cached for a year as immutable. 404 if `{dataset}` is not current. TileJSON advertises this form. |
| `GET /dataset` | Name, file, BLAKE3, basemap version, OSM timestamp, zoom range, bounds, URLs. |
| `GET /tiles.json` | TileJSON 3.0.0. |
| `GET /metadata` | Raw archive metadata. |
| `GET /styles/`, `GET /styles/{name}.json` | Style list; styles rewritten to use this server's glyphs, sprites and TileJSON. |
| `GET /fonts/{fontstack}/{range}.pbf` | Glyphs; the first available font in a comma-separated stack. |
| `GET /sprites/v4/{name}[@2x].{json,png}` | Sprites. |
| `GET /certificate.pem` | Public certificate. |
| `GET /healthz` | 200 with the dataset name, or 503. |
| `GET /{dataset}/regions/{W},{S},{E},{N}/{Z}[/estimate]` | Offline region status, or a size estimate (see below). |
| `POST`, `DELETE /{dataset}/regions/{W},{S},{E},{N}/{Z}` | Prepare a region (202/200), or drop the cached copy once the client has it (204). |
| `GET /{dataset}/regions/{W},{S},{E},{N}/{Z}/manifest.json`, `…/tiles.pmtiles` | The manifest, and the prepared file (Range/If-Range; the ETag is its SHA-256). |
| `GET /styles/{name}/offline.zip` | Style + the fonts it uses + its sprites, in one deterministic ZIP. |
| `/admin/…` | Web UI. |

Every public response carries `X-QDVC-Dataset` (when a dataset is live) and CORS headers, with `ETag` and `X-QDVC-Dataset` exposed to browser scripts.

## Offline regions (inbound request of 2026-11-28)

The full specification is in `inbound-requests/2026-11-28-for-qdvc-tileserver/README.md`. It came with sample code, which was applied as instructed (all 103 tests passed, as stated), reviewed, and then changed as follows.

### Measured on a synthetic 3.4-million-tile archive

The archive was near the 4-million-tile cap, with leaf directories and planet-like deduplication.

| | Samples as received | After review |
|---|---|---|
| Full cut: CPU time | 27 s | 27 s |
| Full cut: peak RAM | 677 MB | 358 MB |
| Sampled size estimate (synchronous GET) | 63 s | 3.6 s |
| Tile reads during a cut: 99th percentile / worst | 10 ms / ~400 ms | 1.3 ms / 6 ms |

### Changes to the samples

- **Sampled estimates look tiles up in id order.** In random order, nearly every sample decoded a different leaf directory.
- **The write step's bookkeeping is compact.** Blobs that arrive at increasing source offsets go in parallel arrays searched by bisection; the rare out-of-order ones go in a dict. Previously everything went in a dict plus a list of tuples, about 100 bytes per blob.
- **Tile ids are sorted in groups by ancestor tile.** One `sorted()` over millions of ids holds the GIL for 0.4–1.6 s, stalling every tile request. Grouping by ancestor gives the identical order.
- **`create_app()` sets a 1 ms GIL switch interval** (default 5 ms). Explicit `time.sleep(0)` yields were measured and made things worse.
- **Output is byte-identical to the samples' cutter.** This was checked on seven cuts, so the writer version stays 1.
- **Estimates use a private reader,** as cuts already did, so they don't flush the live reader's leaf cache.
- **A POST for an area over `max_tiles` gets 400 at once,** as the request's status table says, instead of 202 and a later failure.
- **Disk-space guard:** a cut must leave `min_free_gb` (new setting, default 10) free, and a region larger than `cache_max_gb` is refused. Both are reported as a failed job.
- **The size cap is applied when each cut finishes,** not only hourly. An entry finished after another build went live is dropped at once.
- **Latitudes are clamped to ±85.05113 in keys,** so `-90..90` and the world overview are the same request, and the stored bbox says what was really cut.
- **Dataset names may be as long as build file names allow** (121 characters; the samples allowed 64).
- **A file deleted between lookup and send** (a DELETE from another client) gives 404, not 500.

### Checked

- **Official PMTiles reader:** every tile of five cuts, up to 3.4 million tiles with leaf directories, is byte-identical to the source and inside the area.
- **Whole suite on Flask 2.0.3 / Werkzeug 2.0.3** (AlmaLinux 9's versions). Two older tests are skipped there, because that test client ignores cookie Path/Domain.
- **Real gunicorn 21.2 with Flask 2.0.3:** the full client flow, including an interrupted download resumed with Range/If-Range and a SHA-256 check.

### Security and privacy

- **The region endpoints are public, like tiles.** DELETE is unauthenticated, because its worst effect is a recomputation.
- **Folder names show which areas were requested,** but nothing about who asked. Access logging stays off.

## Not yet verified on a real server

- Real `b3sum`. Tests used a stand-in with the same input/output contract (`b3sum -` → `<hash>  -`).
- Python 3.9 itself. Only Python 3.9 syntax was checked automatically; Flask 2.0.3 / Werkzeug 2.0.3 were run on Python 3.13.
- A real 130 GB Protomaps build, including whether its metadata `version` key holds the basemap version.
- systemd hardening and `IPAddressAllow` behaviour on Ubuntu and AlmaLinux.
- Dual-stack IPv6 listening: the build environment had IPv6 disabled, so only the IPv4 fallback ran under gunicorn.
- Avahi publishing and the Cockpit firewall steps. The Avahi service file was validated against Avahi's DTD, but no daemon was run.
- Offline-region cutting on a real planet build. Real tiles are larger, so the write step is bound by disk throughput; the CPU and RAM figures above come from the number of tiles and still apply.
