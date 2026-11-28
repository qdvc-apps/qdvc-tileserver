"""End-to-end tests for the wiring in wiring.patch. Intended location: tests/test_regions_wiring.py.

Runs the real create_app() with the existing test harness (ServiceHome, admin setup,
hash check and activation), so it covers config, blueprints, the admin card and
"Clear cache", expiry on dataset switch, and the style bundle route.
"""

import io
import json
import os
import time
import zipfile

from test_app import AppTestCase



class RegionWiringTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.set_up_admin()
        self.activate_build("20261127.pmtiles")
        self.base = "/20261127/regions/-10,35,30,60/3"

    def cache(self):
        return self.app.extensions["qdvc"]["regions"]

    def wait_ready(self):
        for _ in range(250):
            body = json.loads(self.get(self.base).data)
            if body["state"] in ("ready", "failed"):
                return body
            time.sleep(0.02)
        self.fail("region not prepared")

    def test_cache_lives_under_xdg_cache_home(self):
        self.assertEqual(self.cache().root,
                         os.path.join(self.home.path("cache"), "qdvc-tileserver", "regions", "w1"))

    def test_prepare_download_confirm_through_the_real_app(self):
        r = self.client.post(self.base, base_url="https://tiles.lan:8450")
        self.assertIn(r.status_code, (200, 202))
        self.assertEqual(r.headers.get("X-QDVC-Dataset"), "20261127")   # public blueprint headers
        self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), "*")
        self.assertEqual(self.wait_ready()["state"], "ready")
        f = self.get(self.base + "/tiles.pmtiles", headers={"Range": "bytes=0-6"})
        self.assertEqual((f.status_code, f.data), (206, b"PMTiles"))
        self.assertEqual(self.get("/20261127/3/1/2.mvt").status_code, 200)   # tiles unaffected
        r = self.client.delete(self.base, base_url="https://tiles.lan:8450")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(json.loads(self.get(self.base).data)["state"], "absent")

    def test_admin_card_and_clear(self):
        self.client.post(self.base, base_url="https://tiles.lan:8450")
        self.wait_ready()
        page = self.get("/admin/").data.decode()
        self.assertIn("Offline regions (cache)", page)
        self.assertIn("-10.00000,35.00000,30.00000,60.00000", page)
        r = self.post("/admin/regions/clear", {})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(len(self.cache().entries()), 1)                 # not confirmed: kept
        r = self.post("/admin/regions/clear", {"confirm": "yes"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.cache().entries(), [])
        self.assertIn("Nothing cached.", self.get("/admin/").data.decode())

    def test_activating_another_dataset_expires_old_entries(self):
        self.client.post(self.base, base_url="https://tiles.lan:8450")
        self.wait_ready()
        self.activate_build("20261204.pmtiles")
        self.assertEqual(self.cache().entries(), [])
        self.assertEqual(self.get(self.base).status_code, 404)           # old dataset no longer live

    def test_style_bundle_route(self):
        styles = self.home.path("assets", "styles")
        os.makedirs(styles, exist_ok=True)
        with open(os.path.join(styles, "light.json"), "w") as f:
            json.dump({"version": 8, "sprite": "https://example.invalid/sprites/v4/light",
                       "glyphs": "https://example.invalid/{fontstack}/{range}.pbf",
                       "sources": {"p": {"type": "vector", "url": "https://example.invalid/t.json"}},
                       "layers": [{"id": "l", "type": "symbol",
                                   "layout": {"text-font": ["Noto Sans Regular"]}}]}, f)
        r = self.get("/styles/light/offline.zip")
        self.assertEqual(r.status_code, 200)
        zf = zipfile.ZipFile(io.BytesIO(r.data))
        style = json.loads(zf.read("style.json"))
        self.assertEqual(style["glyphs"], "fonts/{fontstack}/{range}.pbf")
        self.assertEqual(style["sources"]["p"]["url"], "https://tiles.lan:8450/tiles.json")
        self.assertTrue(any(n.startswith("fonts/Noto Sans Regular/") for n in zf.namelist()))
        again = self.get("/styles/light/offline.zip", headers={"If-None-Match": r.headers["ETag"]})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(self.get("/styles/nope/offline.zip").status_code, 404)

    def test_switched_off_in_config(self):
        with open(self.home.path("config", "config.ini"), "w") as f:
            f.write("[regions]\nenabled = false\n")
        from qdvc_tileserver.app import create_app
        from qdvc_tileserver.config import load_config
        app = create_app(load_config(self.home.root))
        self.assertNotIn("regions", app.extensions["qdvc"])
