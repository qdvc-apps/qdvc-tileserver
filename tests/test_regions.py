"""Tests for the region samples. Intended location: tests/test_regions.py.

Uses the existing tests/pmtiles_writer.py to build source archives and the existing
PMTilesReader to read the results back. Run with: python3 -m unittest discover -s tests
"""

import gzip
import hashlib
import io
import json
import os
import shutil
import tempfile
import time
import unittest
import zipfile

from flask import Flask

from qdvc_tileserver import offline_bundle, pmtiles, pmtiles_write, region_extract as rx
from qdvc_tileserver import regions, regions_api
from qdvc_tileserver.pmtiles import PMTilesReader

from pmtiles_writer import write_pmtiles

BBOX = (-10.0, 35.0, 30.0, 60.0)   # a chunk of Europe
BBOX_TEXT = "-10,35,30,60"


def planet_tiles(max_zoom=6):
    """Every tile z0..max_zoom; 'ocean' tiles (x+y divisible by 4) share one blob."""
    tiles = {}
    for z in range(max_zoom + 1):
        for x in range(1 << z):
            for y in range(1 << z):
                tiles[(z, x, y)] = b"ocean" if (x + y) % 4 == 0 else ("land %d/%d/%d" % (z, x, y)).encode() * 3
    return tiles


class FakeActive:
    def __init__(self, path, name):
        self.reader = PMTilesReader(path)
        self.name = name
        self.summary = {"basemap_version": "4.13.0", "attribution": "© OpenStreetMap"}
        self.blake3 = "ab" * 32


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.tiles = planet_tiles()
        self.src = os.path.join(self.dir, "20261127.pmtiles")
        write_pmtiles(self.src, self.tiles, {"vector_layers": [{"id": "earth", "fields": {}}]},
                      leaf_size=50, force_leaves=True)
        self.reader = PMTilesReader(self.src)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def inside(self, bbox, z0, z1):
        out = set()
        for z, x0, x1, y0, y1 in rx.tile_ranges(bbox, z0, z1):
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    out.add((z, x, y))
        return out


# ------------------------------------------------------------------ processing (pure)

class ExtractTests(Base):
    def test_tile_ranges_reference(self):
        self.assertEqual(rx.count_tiles((-180, -85.0511, 180, 85.0511), 0, 3), 1 + 4 + 16 + 64)
        (z, x0, x1, y0, y1), = list(rx.tile_ranges((-0.12, 51.5, -0.11, 51.51), 10, 10))
        self.assertEqual((x0, y0), (511, 340))          # London at z10

    def test_locate_matches_get_tile(self):
        for (z, x, y) in list(self.tiles)[::53]:
            off, ln = pmtiles_write.locate(self.reader, pmtiles.zxy_to_tile_id(z, x, y))
            self.assertEqual(pmtiles_write.read_at(self.reader, off, ln), self.reader.get_tile(z, x, y))

    def test_roundtrip(self):
        p = rx.plan(self.reader, BBOX, 0, 5)
        out = os.path.join(self.dir, "region.pmtiles")
        summary = rx.write(self.reader, p, out)
        o = PMTilesReader(out)
        self.assertEqual((o.header.min_zoom, o.header.max_zoom), (0, 5))
        self.assertEqual((o.header.bounds[0], o.header.bounds[3]), (-10.0, 60.0))
        inside = self.inside(BBOX, 0, 5)
        for key in inside:
            self.assertEqual(gzip.decompress(o.get_tile(*key)), self.tiles[key], key)
        outside = [k for k in self.tiles if k[0] <= 5 and k not in inside]
        self.assertTrue(outside)
        self.assertTrue(all(o.get_tile(*k) is None for k in outside))
        self.assertLess(summary["contents"], summary["tiles"])      # ocean blob stored once
        self.assertEqual(o.metadata["vector_layers"][0]["id"], "earth")
        self.assertEqual(summary["bytes"], os.path.getsize(out))

    def test_whole_world_with_leaf_directories(self):
        out = os.path.join(self.dir, "all.pmtiles")
        rx.write(self.reader, rx.plan(self.reader, regions.WORLD_BBOX, 0, 6), out)
        o = PMTilesReader(out)
        for key, value in list(self.tiles.items())[::37]:
            self.assertEqual(gzip.decompress(o.get_tile(*key)), value)
        root, leaves = pmtiles_write.build_directories(
            list(range(10000)), [1] * 10000, [5] * 10000, [i * 5 for i in range(10000)], 2, leaf_size=1000)
        self.assertTrue(leaves)
        self.assertLessEqual(len(root), pmtiles_write.ROOT_MAX)

    def test_output_is_deterministic(self):
        a, b = os.path.join(self.dir, "a.pmtiles"), os.path.join(self.dir, "b.pmtiles")
        rx.write(self.reader, rx.plan(self.reader, BBOX, 0, 5), a)
        rx.write(self.reader, rx.plan(self.reader, BBOX, 0, 5), b)
        with open(a, "rb") as fa, open(b, "rb") as fb:
            self.assertEqual(fa.read(), fb.read())

    def test_estimate_exact_and_sampled(self):
        est = rx.estimate(self.reader, BBOX, 0, 5)
        self.assertTrue(est["exact"])
        self.assertEqual(est["tiles"], rx.count_tiles(BBOX, 0, 5))
        out = os.path.join(self.dir, "r.pmtiles")
        rx.write(self.reader, rx.plan(self.reader, BBOX, 0, 5), out)
        data_len = PMTilesReader(out).header.tile_data_length
        self.assertGreaterEqual(est["bytes"], data_len)
        self.assertLess(est["bytes"] - data_len, 20000)
        old = rx.EXACT_ESTIMATE_LIMIT
        rx.EXACT_ESTIMATE_LIMIT = 10
        try:
            sampled = rx.estimate(self.reader, BBOX, 0, 5)
        finally:
            rx.EXACT_ESTIMATE_LIMIT = old
        self.assertFalse(sampled["exact"])
        self.assertGreater(sampled["bytes"], 0)

    def test_limits_and_validation(self):
        with self.assertRaisesRegex(rx.ExtractError, "too large"):
            rx.plan(self.reader, BBOX, 0, 6, max_tiles=10)
        self.assertTrue(rx.estimate(self.reader, BBOX, 0, 6, max_tiles=10)["too_large"])
        for bad in ([170, 0, -170, 10], [0, 0, 1], [0, 10, 1, 5], ["a", 0, 1, 1], [True, 0, 1, 1],
                    [float("nan"), 0, 1, 1]):
            with self.assertRaises(rx.ExtractError):
                rx.validate_bbox(bad)
        with self.assertRaisesRegex(rx.ExtractError, "outside the dataset"):
            rx.plan(self.reader, BBOX, 9, 12)
        self.assertEqual(rx.plan(self.reader, BBOX, 0, 15).maxzoom, 6)   # clamped, not an error

    def test_progress_and_atomic_output(self):
        seen = []
        p = rx.plan(self.reader, BBOX, 0, 5, progress=seen.append)
        out = os.path.join(self.dir, "x.pmtiles")
        rx.write(self.reader, p, out, progress=seen.append)
        self.assertEqual(seen[-1], 1.0)
        self.assertTrue(all(a <= b + 1e-9 for a, b in zip(seen, seen[1:])))
        self.assertFalse(os.path.exists(out + ".partial"))


# ------------------------------------------------------------------ keys and cache location

class KeyTests(unittest.TestCase):
    def test_normalisation_and_names(self):
        a = regions.RegionKey.parse("20261127", "-0.25,51.4,0.1,51.6", 13)
        b = regions.RegionKey.parse("20261127", [-0.250001, 51.400002, 0.1, 51.6], 13)
        self.assertEqual(a, b)                                   # same request, same key
        self.assertEqual(a.name, "20261127_-0.25000_51.40000_0.10000_51.60000_z13")
        self.assertEqual(a.bbox_text, "-0.25000,51.40000,0.10000,51.60000")
        self.assertEqual(regions.RegionKey.from_name(a.name), a)
        weird = regions.RegionKey.parse("planet_v4.2", "-0.000001,0,1,1", 2)  # '_' in dataset, -0.0
        self.assertEqual(regions.RegionKey.from_name(weird.name), weird)
        self.assertNotIn("-0.00000", weird.name)
        self.assertIsNone(regions.RegionKey.from_name("junk"))

    def test_rejections(self):
        for dataset, bbox, z in (("../x", BBOX_TEXT, 5), ("20261127", "1,2,3", 5), ("20261127", "a,b,c,d", 5),
                                 ("20261127", BBOX_TEXT, 16), ("20261127", BBOX_TEXT, True),
                                 ("20261127", "0,0,0.000001,1", 5), ("20261127", "nan,0,1,1", 5)):
            with self.assertRaises(rx.ExtractError, msg=(dataset, bbox, z)):
                regions.RegionKey.parse(dataset, bbox, z)

    def test_cache_root_follows_xdg(self):
        self.assertEqual(regions.cache_root({"XDG_CACHE_HOME": "/srv/c"}), "/srv/c/qdvc-tileserver/regions")
        home = os.path.join(os.path.expanduser("~"), ".cache", "qdvc-tileserver", "regions")
        self.assertEqual(regions.cache_root({}), home)
        self.assertEqual(regions.cache_root({"XDG_CACHE_HOME": "relative/dir"}), home)   # ignored per spec


# ------------------------------------------------------------------ the cache

class CacheBase(Base):
    def setUp(self):
        super().setUp()
        self.active = FakeActive(self.src, "20261127")
        self.now = time.time()
        self.cache_dir = os.path.join(self.dir, "cache")
        self.cache = self.make_cache()

    def make_cache(self, **kw):
        return regions.RegionCache(self.cache_dir, lambda: self.active, clock=lambda: self.now, **kw)

    def key(self, bbox=BBOX_TEXT, z=5, dataset="20261127"):
        return self.cache.resolve(dataset, bbox, z)

    def ready(self, key, timeout=10.0):
        end = time.time() + timeout
        while time.time() < end:
            st = self.cache.status(key)
            if st["state"] in ("ready", "failed"):
                return st
            time.sleep(0.02)
        self.fail("region %s did not finish" % key.name)


class CacheTests(CacheBase):
    def test_prepare_manifest_and_files(self):
        key = self.key()
        self.assertEqual(self.cache.status(key), {"state": "absent"})
        self.assertIn(self.cache.prepare(key)["state"], ("queued", "running", "ready"))
        st = self.ready(key)
        self.assertEqual(st["state"], "ready", st)
        m = st["manifest"]
        self.assertEqual((m["format"], m["role"], m["key"], m["dataset"]),
                         ("qdvc-region-pack", "region", key.name, "20261127"))
        self.assertNotIn("title", m)
        self.assertEqual(m["source"]["build"], "20261127")
        path = self.cache.file_path(key, "tiles.pmtiles")
        self.assertTrue(path.startswith(os.path.join(self.cache_dir, "w%d" % regions.WRITER_VERSION)))
        with open(path, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), m["files"][0]["sha256"])
        self.assertIsNone(self.cache.file_path(key, "../../etc/passwd"))
        self.assertEqual(self.cache.prepare(key)["state"], "ready")     # idempotent
        self.assertTrue(self.cache.estimate(key)["ready"])

    def test_zoom_clamped_into_key_and_dataset_must_be_live(self):
        self.assertEqual(self.key(z=15).z, 6)
        with self.assertRaises(regions.NotLive):
            self.key(dataset="20250101")
        self.active = None
        with self.assertRaises(regions.NoDataset):
            self.key()

    def test_confirm_removes_entry_but_open_downloads_survive(self):
        key = self.key()
        self.cache.prepare(key)
        self.ready(key)
        with open(self.cache.file_path(key, "tiles.pmtiles"), "rb") as download:
            self.assertTrue(self.cache.confirm(key))
            self.assertEqual(download.read(7), b"PMTiles")          # still readable after deletion
        self.assertEqual(self.cache.status(key), {"state": "absent"})
        self.assertFalse(self.cache.confirm(key))                  # idempotent

    def test_expiry_counts_from_last_download(self):
        key = self.key()
        self.cache.prepare(key)
        self.ready(key)
        self.now += 6 * 86400
        self.cache.touch(key)                                      # downloaded on day 6
        self.now += 5 * 86400                                      # day 11: 5 days since download
        self.assertEqual(self.cache.expire(), [])
        self.now += 3 * 86400                                      # 8 days since download
        self.assertEqual(self.cache.expire(), [key.name])

    def test_cache_days_zero_keeps_until_confirmed(self):
        self.cache = self.make_cache(cache_days=0)
        key = self.key()
        self.cache.prepare(key)
        self.ready(key)
        self.now += 400 * 86400
        self.assertEqual(self.cache.expire(), [])

    def test_dataset_switch_expires_old_entries(self):
        key = self.key()
        self.cache.prepare(key)
        self.ready(key)
        self.active = FakeActive(self.src, "20270101")
        self.assertEqual(self.cache.expire(), [key.name])

    def test_size_cap_evicts_least_recently_downloaded(self):
        a, b = self.key(), self.key("0,40,20,55")
        for k in (a, b):
            self.cache.prepare(k)
            self.ready(k)
        self.now += 60
        self.cache.touch(a)                                        # a used more recently than b
        size_a = self.cache.manifest(a)["files"][0]["bytes"]
        self.cache.max_bytes = size_a
        self.assertEqual(self.cache.expire(), [b.name])

    def test_entries_and_clear(self):
        key = self.key()
        self.cache.prepare(key)
        self.ready(key)
        [e] = self.cache.entries()
        self.assertEqual((e["key"], e["state"]), (key, "ready"))
        self.assertGreater(e["bytes"], 0)
        self.assertEqual(self.cache.clear(), 1)
        self.assertEqual(self.cache.entries(), [])

    def test_queue_limit_and_failures(self):
        self.cache.max_queue = 0
        with self.assertRaises(regions.QueueFull):
            self.cache.prepare(self.key())
        self.cache.max_queue = 8
        self.cache.max_tiles = 10
        key = self.key()
        # Too large is refused at once (400 over HTTP), not accepted and failed later.
        with self.assertRaisesRegex(rx.ExtractError, "too large"):
            self.cache.prepare(key)
        self.assertEqual(self.cache.entries(), [])
        self.cache.max_tiles = rx.DEFAULT_MAX_TILES
        self.cache.min_free_bytes = 10 ** 18          # a failure inside the job
        self.cache.prepare(key)
        st = self.ready(key)
        self.assertEqual(st["state"], "failed")
        self.assertIn("not enough disk space", st["error"])
        self.assertEqual([e["state"] for e in self.cache.entries()], ["failed"])

    def test_restart_cleans_up_and_old_writer_versions_go(self):
        os.makedirs(os.path.join(self.cache.root, ".building-x"))
        os.makedirs(os.path.join(self.cache_dir, "w0", "old"))
        self.make_cache()
        self.assertEqual(os.listdir(self.cache_dir), ["w%d" % regions.WRITER_VERSION])
        self.assertEqual(os.listdir(self.cache.root), [])


# ------------------------------------------------------------------ HTTP

class ApiTests(CacheBase):
    def setUp(self):
        super().setUp()
        app = Flask(__name__)
        app.extensions["qdvc"] = {"regions": self.cache}
        app.register_blueprint(regions_api.bp)
        self.client = app.test_client()
        self.url = "/20261127/regions/%s/5" % BBOX_TEXT

    def test_full_flow(self):
        r = self.client.get(self.url + "/estimate")
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()["tiles"], rx.count_tiles(BBOX, 0, 5))
        self.assertEqual(self.client.get(self.url).get_json(), {"state": "absent"})
        self.assertEqual(self.client.get(self.url + "/tiles.pmtiles").status_code, 404)
        r = self.client.post(self.url)
        self.assertIn(r.status_code, (200, 202))
        self.ready(self.key())
        self.assertEqual(self.client.post(self.url).status_code, 200)
        manifest = self.client.get(self.url + "/manifest.json")
        sha = manifest.get_json()["files"][0]["sha256"]
        full = self.client.get(self.url + "/tiles.pmtiles")
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.headers["ETag"], '"%s"' % sha)
        part = self.client.get(self.url + "/tiles.pmtiles",
                               headers={"Range": "bytes=0-126", "If-Range": '"%s"' % sha})
        self.assertEqual(part.status_code, 206)
        self.assertEqual(part.data, full.data[:127])
        stale = self.client.get(self.url + "/tiles.pmtiles",
                                headers={"Range": "bytes=0-126", "If-Range": '"other"'})
        self.assertEqual(stale.status_code, 200)                  # changed: send the whole file
        for response in (manifest, full, part, stale):
            response.close()            # send_file responses hold the file open until closed
        # Differently written coordinates name the same cached entry.
        self.assertEqual(self.client.get("/20261127/regions/-10.000001,35,30,60.0/5").get_json()["state"], "ready")
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertEqual(self.client.get(self.url).get_json(), {"state": "absent"})

    def test_errors(self):
        self.assertEqual(self.client.get("/20250101/regions/%s/5" % BBOX_TEXT).status_code, 404)
        self.assertEqual(self.client.get("/20261127/regions/1,2,3/5").status_code, 400)
        self.assertEqual(self.client.post("/20261127/regions/%s/16" % BBOX_TEXT).status_code, 400)
        self.cache.max_queue = 0
        self.assertEqual(self.client.post(self.url).status_code, 429)
        self.active = None
        self.assertEqual(self.client.get(self.url).status_code, 503)

    def test_switched_off(self):
        app = Flask(__name__)
        app.extensions["qdvc"] = {}
        app.register_blueprint(regions_api.bp)
        self.assertEqual(app.test_client().get(self.url).status_code, 404)

    def test_routes_do_not_shadow_tiles(self):
        from qdvc_tileserver import public
        app = Flask(__name__)
        app.register_blueprint(public.bp)
        app.register_blueprint(regions_api.bp)
        adapter = app.url_map.bind("localhost")
        self.assertEqual(adapter.match("/20261127/3/1/2.mvt")[0], "public.versioned_tile")
        self.assertEqual(adapter.match(self.url)[0], "regions_api.status")
        self.assertEqual(adapter.match(self.url + "/estimate")[0], "regions_api.estimate")
        self.assertEqual(adapter.match(self.url + "/tiles.pmtiles")[0], "regions_api.region_file")


# ------------------------------------------------------------------ offline style bundle

class BundleTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        for font in ("Noto Sans Regular", "Noto Sans Medium", "Noto Sans Bold"):
            os.makedirs(os.path.join(self.dir, "fonts", font))
            for r in ("0-255", "256-511"):
                with open(os.path.join(self.dir, "fonts", font, r + ".pbf"), "wb") as f:
                    f.write(font.encode() + r.encode())
        os.makedirs(os.path.join(self.dir, "sprites", "v4"))
        for suffix in (".json", ".png", "@2x.json", "@2x.png"):
            with open(os.path.join(self.dir, "sprites", "v4", "light" + suffix), "wb") as f:
                f.write(suffix.encode())
        self.style = {"version": 8, "glyphs": "https://elsewhere/{fontstack}/{range}.pbf",
                      "sprite": "https://elsewhere/sprites/v4/light",
                      "sources": {"protomaps": {"type": "vector", "url": "https://ts/tiles.json"}},
                      "layers": [{"id": "a", "type": "symbol", "layout": {"text-font": ["Noto Sans Regular"]}},
                                 {"id": "b", "type": "symbol", "layout": {"text-font": [
                                     "case", ["==", 1, 1], ["literal", ["Noto Sans Medium"]], ["literal", ["Nope"]]]}}]}

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_bundle_layout_and_determinism(self):
        data = offline_bundle.build_bundle(self.style, "light", self.dir, "v4/light", "abc123")
        self.assertEqual(data, offline_bundle.build_bundle(self.style, "light", self.dir, "v4/light", "abc123"))
        zf = zipfile.ZipFile(io.BytesIO(data))
        names = set(zf.namelist())
        self.assertIn("fonts/Noto Sans Regular/0-255.pbf", names)
        self.assertIn("fonts/Noto Sans Medium/256-511.pbf", names)
        self.assertFalse(any(n.startswith("fonts/Noto Sans Bold/") for n in names))   # unused stack
        self.assertTrue({"sprites/v4/light.json", "sprites/v4/light@2x.png"} <= names)
        style = json.loads(zf.read("style.json"))
        self.assertEqual(style["glyphs"], "fonts/{fontstack}/{range}.pbf")
        self.assertEqual(style["sprite"], "sprites/v4/light")
        self.assertEqual(json.loads(zf.read("bundle.json"))["fonts"], ["Noto Sans Medium", "Noto Sans Regular"])


if __name__ == "__main__":
    unittest.main()
