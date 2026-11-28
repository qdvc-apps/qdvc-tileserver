# QDVC Tileserver

> [!IMPORTANT]
> QDVC Tileserver is a dedicated tileserver **specifically for QDVC applications**. It uses **[pmtiles](https://docs.protomaps.com/pmtiles/) format** both for the underlying full-Earth dataset as well as for responses to specific requests (e.g., for regions of a map). Whilst a QDVC Tileserver instance can also be used as an classic tile server through requests like `<SERVER>/{z}/{x}/{y}.mvt`, it has specific functionalities custom-built for QDVC applications.

## Overview

This is a lightweight Flask app, run as a systemd service on Linux, that serves tiles from a single locally stored PMTiles archive (for example a Protomaps daily planet build) over HTTPS on an off-grid LAN.

- **Dataset-agnostic tile URLs:** `https://tileserver.local:8450/{z}/{x}/{y}.mvt`.
- **`/dataset`** tells clients which build is live; every tile response carries an `X-QDVC-Dataset` header.
- **TileJSON, and MapLibre styles that only reference this server:** glyphs, sprites and tiles are all served locally.
- **Offline regions for QDVC apps.** Apps can download regional `.pmtiles` cuts of the live build, plus a world overview and a one-file style bundle, for use away from the LAN. Prepared files are a short-lived, rebuildable cache.
- **A small single-admin web UI.** You upload a build into an inbox, paste its BLAKE3 hash, check it, then switch over instantly with no restart. Rollback and clean-up are included.
- **Never contacts the internet,** enforced in the app and by systemd's IP address filtering.
- **Reachable by `<hostname>.local` via Avahi (mDNS),** over IPv6 and IPv4. An optional DNS-SD service file lets apps discover the server, and the dashboard flags certificate names that don't match how you reached it.
- **No dependency on the `pmtiles` binary.** The PMTiles v3 reader is part of this project and uses only the Python standard library.
- **Distribution packages only:** Python ≥ 3.9, Flask, gunicorn and `b3sum`. Nothing from PyPI and no third-party HTML, CSS or JS.

## Documentation

- [docs/install.md](docs/install.md): everything on the server: packages (apt and dnf), service account and folders, certificate, systemd, firewall (incl. Cockpit), `.local` names via Avahi, first run, uploading builds, offline regions
- [docs/fonts-and-sprites.md](docs/fonts-and-sprites.md): fonts, sprites and styles for offline MapLibre
- [docs/design-notes.md](docs/design-notes.md): decisions, architecture, endpoints, offline-region review and measurements, what's not yet verified
- [inbound-requests/](inbound-requests/): feature requests from client apps, with their specifications

## Development

```bash
python3 -m unittest discover -s tests
```

The tests need only Flask; they build their own PMTiles archives and use a stand-in for `b3sum`.

## Part of the QDVC suite

This project follows the [QDVC Cursed Knowledge](https://github.com/qdvc-apps/qdvc-cursed-knowledge/) guidance. Reports of platform gotchas found while building it go in [`cursed-knowledge-reports/`](cursed-knowledge-reports/). AI assistance logs are in [`ai-assistance-logs/`](ai-assistance-logs/).

## Data attribution

Protomaps basemap tiles are derived from OpenStreetMap and are Produced Works under the Open Database License (ODbL); show attribution such as "Protomaps © OpenStreetMap". The Noto Sans fonts are under the SIL Open Font License; the Protomaps sprites derive from MIT-licensed tangrams/icons.
