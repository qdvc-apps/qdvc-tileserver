# Design notes

Started 2026-11-28. **Agreed** items are decided; **Proposed** items await the project owner's confirmation; **Open** items need information.

## Agreed

- Port **8450**, HTTPS with a self-signed certificate. Downstream apps are responsible for trusting it.
- All clients are on an **off-grid LAN**. No part of the application ever contacts the public internet.
- All "features worth building in" from the first review: `/dataset`, a dataset header and ETag on tile responses, `/tiles.json`, `/metadata`, `/healthz`, CORS, quiet logging, hardened systemd unit, fonts/sprites/styles.
- A single-admin **web UI** that manages the update routine.
- Service account `qdvc-tileserver` with its home in `/home` (the largest partition). Uploads go into its `inbox/` folder.
- AI assistance logs live in `ai-assistance-logs/`.

## Architecture (proposed)

- **Reader:** our own PMTiles v3 reader. The official Python `pmtiles` package and the PMTiles test fixtures act as a test oracle only.
- **Process model:** gunicorn running **one worker process with several threads** (`gthread`), using gunicorn's TLS options.
  - Tile serving is I/O-bound, so threads are plenty for a LAN.
  - One process means the app can switch datasets in memory: open the new file, then swap a reference under a lock. No `systemctl reload` is needed, and the hash job and its state live in one place.
  - This avoids the Werkzeug development server, which is not for production and logs TLS hang-ups as `ssl.SSLError` (existing Cursed Knowledge entry).
- **Dependencies:** only Flask (with Werkzeug), gunicorn and `b3sum`, all available as Debian/Ubuntu packages, so no PyPI access is ever needed. Password hashing uses Werkzeug's built-in helpers.
- **Code location:** `/opt/qdvc-tileserver/`, root-owned and read-only to the service.
- **Web UI assets:** plain HTML/CSS/JS shipped in the repo. No CDN fonts, scripts or stylesheets.

## No-internet guarantee (proposed)

- **Application level:** no outbound HTTP code at all, no update checks, no telemetry, no CDN references. Styles served to clients have every external URL rewritten to this server.
- **OS level:** the systemd unit sets `IPAddressDeny=any` plus `IPAddressAllow=` for localhost and the LAN ranges in config. The kernel then drops any packet to or from other addresses, in both directions, even if a bug or dependency tried to reach out.
- **Open:** the LAN subnet(s) to allow.

## Server folder layout (proposed)

See [server-setup.md](server-setup.md) for commands and permissions.

```
/home/qdvc-tileserver/
  inbox/    uploads land here (you write, service reads/moves)
  data/     activated .pmtiles builds, unmodified upstream files
  assets/   fonts/, sprites/v4/, styles/ (see fonts-and-sprites.md)
  config/   config.toml (hand-edited; app reads only)
  state/    state.json (app-written: admin credentials, session secret, hash results, current dataset)
  tls/      cert.pem, key.pem
```

## Web UI (proposed)

All admin pages live under `/admin` and need a login. Tile, style, font, sprite, TileJSON, `/dataset` and `/healthz` endpoints stay open to LAN clients.

**First run**
- Setup is protected by a **one-time setup code**, written to the service log (`journalctl -u qdvc-tileserver`) and to `state/`. Otherwise whoever reached the page first could claim the admin account.
- You enter the code and choose a username and password. Only a password hash is stored.
- Forgotten password: a CLI command, run with `sudo -u qdvc-tileserver`, resets it.

**Sessions**
- Signed session cookie marked `Secure`, `HttpOnly` and `SameSite=Strict`, plus a CSRF token on every form.
- Gentle back-off after failed logins.

**Inbox scan**
- Lists `.pmtiles` files in `inbox/`. Ignores dotfiles and `.rsync-partial/`.
- Marks a file as "uploading" while its size or modification time is still changing.
- Flags files the service can't read, and shows the `chmod g+r` fix.

**Check**
1. Quick header check: PMTiles magic, spec v3, vector tiles, metadata readable. Shows basemap version, OSM timestamp, zoom range and size.
2. Warns if the basemap **major** version differs from the live dataset, because downstream styles may need updating.
3. You paste the BLAKE3 hash from the Protomaps builds page, or upload a sidecar file next to the build.
4. The server runs `b3sum` in the background with a progress bar. Expect a few minutes on SSD and longer on HDD. Results are saved to `state.json`.

**Activate**
1. Only offered for a file that passed the check.
2. Moves the file from `inbox/` to `data/` (an instant rename), switches to it in memory, and records it as current.
3. Clients see the new dataset name and ETag on their next request.

**Housekeeping**
- Free disk space.
- Roll back to the previous build.
- Delete superseded builds.
- The certificate's SHA-256 fingerprint, plus a download link for the public certificate (`/certificate.pem`) so downstream apps can import it and compare fingerprints.

**Optional:** a preview map in the admin UI, using a vendored copy of MapLibre GL JS, to eyeball a dataset before or after activation.

## Endpoints (draft)

| Path | Purpose |
|---|---|
| `GET /{z}/{x}/{y}.mvt` (and `.pbf`) | Tile. 204 if absent within range; 404 if out of range. |
| `GET /{dataset}/{z}/{x}/{y}.mvt` | Versioned path; 404 if `{dataset}` is not current. |
| `GET /dataset` | Dataset name, file, size, basemap version, OSM timestamp, zoom range, bounds, centre. |
| `GET /tiles.json` | TileJSON 3.0.0 with attribution. |
| `GET /metadata` | Raw archive metadata. |
| `GET /styles/{name}.json` | Style with glyph, sprite and source URLs rewritten to this server. |
| `GET /fonts/{fontstack}/{range}.pbf` | Glyphs; first existing font in a comma-separated stack. |
| `GET /sprites/v4/{name}` | Sprite JSON/PNG. |
| `GET /certificate.pem` | Public certificate, for clients to import. |
| `GET /healthz` | Liveness/readiness. |
| `/admin/…` | Web UI (login required). |

## Open questions

1. Server distro and version, and how packages get onto it (local apt mirror, copied `.deb` files, or briefly online for installs).
2. LAN subnet(s) for `IPAddressAllow=`.
3. How the Protomaps builds page presents the BLAKE3 hash (a string to copy, or a downloadable file), to decide between paste-in and a sidecar file.
4. Whether the one-time setup code is acceptable, or plain first-come setup is preferred.
5. Whether to include the optional preview map.
