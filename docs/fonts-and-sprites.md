# Fonts, sprites and styles for offline MapLibre

Besides tiles, MapLibre styles need:

- **glyphs**: font files
- **sprites**: icon sheets for POIs, highway shields and town dots
- **a style JSON**: the layer definitions

Protomaps' published styles fetch glyphs and sprites from the internet. QDVC Tileserver serves all three itself, and you install them through the admin UI. Download the files on any computer with internet access, then upload them from a browser on the LAN.

## Fonts and sprites

1. Go to https://github.com/protomaps/basemaps-assets and choose **Code → Download ZIP**. You can also use the direct link https://github.com/protomaps/basemaps-assets/archive/refs/heads/main.zip. The file is about 7 MB.
2. In the admin UI, under **Map assets → Fonts and sprites**, choose that ZIP file and click **Install fonts and sprites**. Don't unpack it first.

The server takes only the `fonts/` and `sprites/` folders from the ZIP (and the fonts' licence, `OFL.txt`); everything else is ignored. Uploading a newer ZIP later replaces both folders in one go. The dashboard shows the basemaps-assets commit that's installed, which GitHub records in the ZIP.

## Styles

Protomaps publishes ready-made styles at a URL. Open it in a browser and save the page as a `.json` file:

```
https://npm-style.protomaps.dev/style.json?version=5.7.2&theme=light&lang=en
```

- **`theme`:** `light`, `dark`, `white`, `black` or `grayscale`.
- **`lang`:** the label language, e.g. `en`, `de`, `ja`.
- **`version`:** the `@protomaps/basemaps` style version. 5.7.2 is current as of November 2026; any 4.x or newer version works with the Version 4 daily builds.

Then, in the admin UI under **Map assets → Styles**, choose the file and click **Install style**:

- **Naming.** A style is named after its file (`dark.json` becomes the `dark` style), or after the name you type. The browser's default name `style.json` (or `style (1).json`) is named after its theme instead.
- **Replacing.** Uploading a style with an existing name replaces it. **remove** deletes one.
- **Client URL.** Each style is served at `https://tileserver.local:8450/styles/<name>.json`. When it's served, its font, sprite and tile URLs are rewritten to point at this server, so the style never sends clients to the internet.

## What the server exposes

| URL | Contents |
|---|---|
| `/styles/` | List of installed styles with their URLs |
| `/styles/{name}.json` | Style, rewritten to use this server |
| `/fonts/{fontstack}/{range}.pbf` | Glyphs; for a comma-separated stack, the first font that's installed |
| `/sprites/v4/{flavour}.json`, `.png`, `@2x.json`, `@2x.png` | Sprites |
| `/styles/{name}/offline.zip` | The style with relative font and sprite paths, plus only the fonts it uses and its sprites, in one ZIP for offline apps. Answers `If-None-Match` with 304. |

## Client-side pieces that are not tile-server assets

- **MapLibre itself** (`maplibre-gl.js`/`.css`, or the native SDKs) must be bundled into each downstream app, not loaded from a CDN.
- **Right-to-left labels** (Arabic, Hebrew) need MapLibre's RTL text plugin, which apps usually load from a CDN. Bundle it in the app instead.
- **Some scripts aren't supported** by the Protomaps style (e.g. Thai, Tamil) and are hidden in localised styles. That's a style limitation, not an offline problem.

## Licences

The Noto Sans fonts are under the SIL Open Font License, and `OFL.txt` is installed with them. The sprites derive from MIT-licensed tangrams/icons.
