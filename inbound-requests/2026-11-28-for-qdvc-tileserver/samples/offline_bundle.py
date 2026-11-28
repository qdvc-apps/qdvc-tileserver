"""One-download style bundle for offline use: style JSON + the fonts it uses + its sprites.

Intended location: qdvc_tileserver/offline_bundle.py (standard library only, Python 3.9+),
served as GET /styles/<name>/offline.zip from the assets blueprint.

Without this, an offline client would have to fetch every glyph range of every font stack
one request at a time (hundreds of files) to have labels offline. ZIP layout:

    style.json                      glyphs  = "fonts/{fontstack}/{range}.pbf"   (relative)
                                    sprite  = "sprites/v4/<flavour>"            (relative)
                                    vector sources keep this server's TileJSON URL
    fonts/<stack>/<range>.pbf       only the stacks named in the style's text-font values
    sprites/v4/<flavour>[@2x].{json,png}
    bundle.json                     {"style": name, "assets_commit": …, "fonts": [...]}

The client replaces the relative paths with absolute file:// URLs (MapLibre Native needs
absolute URLs) and swaps the vector source for its downloaded region files.
Output is deterministic (fixed timestamps, sorted entries), so its ETag/SHA-256 only
changes when the style or the assets change.
"""

from __future__ import annotations

import io
import json
import os
import zipfile
from typing import Any, Iterable, List, Optional, Set

FIXED_TIME = (2000, 1, 1, 0, 0, 0)


def _font_names(value: Any, out: Set[str]) -> None:
    """Collect string literals from a text-font value (plain array or expression)."""
    if isinstance(value, str):
        out.add(value)
    elif isinstance(value, list):
        for v in value:
            _font_names(v, out)


def fonts_used(style: dict, available: Iterable[str]) -> List[str]:
    avail = set(available)
    named: Set[str] = set()
    for layer in style.get("layers", []):
        if isinstance(layer, dict):
            _font_names((layer.get("layout") or {}).get("text-font"), named)
    used = sorted(named & avail)
    return used or sorted(avail)       # nothing recognisable: include everything we have


def build_bundle(style: dict, name: str, assets_dir: str, sprite_ref: Optional[str],
                 assets_commit: Optional[str] = None) -> bytes:
    """style: the stored style JSON (before URL rewriting). sprite_ref: 'v4/light' etc.,
    as assets._local_sprite_url would resolve it."""
    fonts_dir = os.path.join(assets_dir, "fonts")
    available = [n for n in os.listdir(fonts_dir) if os.path.isdir(os.path.join(fonts_dir, n))] \
        if os.path.isdir(fonts_dir) else []
    fonts = fonts_used(style, available)

    out_style = json.loads(json.dumps(style))
    out_style["glyphs"] = "fonts/{fontstack}/{range}.pbf"
    if sprite_ref:
        out_style["sprite"] = "sprites/" + sprite_ref

    entries = {}

    def add(arcname: str, data: bytes) -> None:
        entries[arcname] = data

    add("style.json", json.dumps(out_style, indent=1, sort_keys=True).encode("utf-8"))
    for font in fonts:
        folder = os.path.join(fonts_dir, font)
        for fname in os.listdir(folder):
            if fname.endswith(".pbf"):
                with open(os.path.join(folder, fname), "rb") as f:
                    add("fonts/%s/%s" % (font, fname), f.read())
    if sprite_ref:
        version, flavour = sprite_ref.split("/", 1)
        for suffix in (".json", ".png", "@2x.json", "@2x.png"):
            path = os.path.join(assets_dir, "sprites", version, flavour + suffix)
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    add("sprites/%s/%s%s" % (version, flavour, suffix), f.read())
    add("bundle.json", json.dumps({"style": name, "assets_commit": assets_commit,
                                   "fonts": fonts}, sort_keys=True).encode("utf-8"))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for arcname in sorted(entries):
            info = zipfile.ZipInfo(arcname, FIXED_TIME)
            # Glyph PBFs and PNGs barely compress; store them, deflate the JSON.
            info.compress_type = zipfile.ZIP_DEFLATED if arcname.endswith(".json") else zipfile.ZIP_STORED
            info.external_attr = 0o644 << 16
            zf.writestr(info, entries[arcname])
    return buf.getvalue()
