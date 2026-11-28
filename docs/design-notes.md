# Design notes

Started 2026-11-28. Records what was decided and why. For setup, see [install.md](install.md).

## Decisions

- **Port 8450, HTTPS, self-signed certificate.** Downstream apps are responsible for trusting it. The server offers the public certificate at `/certificate.pem`, and the dashboard shows its SHA-256 fingerprint.
- **Off-grid LAN; never contacts the internet.** The app contains no outbound network code. The systemd unit also sets `IPAddressDeny=any`, with `IPAddressAllow=` limited to loopback and private/link-local ranges. The server firewall simply opens port 8450.
- **Distribution packages only.** Dependencies are Python ≥ 3.9, Flask, gunicorn and `b3sum`, via apt (Ubuntu/Debian) or dnf with EPEL (AlmaLinux). Nothing comes from PyPI. The code targets the oldest versions in scope: Python 3.9, Flask 2.0 and gunicorn 21 on AlmaLinux 9, and gunicorn 20.1 on Ubuntu 24.04.
- **Config is INI** (`configparser`), because `tomllib` needs Python 3.11. State the app writes is JSON.
- **No third-party HTML, CSS or JS.** The admin UI is hand-written HTML and CSS with no JavaScript. A meta refresh updates the page during a hash check. There is no preview map.
- **Single admin account,** created on first run with a one-time setup code that is printed to the service log.
- **The hash is pasted in by hand,** copied from the Protomaps builds page. Either a bare hash or a `b3sum` output line is accepted.

## Architecture

| Module | Role |
|---|---|
| `pmtiles.py` | PMTiles v3 reader written from the spec: header, varint directories, Hilbert tile IDs, leaf directories, run-length entries. Cross-checked against the official Python reader on its fixtures, on 287,381 tile IDs and on archives with leaf directories. |
| `datasets.py` | Live dataset, inbox scan, verification records, activation, rollback and deletion. |
| `hashing.py` | Background `b3sum -` job that streams the file in for exact progress and can be cancelled. It drops hashed pages from the page cache so the live dataset stays cached. |
| `state.py` | JSON state with `flock` and atomic replace, so the CLI can safely edit it while the server runs. |
| `auth.py` | PBKDF2-SHA256 (600,000 iterations), setup codes, login back-off. Standard library only. |
| `public.py`, `assets.py`, `admin.py` | Flask blueprints. |
| `__main__.py` | CLI: `reset-password`, `status`, `inspect FILE`. |

### Process model

gunicorn runs with **one worker process and 16 threads**. The live dataset is an object reference: switching opens the new file and swaps the reference. Requests already in flight finish on the old reader, which closes its file when the last reference goes away. No restart or `systemctl reload` is needed.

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
| `/admin/…` | Web UI. |

Every public response carries `X-QDVC-Dataset` (when a dataset is live) and CORS headers, with `ETag` and `X-QDVC-Dataset` exposed to browser scripts.

## Not yet verified on a real server

- Running under gunicorn. It could not be installed in the build environment; tests used Flask's test client and Werkzeug's HTTPS server.
- Real `b3sum`. Tests used a stand-in with the same input/output contract (`b3sum -` → `<hash>  -`).
- Flask 2.0 / Python 3.9 at runtime. Only Python 3.9 syntax was checked automatically.
- A real 130 GB Protomaps build, including whether its metadata `version` key holds the basemap version.
- systemd hardening and `IPAddressAllow` behaviour on Ubuntu and AlmaLinux.
