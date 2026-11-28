"""Fonts (glyphs), sprites and MapLibre styles served from assets/."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from typing import Any, Dict, List

from flask import Blueprint, Response, jsonify, request, send_file

from . import offline_bundle
from .web_common import base_url, config, json_error, store

bp = Blueprint("assets", __name__)

_RANGE_RE = re.compile(r"^\d{1,5}-\d{1,5}$")
_SPRITE_RE = re.compile(r"^v\d{1,3}/[A-Za-z0-9_-]{1,64}(@2x)?\.(json|png)$")
_STYLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SPRITE_URL_RE = re.compile(r"/sprites/(v\d{1,3})/([A-Za-z0-9_-]{1,64})/?$")
ASSET_MAX_AGE = 86400


def _assets_path(*parts: str) -> str:
    return os.path.join(config().assets_dir, *parts)


def available_fonts() -> List[str]:
    try:
        return sorted(n for n in os.listdir(_assets_path("fonts"))
                      if not n.startswith(".") and os.path.isdir(_assets_path("fonts", n)))
    except FileNotFoundError:
        return []


def available_styles() -> List[str]:
    try:
        return sorted(n[:-5] for n in os.listdir(_assets_path("styles"))
                      if n.endswith(".json") and _STYLE_RE.match(n[:-5]))
    except FileNotFoundError:
        return []


def available_sprites() -> List[str]:
    """Return sprite base names like 'v4/light'."""
    found = []
    try:
        for version in sorted(os.listdir(_assets_path("sprites"))):
            folder = _assets_path("sprites", version)
            if not re.match(r"^v\d{1,3}$", version) or not os.path.isdir(folder):
                continue
            for name in sorted(os.listdir(folder)):
                if name.endswith(".json") and not name.endswith("@2x.json"):
                    found.append(version + "/" + name[:-5])
    except FileNotFoundError:
        pass
    return found


@bp.get("/fonts/<fontstack>/<glyph_range>.pbf")
def glyphs(fontstack: str, glyph_range: str):
    if not _RANGE_RE.match(glyph_range):
        return json_error(404, "Invalid glyph range.")
    fonts = set(available_fonts())
    # MapLibre may ask for a comma-separated stack; serve the first font we have.
    for font in (f.strip() for f in fontstack.split(",")):
        if font in fonts:
            path = _assets_path("fonts", font, glyph_range + ".pbf")
            if os.path.isfile(path):
                return send_file(path, mimetype="application/x-protobuf", max_age=ASSET_MAX_AGE)
    return json_error(404, "No glyphs for that font stack and range.")


@bp.get("/sprites/<path:subpath>")
def sprite(subpath: str):
    if not _SPRITE_RE.match(subpath):
        return json_error(404, "Unknown sprite file.")
    path = _assets_path("sprites", *subpath.split("/"))
    if not os.path.isfile(path):
        return json_error(404, "Unknown sprite file.")
    mimetype = "application/json" if subpath.endswith(".json") else "image/png"
    return send_file(path, mimetype=mimetype, max_age=ASSET_MAX_AGE)


@bp.get("/styles/")
@bp.get("/styles.json")
def style_list():
    base = base_url()
    response = jsonify(styles=[{"name": n, "url": base + "/styles/" + n + ".json"}
                               for n in available_styles()])
    response.headers["Cache-Control"] = "no-cache"
    return response


@bp.get("/styles/<name>.json")
def style(name: str):
    if not _STYLE_RE.match(name):
        return json_error(404, "Unknown style.")
    path = _assets_path("styles", name + ".json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        return json_error(404, "Unknown style.")
    except ValueError:
        return json_error(500, "Style file %s.json is not valid JSON." % name)
    if not isinstance(doc, dict):
        return json_error(500, "Style file %s.json is not a style object." % name)
    response = jsonify(rewrite_style(doc, base_url(), default_sprite=name))
    response.headers["Cache-Control"] = "no-cache"
    return response


@bp.get("/styles/<name>/offline.zip")
def style_bundle(name: str):
    """The style plus the fonts and sprites it uses, in one deterministic ZIP for offline use."""
    if not _STYLE_RE.match(name):
        return json_error(404, "Unknown style.")
    try:
        with open(_assets_path("styles", name + ".json"), "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (FileNotFoundError, ValueError):
        return json_error(404, "Unknown style.")
    if not isinstance(doc, dict):
        return json_error(404, "Unknown style.")
    style_doc = rewrite_style(doc, base_url(), default_sprite=name)   # sources → this TileJSON
    sprite = style_doc.get("sprite")
    sprite = sprite[0].get("url") if isinstance(sprite, list) and sprite and isinstance(sprite[0], dict) else sprite
    match = _SPRITE_URL_RE.search(str(sprite or ""))
    commit = (store().read().get("assets") or {}).get("commit")
    data = offline_bundle.build_bundle(style_doc, name, config().assets_dir,
                                       "%s/%s" % match.groups() if match else None, commit)
    response = Response(data, mimetype="application/zip")
    response.set_etag(hashlib.sha256(data).hexdigest())
    response.headers["Content-Disposition"] = 'attachment; filename="%s-offline.zip"' % name
    response.headers["Cache-Control"] = "no-cache"
    return response.make_conditional(request)


def _local_sprite_url(url: Any, base: str, default_name: str) -> str:
    match = _SPRITE_URL_RE.search(str(url).split("?")[0])
    if match:
        return "%s/sprites/%s/%s" % (base, match.group(1), match.group(2))
    flavour = default_name.split("-")[0]
    return "%s/sprites/v4/%s" % (base, flavour)


def rewrite_style(style: Dict[str, Any], base: str, default_sprite: str = "light") -> Dict[str, Any]:
    """Point a style's glyphs, sprites and vector sources at this server.

    Every vector source is replaced by this server's TileJSON, so a style
    downloaded from Protomaps never makes a client reach the internet.
    """
    style = copy.deepcopy(style)
    style["glyphs"] = base + "/fonts/{fontstack}/{range}.pbf"
    sprite_value = style.get("sprite")
    if isinstance(sprite_value, str):
        style["sprite"] = _local_sprite_url(sprite_value, base, default_sprite)
    elif isinstance(sprite_value, list):
        for entry in sprite_value:
            if isinstance(entry, dict) and "url" in entry:
                entry["url"] = _local_sprite_url(entry["url"], base, default_sprite)
    sources = style.get("sources")
    if isinstance(sources, dict):
        for source in sources.values():
            if isinstance(source, dict) and source.get("type") == "vector":
                source.pop("tiles", None)
                source["url"] = base + "/tiles.json"
    return style
