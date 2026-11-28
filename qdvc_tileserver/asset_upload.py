"""Install map assets uploaded through the admin UI.

- The basemaps-assets ZIP exactly as GitHub's "Download ZIP" produces it
  (https://github.com/protomaps/basemaps-assets). Only fonts/ and sprites/ are
  taken from it; everything else (scripts, README, ...) is ignored.
- Style JSON files, e.g. saved from npm-style.protomaps.dev.

The ZIP is untrusted input: members are matched against a strict whitelist
(no path from the archive is ever used as-is), sizes are capped, and the new
folders are swapped in only after everything has been extracted.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from typing import IO, Any, Dict, List, Optional

log = logging.getLogger("qdvc_tileserver")

MAX_MEMBERS = 50_000
MAX_MEMBER_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 500 * 1024 * 1024
MAX_STYLE_BYTES = 4 * 1024 * 1024

# An optional single top folder (GitHub uses "basemaps-assets-main/"), then:
_FONT_RE = re.compile(r"^(?:[^/]+/)?fonts/([A-Za-z0-9][A-Za-z0-9 ._-]{0,99})/(\d{1,5}-\d{1,5}\.pbf)$")
_FONT_LICENSE_RE = re.compile(r"^(?:[^/]+/)?fonts/(OFL\.txt)$")
_SPRITE_RE = re.compile(r"^(?:[^/]+/)?sprites/(v\d{1,3})/([A-Za-z0-9_-]{1,64}(?:@2x)?\.(?:json|png))$")
_STYLE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_SPRITE_URL_RE = re.compile(r"/sprites/v\d{1,3}/([A-Za-z0-9_-]{1,64})/?$")
# "style.json" as saved from npm-style.protomaps.dev, plus browsers' renamed copies
_GENERIC_STEM_RE = re.compile(r"^style(?:\s*\(\d+\)|[-_ ]\d+)?$", re.IGNORECASE)

_install_lock = threading.Lock()


class AssetError(Exception):
    """A user-facing problem with an uploaded asset."""


@dataclass
class AssetsInstalled:
    fonts: List[str] = field(default_factory=list)
    sprites: List[str] = field(default_factory=list)
    commit: Optional[str] = None
    files: int = 0
    warnings: List[str] = field(default_factory=list)


def install_assets_zip(stream: IO[bytes], assets_dir: str) -> AssetsInstalled:
    """Extract fonts/ and sprites/ from a basemaps-assets ZIP into assets_dir, replacing them."""
    try:
        archive = zipfile.ZipFile(stream)
    except (zipfile.BadZipFile, OSError):
        raise AssetError("That file is not a ZIP archive.")
    with archive:
        members = archive.infolist()
        if len(members) > MAX_MEMBERS:
            raise AssetError("The ZIP has too many entries to be the basemaps-assets download.")
        plan = []  # (ZipInfo, relative target parts)
        fonts, sprites = set(), set()
        for info in members:
            if info.is_dir():
                continue
            name = info.filename
            m = _FONT_RE.match(name)
            if m:
                plan.append((info, ("fonts", m.group(1), m.group(2))))
                fonts.add(m.group(1))
                continue
            m = _FONT_LICENSE_RE.match(name)
            if m:
                plan.append((info, ("fonts", m.group(1))))
                continue
            m = _SPRITE_RE.match(name)
            if m:
                plan.append((info, ("sprites", m.group(1), m.group(2))))
                if m.group(2).endswith(".json") and "@2x" not in m.group(2):
                    sprites.add(m.group(1) + "/" + m.group(2)[:-5])
        if not fonts or not sprites:
            raise AssetError("No fonts/ and sprites/ folders found. Upload the ZIP from "
                             "github.com/protomaps/basemaps-assets (Code → Download ZIP) without changing it.")
        if any(info.file_size > MAX_MEMBER_BYTES for info, _ in plan):
            raise AssetError("A file in the ZIP is unexpectedly large; refusing to extract it.")
        if sum(info.file_size for info, _ in plan) > MAX_TOTAL_BYTES:
            raise AssetError("The ZIP expands to more than expected; refusing to extract it.")

        comment = archive.comment.decode("ascii", "replace").strip()
        result = AssetsInstalled(fonts=sorted(fonts), sprites=sorted(sprites),
                                 commit=comment if _COMMIT_RE.match(comment) else None,
                                 files=len(plan))
        with _install_lock:
            staging = tempfile.mkdtemp(prefix=".upload-", dir=assets_dir)
            try:
                for info, parts in plan:
                    target = os.path.join(staging, *parts)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with archive.open(info) as src, open(target, "wb") as dst:
                        _copy_capped(src, dst, MAX_MEMBER_BYTES)
                for folder in ("fonts", "sprites"):
                    leftover = _swap_in(os.path.join(staging, folder), os.path.join(assets_dir, folder))
                    if leftover:
                        result.warnings.append(
                            "Could not delete the old %s folder (%s). It is no longer used; "
                            "remove it on the server when convenient." % (folder, leftover))
            except zipfile.BadZipFile as exc:
                raise AssetError("The ZIP is damaged: %s" % exc)
            finally:
                shutil.rmtree(staging, ignore_errors=True)
    log.info("installed map assets: %d fonts, %d sprites, commit %s",
             len(result.fonts), len(result.sprites), result.commit or "unknown")
    return result


def _copy_capped(src: IO[bytes], dst: IO[bytes], limit: int) -> None:
    written = 0
    while True:
        chunk = src.read(1024 * 1024)
        if not chunk:
            return
        written += len(chunk)
        if written > limit:
            raise AssetError("A file in the ZIP is larger than its header claims; refusing it.")
        dst.write(chunk)


def _swap_in(new: str, live: str) -> Optional[str]:
    """Replace `live` with `new` using renames. Returns a leftover path if the old copy can't be removed."""
    old = None
    if os.path.exists(live):
        old = "%s/.old-%s-%d" % (os.path.dirname(live), os.path.basename(live), int(time.time() * 1000))
        os.rename(live, old)
    try:
        os.rename(new, live)
    except OSError:
        if old:
            os.rename(old, live)  # put the previous assets back
        raise
    if old:
        shutil.rmtree(old, ignore_errors=True)
        if os.path.exists(old):
            return old
    return None


def install_style(data: bytes, filename: str, requested_name: str, styles_dir: str) -> str:
    """Validate and save one MapLibre style JSON. Returns the style name used."""
    if len(data) > MAX_STYLE_BYTES:
        raise AssetError("That style file is too large to be a map style.")
    try:
        style = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise AssetError("That file is not valid JSON.")
    if not isinstance(style, dict) or style.get("version") != 8 or not isinstance(style.get("layers"), list):
        raise AssetError("That JSON is not a MapLibre style (needs \"version\": 8 and a \"layers\" list).")

    name = (requested_name or "").strip()
    if not name:
        stem = os.path.splitext(os.path.basename(filename or ""))[0]
        name = stem if stem and not _GENERIC_STEM_RE.match(stem) else _flavour_from_sprite(style) or ""
    if not name:
        raise AssetError("Give the style a name (for example light).")
    if not _STYLE_NAME_RE.match(name):
        raise AssetError("Style names may use only letters, digits, hyphens and underscores.")

    os.makedirs(styles_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".style-", suffix=".json", dir=styles_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(style, f)
        os.chmod(tmp, 0o640)
        os.replace(tmp, os.path.join(styles_dir, name + ".json"))
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    log.info("installed style %s (%d layers)", name, len(style["layers"]))
    return name


def _flavour_from_sprite(style: Dict[str, Any]) -> Optional[str]:
    sprite = style.get("sprite")
    if isinstance(sprite, list) and sprite and isinstance(sprite[0], dict):
        sprite = sprite[0].get("url")
    if isinstance(sprite, str):
        m = _SPRITE_URL_RE.search(sprite.split("?")[0])
        if m:
            return m.group(1)
    return None


def remove_style(name: str, styles_dir: str) -> None:
    if not _STYLE_NAME_RE.match(name or ""):
        raise AssetError("Unknown style.")
    try:
        os.unlink(os.path.join(styles_dir, name + ".json"))
    except FileNotFoundError:
        raise AssetError("Unknown style.")
    log.info("removed style %s", name)
