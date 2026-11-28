"""Tests for changes made while reviewing the inbound offline-regions samples."""

import os
import random
import shutil
import sys
import time
import unittest
from unittest import mock

from flask import Flask

from qdvc_tileserver import region_extract as rx
from qdvc_tileserver import regions, regions_api
from qdvc_tileserver.pmtiles import zxy_to_tile_id

from test_regions import BBOX_TEXT, CacheBase


class SortedIdsTests(unittest.TestCase):
    def test_grouped_sort_matches_one_big_sort(self):
        rng = random.Random(5)
        for _ in range(30):
            z = rng.randint(0, 15)
            n = 1 << z
            x0 = rng.randrange(n)
            x1 = min(n - 1, x0 + rng.randrange(min(n, 400)))
            y0 = rng.randrange(n)
            y1 = min(n - 1, y0 + rng.randrange(min(n, 400)))
            ref = sorted(zxy_to_tile_id(z, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1))
            self.assertEqual(list(rx._sorted_zoom_ids(z, x0, x1, y0, y1)), ref, (z, x0, x1, y0, y1))

    def test_blob_table_matches_a_dict(self):
        table, ref = rx._BlobTable(), {}
        rng = random.Random(9)
        offsets = sorted(rng.sample(range(10 ** 9), 2000))
        stream = offsets[:1500] + rng.sample(offsets[:1500], 300) + offsets[1500:] + [5, 7, 11]
        for i, off in enumerate(stream):
            self.assertEqual(table.get(off), ref.get(off))
            if off not in ref:
                table.add(off, i)
                ref[off] = i
        for off in set(stream):
            self.assertEqual(table.get(off), ref[off])


class KeyReviewTests(unittest.TestCase):
    def test_latitudes_are_clamped_to_web_mercator(self):
        a = regions.RegionKey.parse("20261127", "-180,-90,180,90", 6)
        b = regions.RegionKey.parse("20261127", list(regions.WORLD_BBOX), 6)
        self.assertEqual(a, b)
        self.assertEqual(a.n, 85.05113)
        with self.assertRaisesRegex(rx.ExtractError, "beyond the map"):
            regions.RegionKey.parse("20261127", "0,86,10,89", 6)

    def test_long_dataset_names_are_accepted(self):
        name = "planet-" + "x" * 100
        key = regions.RegionKey.parse(name, "0,0,1,1", 3)
        self.assertEqual(regions.RegionKey.from_name(key.name), key)


class CacheReviewTests(CacheBase):
    def settled(self, timeout=10.0):
        """Wait until no job is queued or running (the cache's post-cut checks are then done)."""
        end = time.time() + timeout
        while time.time() < end:
            if not any(j["state"] in ("queued", "running") for j in self.cache._jobs.values()):
                return
            time.sleep(0.01)
        self.fail("region job did not finish")

    def test_estimate_does_not_touch_the_live_readers_cache(self):
        before = dict(self.active.reader._leaf_cache)
        self.cache.estimate(self.key(z=6))
        self.assertEqual(dict(self.active.reader._leaf_cache), before)

    def test_region_larger_than_the_cache_limit_fails_clearly(self):
        self.cache.max_bytes = 10
        key = self.key()
        self.cache.prepare(key)
        st = self.ready(key)
        self.assertEqual(st["state"], "failed")
        self.assertIn("larger than the cache limit", st["error"])

    def test_size_cap_applies_as_soon_as_a_cut_finishes(self):
        first = self.key()
        self.cache.prepare(first)
        self.ready(first)
        size = self.cache.entries()[0]["bytes"]
        self.now += 10                                  # the second one is more recently used
        self.cache.max_bytes = int(size * 1.5)          # room for one entry, not two
        second = self.key(bbox="0,40,20,55")
        self.cache.prepare(second)
        self.settled()
        self.assertEqual(self.cache.status(second)["state"], "ready")
        self.assertFalse(self.cache.is_ready(first))    # evicted without waiting for the janitor
        self.assertTrue(self.cache.is_ready(second))

    def test_entry_for_a_dataset_switched_during_the_cut_is_dropped(self):
        key = self.key()
        real_write = rx.write

        def write_then_switch(*args, **kwargs):
            result = real_write(*args, **kwargs)
            self.active.name = "20261128"               # admin activates another build meanwhile
            return result

        with mock.patch.object(rx, "write", write_then_switch):
            self.cache.prepare(key)
            self.settled()
        self.assertFalse(self.cache.is_ready(key))
        self.assertEqual(self.cache.entries(), [])


class ApiReviewTests(CacheBase):
    def setUp(self):
        super().setUp()
        app = Flask(__name__)
        app.extensions["qdvc"] = {"regions": self.cache}
        app.register_blueprint(regions_api.bp)
        self.client = app.test_client()
        self.url = "/20261127/regions/%s/5" % BBOX_TEXT

    def test_too_large_post_is_400_not_202(self):
        self.cache.max_tiles = 10
        r = self.client.post(self.url)
        self.assertEqual(r.status_code, 400)
        self.assertIn("too large", r.get_json()["error"])

    def test_file_removed_between_lookup_and_send_is_404(self):
        self.client.post(self.url)
        self.ready(self.cache.resolve("20261127", BBOX_TEXT, 5))
        real = self.cache.file_path

        def vanish(key, rel):
            path = real(key, rel)
            shutil.rmtree(os.path.dirname(path))        # a DELETE from another client lands here
            return path

        with mock.patch.object(self.cache, "file_path", vanish):
            r = self.client.get(self.url + "/tiles.pmtiles")
        self.assertEqual(r.status_code, 404)


class SwitchIntervalTests(unittest.TestCase):
    def test_create_app_shortens_the_gil_switch_interval(self):
        from qdvc_tileserver import app as app_module
        self.assertLessEqual(app_module.GIL_SWITCH_INTERVAL, 0.001)
        old = sys.getswitchinterval()
        try:
            from helpers import ServiceHome
            home = ServiceHome()
            self.addCleanup(home.cleanup)
            app_module.create_app(home.config())
            self.assertAlmostEqual(sys.getswitchinterval(), app_module.GIL_SWITCH_INTERVAL)
        finally:
            sys.setswitchinterval(old)


if __name__ == "__main__":
    unittest.main()
