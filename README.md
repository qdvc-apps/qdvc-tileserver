# QDVC Tileserver

A lightweight Flask app, run as a systemd service on Linux, that serves tiles from a single locally stored PMTiles archive (for example a Protomaps daily planet build) over HTTPS.

Status: design stage. No code yet.

- [docs/design-notes.md](docs/design-notes.md): agreed and proposed design, open questions
- [docs/server-setup.md](docs/server-setup.md): service account, folders, permissions, uploading builds
- [docs/fonts-and-sprites.md](docs/fonts-and-sprites.md): obtaining and arranging fonts, sprites and styles for offline use

## Goals

- Dataset-agnostic tile URLs: `https://server:port/{z}/{x}/{y}.mvt` rather than `/{dataset}/{z}/{x}/{y}.mvt`.
- An endpoint that tells clients which dataset (build) is being served.
- Starts at boot via systemd.
- HTTPS with a self-signed certificate.
- Never contacts the public internet; designed for an off-grid LAN.
- A small single-admin web UI to check and activate new builds.
- No dependency on the `pmtiles` binary: the PMTiles v3 reader is implemented in this project.

## Part of the QDVC suite

This project follows the [QDVC Cursed Knowledge](https://github.com/qdvc-apps/qdvc-cursed-knowledge/) guidance. Reports of platform gotchas found while building it go in [`cursed-knowledge-reports/`](cursed-knowledge-reports/).

## Data attribution

Protomaps basemap tiles are derived from OpenStreetMap and are Produced Works under the Open Database License (ODbL). Clients displaying them must show attribution, for example: Protomaps © OpenStreetMap.
