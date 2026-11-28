"""Shared fixtures: a throwaway service home with archives, assets and a fake b3sum."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time

import werkzeug.test

from qdvc_tileserver.config import Config

# Werkzeug < 2.3 (e.g. 2.0.3 on AlmaLinux 9, 2.0.2 on Ubuntu 22.04): the test client sends
# every cookie with every request, ignoring Path and Domain. Browsers don't, so tests that
# depend on cookie scoping are skipped there (the behaviour is checked with curl instead).
TEST_CLIENT_IGNORES_COOKIE_SCOPE = hasattr(werkzeug.test, "_TestCookieJar")

from pmtiles_writer import write_pmtiles

FAKE_B3SUM = """#!%s
# Stand-in for b3sum in tests: prints SHA-256 (also 64 hex chars) in b3sum's format.
import hashlib, sys
h = hashlib.sha256()
for chunk in iter(lambda: sys.stdin.buffer.read(1 << 20), b""):
    h.update(chunk)
print(h.hexdigest() + "  -")
""" % sys.executable


def sample_tiles(max_zoom=3, version_tag=b""):
    tiles = {}
    for z in range(0, max_zoom + 1):
        for x in range(1 << z):
            for y in range(1 << z):
                if (x + y) % 3 != 2:  # leave holes for 204 responses
                    tiles[(z, x, y)] = b"tile %d/%d/%d " % (z, x, y) + version_tag
    return tiles


def file_hash(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class ServiceHome:
    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="qdvc-test-")
        for sub in ("inbox", "data", "assets", "config", "state", "tls"):
            os.makedirs(os.path.join(self.root, sub))
        # The region cache follows $XDG_CACHE_HOME; keep tests out of the real ~/.cache.
        os.environ["XDG_CACHE_HOME"] = os.path.join(self.root, "cache")
        self.b3sum = os.path.join(self.root, "fake-b3sum")
        with open(self.b3sum, "w") as f:
            f.write(FAKE_B3SUM)
        os.chmod(self.b3sum, os.stat(self.b3sum).st_mode | stat.S_IXUSR)

    def config(self, **overrides):
        values = dict(home=self.root, public_url="", cors_allow_origin="*", tile_max_age=3600,
                      leaf_cache_size=16, b3sum=self.b3sum, upload_settle_seconds=60)
        values.update(overrides)
        return Config(**values)

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def add_inbox_build(self, name, version="4.2.0", max_zoom=3, settled=True, **kwargs):
        path = self.path("inbox", name)
        write_pmtiles(path, sample_tiles(max_zoom, name.encode()),
                      {"version": version, "name": "Test basemap",
                       "planetiler:osm:osmosisreplicationtime": "2026-11-27T05:00:00Z",
                       "attribution": "© OpenStreetMap",
                       "vector_layers": [{"id": "water", "fields": {}}]}, **kwargs)
        if settled:
            old = time.time() - 3600
            os.utime(path, (old, old))
        return path

    def add_assets(self):
        font = self.path("assets", "fonts", "Noto Sans Regular")
        os.makedirs(font)
        with open(os.path.join(font, "0-255.pbf"), "wb") as f:
            f.write(b"\x0a\x05glyph")
        sprites = self.path("assets", "sprites", "v4")
        os.makedirs(sprites)
        for name in ("light.json", "light.png", "light@2x.json", "light@2x.png"):
            with open(os.path.join(sprites, name), "wb") as f:
                f.write(b"{}" if name.endswith(".json") else b"\x89PNG")
        os.makedirs(self.path("assets", "styles"))
        style = {
            "version": 8,
            "glyphs": "https://protomaps.github.io/basemaps-assets/fonts/{fontstack}/{range}.pbf",
            "sprite": "https://protomaps.github.io/basemaps-assets/sprites/v4/light",
            "sources": {"protomaps": {"type": "vector", "url": "pmtiles://https://example.com/x.pmtiles",
                                      "attribution": "Protomaps"}},
            "layers": [{"id": "bg", "type": "background"}],
        }
        with open(self.path("assets", "styles", "light.json"), "w") as f:
            json.dump(style, f)

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)
