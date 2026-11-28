# Fonts, sprites and styles for offline MapLibre

MapLibre styles need three things besides tiles:

- **glyphs**: font files, one per font and Unicode block
- **sprites**: icon sheets for POIs, highway shields and town dots
- **a style JSON**: the layer definitions

Protomaps' published styles fetch glyphs and sprites from `protomaps.github.io`. On the off-grid LAN, QDVC Tileserver serves all three itself.

Do steps 1–3 on a machine with internet access, then copy the results to the server.

## 1. Get the fonts and sprites

Download the Protomaps assets repository, which is about 14 MB of fonts and 300 KB of sprites:

```bash
git clone --depth 1 https://github.com/protomaps/basemaps-assets
git -C basemaps-assets log -1 --format='%H %cd'   # note this for your records
```

You can also download `https://github.com/protomaps/basemaps-assets/archive/refs/heads/main.zip` and unzip it.

As of commit `028c18f` (31 Oct 2025) the repository contains:

```
fonts/
  Noto Sans Regular/            0-255.pbf … 65280-65535.pbf  (256 files)
  Noto Sans Medium/             (256 files)
  Noto Sans Italic/             (256 files)
  Noto Sans Devanagari Regular v1/  (256 files; only for Hindi/Marathi/Nepali labels)
  OFL.txt
sprites/
  v3/                           (for v3 tiles; not needed)
  v4/  light, dark, white, black, grayscale
       each as .json, .png, @2x.json, @2x.png
```

You need `fonts/` and `sprites/v4/`. The v4 sprites match the Version 4 daily builds.

## 2. Get style JSON files

For each flavour you want (`light`, `dark`, `white`, `black`, `grayscale`), open maps.protomaps.com, choose the flavour and label language, and use **Get style JSON**. Save each file as `<flavour>.json`, or as `<flavour>-<lang>.json` if you keep several languages.

The glyph, sprite and tile URLs inside the downloaded JSON don't matter. When QDVC Tileserver serves a style, it rewrites those URLs to point at itself. Downstream apps then need a single URL, for example `https://tileserver.local:8450/styles/light.json`.

Use a style version compatible with the tiles. The Version 4 daily builds need `@protomaps/basemaps` style v4.0.0 or newer.

## 3. Arrange the files

```
assets/
  fonts/
    Noto Sans Regular/
    Noto Sans Medium/
    Noto Sans Italic/
    Noto Sans Devanagari Regular v1/
    OFL.txt
  sprites/
    v4/
      light.json  light.png  light@2x.json  light@2x.png
      dark.json   …
  styles/
    light.json
    dark.json
  SOURCE.txt          # basemaps-assets commit and date, and style package version
```

Keep `OFL.txt`, the fonts' SIL Open Font License. The sprites are derived from MIT-licensed tangrams/icons.

## 4. Copy to the server

From the folder containing `assets/`, as your regular user (a member of the `qdvc-tileserver` group; see [install.md](install.md), step 2):

```bash
rsync -rt --perms --chmod=D2770,F640 --progress \
  assets/ youruser@tileserver.local:/home/qdvc-tileserver/assets/
```

Font folder names contain spaces. `rsync` handles them, but quote them if you type individual paths.

## 5. What the server will expose

| URL | Served from |
|---|---|
| `/fonts/{fontstack}/{range}.pbf` | `assets/fonts/{fontstack}/{range}.pbf` |
| `/sprites/v4/{flavour}.json`, `.png`, `@2x.json`, `@2x.png` | `assets/sprites/v4/` |
| `/styles/{name}.json` | `assets/styles/{name}.json`, with URLs rewritten to this server |

MapLibre can request several fonts at once, for example `/fonts/Noto Sans Medium,Noto Sans Regular/0-255.pbf`. The server will answer with the first font in the list that exists.

## Client-side pieces that are not tile-server assets

- **MapLibre itself** (`maplibre-gl.js`/`.css`, or the native SDKs) must be bundled into each downstream app, not loaded from a CDN.
- **Right-to-left labels** (Arabic, Hebrew) need MapLibre's RTL text plugin, which apps usually load from a CDN. Bundle it in the app, or have this server host a copy.
- Scripts the Protomaps style does not support (e.g. Thai, Tamil) are hidden in localised styles. That is a style limitation, not an offline problem.
