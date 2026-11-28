import gzip
import json
import os
import re
import time
import unittest

from qdvc_tileserver.app import create_app
from qdvc_tileserver.assets import rewrite_style
from qdvc_tileserver.auth import hash_password, verify_password
from qdvc_tileserver.state import StateStore

from helpers import TEST_CLIENT_IGNORES_COOKIE_SCOPE, ServiceHome, file_hash

HTTPS = "https://tiles.lan:8450"


class AppTestCase(unittest.TestCase):
    def setUp(self):
        self.home = ServiceHome()
        self.home.add_assets()
        self.app = None
        self.make_app()

    def tearDown(self):
        self.home.cleanup()

    def make_app(self, **config):
        self.app = create_app(self.home.config(**config))
        self.app.testing = True
        self.client = self.app.test_client()
        return self.app

    def get(self, url, **kw):
        response = self.client.get(url, base_url=HTTPS, **kw)
        response.get_data()
        response.close()  # release send_file handles (gunicorn does this in production)
        return response

    def post(self, url, data=None, **kw):
        data = dict(data or {})
        data.setdefault("csrf", self.csrf())
        return self.client.post(url, data=data, base_url=HTTPS, **kw)

    def csrf(self):
        with self.client.session_transaction("/admin/", base_url=HTTPS) as sess:
            if "csrf" not in sess:
                sess["csrf"] = "test-token"
            return sess["csrf"]

    def state(self):
        return StateStore(self.home.path("state")).read()

    def set_up_admin(self):
        code = self.state()["setup_code"]
        r = self.post("/admin/setup", {"code": code.lower().replace("-", " "), "username": "admin",
                                       "password": "correct horse", "confirm": "correct horse"})
        self.assertEqual(r.status_code, 302, r.data)
        return r

    def wait_for_hash(self):
        hasher = self.app.extensions["qdvc"]["hasher"]
        for _ in range(200):
            if not hasher.busy():
                return hasher.job
            time.sleep(0.02)
        self.fail("hash job did not finish")

    def activate_build(self, name):
        path = self.home.add_inbox_build(name)
        self.post("/admin/check", {"file": name, "expected": file_hash(path)})
        job = self.wait_for_hash()
        self.assertTrue(job.matched, job.error)
        r = self.post("/admin/activate", {"file": name})
        self.assertEqual(r.status_code, 302)
        return path


class SetupAndLoginTests(AppTestCase):
    def test_everything_redirects_to_setup_until_admin_exists(self):
        self.assertIn("setup_code", self.state())
        r = self.get("/admin/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/admin/setup", r.headers["Location"])
        r = self.get("/admin/login")
        self.assertIn("/admin/setup", r.headers["Location"])

    def test_setup_rejects_wrong_code(self):
        r = self.post("/admin/setup", {"code": "AAAA-AAAA", "username": "admin",
                                       "password": "correct horse", "confirm": "correct horse"})
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"setup code is not correct", r.data)
        self.assertNotIn("admin", self.state())

    def test_setup_validates_password(self):
        code = self.state()["setup_code"]
        r = self.post("/admin/setup", {"code": code, "username": "admin", "password": "short",
                                       "confirm": "short"})
        self.assertIn(b"at least 10", r.data)

    def test_setup_creates_admin_and_signs_in(self):
        self.set_up_admin()
        state = self.state()
        self.assertNotIn("setup_code", state)
        self.assertTrue(verify_password("correct horse", state["admin"]["password_hash"]))
        r = self.get("/admin/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Now serving", r.data)
        # setup page is now closed
        self.assertIn("/admin/login", self.get("/admin/setup").headers["Location"])

    def test_csrf_required(self):
        r = self.client.post("/admin/setup", data={"code": "x"}, base_url=HTTPS)
        self.assertEqual(r.status_code, 400)

    def test_login_logout_and_throttle(self):
        self.set_up_admin()
        self.post("/admin/logout")
        self.assertEqual(self.get("/admin/").status_code, 302)
        r = self.post("/admin/login", {"username": "admin", "password": "wrong password"})
        self.assertIn(b"Wrong username or password", r.data)
        r = self.post("/admin/login", {"username": "admin", "password": "correct horse"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.get("/admin/").status_code, 200)
        self.post("/admin/logout")
        for _ in range(6):
            self.post("/admin/login", {"username": "admin", "password": "nope nope nope"})
        r = self.post("/admin/login", {"username": "admin", "password": "correct horse"})
        self.assertIn(b"Too many failed attempts", r.data)

    def test_session_cookie_flags(self):
        r = self.set_up_admin()
        cookie = r.headers.get("Set-Cookie", "")
        self.assertIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)

    def test_cli_reset_invalidates_session(self):
        from qdvc_tileserver.__main__ import main
        self.set_up_admin()
        self.assertEqual(self.get("/admin/").status_code, 200)
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--home", self.home.root, "reset-password"]), 0)
        code = re.search(r"[A-Z0-9]{4}-[A-Z0-9]{4}", out.getvalue()).group(0)
        self.assertEqual(self.state()["setup_code"], code)
        r = self.get("/admin/")
        self.assertIn("/admin/setup", r.headers["Location"])

    def test_change_password(self):
        self.set_up_admin()
        r = self.post("/admin/password", {"current": "correct horse", "new": "battery staple",
                                          "confirm": "battery staple"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.get("/admin/").status_code, 200)  # session survives own change
        self.assertTrue(verify_password("battery staple", self.state()["admin"]["password_hash"]))

    def test_admin_pages_have_security_headers(self):
        self.set_up_admin()
        r = self.get("/admin/")
        self.assertIn("default-src 'none'", r.headers["Content-Security-Policy"])
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        # no third-party resources anywhere in the page
        self.assertNotRegex(r.data.decode(), r"(src|href)=\"https?://")


class UpdateFlowTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.set_up_admin()

    def test_no_dataset_yet(self):
        self.assertEqual(self.get("/0/0/0.mvt").status_code, 503)
        self.assertEqual(self.get("/healthz").status_code, 503)

    def test_inbox_statuses(self):
        self.home.add_inbox_build("20261127.pmtiles")
        self.home.add_inbox_build("20261128.pmtiles", settled=False)
        with open(self.home.path("inbox", "notes.txt"), "w") as f:
            f.write("x")
        with open(self.home.path("inbox", "broken.pmtiles"), "wb") as f:
            f.write(b"not a pmtiles file at all" * 10)
        old = time.time() - 3600
        os.utime(self.home.path("inbox", "broken.pmtiles"), (old, old))
        with open(self.home.path("inbox", ".20261129.pmtiles.AbC123"), "w") as f:
            f.write("rsync temp")
        r = self.get("/admin/")
        page = r.data.decode()
        self.assertIn("Needs hash check", page)
        self.assertIn("Uploading", page)
        self.assertIn("Not a valid archive", page)
        self.assertIn("Ignored (not .pmtiles): notes.txt", page)
        self.assertNotIn("AbC123", page)

    def test_check_activate_switch_back_and_delete(self):
        path1 = self.activate_build("20261120.pmtiles")
        self.assertFalse(os.path.exists(path1))
        self.assertTrue(os.path.exists(self.home.path("data", "20261120.pmtiles")))
        r = self.get("/dataset")
        self.assertEqual(r.get_json()["name"], "20261120")
        self.assertEqual(self.get("/0/0/0.mvt").headers["X-QDVC-Dataset"], "20261120")

        self.activate_build("20261127.pmtiles")
        info = self.get("/dataset").get_json()
        self.assertEqual(info["name"], "20261127")
        self.assertEqual(self.state()["previous"], "20261120.pmtiles")
        tile = self.get("/0/0/0.mvt", headers={"Accept-Encoding": "identity"})
        self.assertIn(b"20261127", tile.data)

        # roll back to the previous build (already verified, already in data/)
        r = self.post("/admin/activate", {"file": "20261120.pmtiles"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.get("/dataset").get_json()["name"], "20261120")

        # the live build cannot be deleted; the other one can
        self.post("/admin/delete", {"file": "20261120.pmtiles"})
        self.assertTrue(os.path.exists(self.home.path("data", "20261120.pmtiles")))
        self.post("/admin/delete", {"file": "20261127.pmtiles"})
        self.assertFalse(os.path.exists(self.home.path("data", "20261127.pmtiles")))

    def test_restart_keeps_current_dataset(self):
        self.activate_build("20261120.pmtiles")
        self.make_app()
        self.assertEqual(self.get("/dataset").get_json()["name"], "20261120")

    def test_hash_mismatch_blocks_activation(self):
        self.home.add_inbox_build("20261127.pmtiles")
        self.post("/admin/check", {"file": "20261127.pmtiles", "expected": "ab" * 32})
        job = self.wait_for_hash()
        self.assertFalse(job.matched)
        self.assertIn(b"Hash MISMATCH", self.get("/admin/").data)
        r = self.post("/admin/activate", {"file": "20261127.pmtiles"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(os.path.exists(self.home.path("inbox", "20261127.pmtiles")))
        self.assertEqual(self.get("/healthz").status_code, 503)

    def test_hash_accepts_b3sum_line_and_rejects_garbage(self):
        path = self.home.add_inbox_build("20261127.pmtiles")
        r = self.post("/admin/check", {"file": "20261127.pmtiles", "expected": "md5:a52ab90b"},
                      follow_redirects=True)
        self.assertIn(b"That is the MD5 hash", r.data)
        line = file_hash(path).upper() + "  20261127.pmtiles"
        self.post("/admin/check", {"file": "20261127.pmtiles", "expected": line})
        self.assertTrue(self.wait_for_hash().matched)

    def test_short_hash_from_builds_page_row(self):
        path = self.home.add_inbox_build("20261128.pmtiles")
        full = file_hash(path)
        prefix = full[:8]
        row = "20261128.pmtiles\t4,5\t4.15.2\t130.27 GiB\tmd5:a52ab90b b3:" + prefix
        self.post("/admin/check", {"file": "20261128.pmtiles", "expected": row})
        job = self.wait_for_hash()
        self.assertTrue(job.matched and job.partial)
        page = self.get("/admin/").data.decode()
        self.assertIn("Hash OK", page)
        self.assertIn("Matched the first 8 of 64 characters", page)
        self.assertIn("first 8 of 64 characters match", self.get("/admin/activate?file=20261128.pmtiles").data.decode())
        self.assertEqual(self.post("/admin/activate", {"file": "20261128.pmtiles"}).status_code, 302)
        info = self.get("/dataset").get_json()
        self.assertEqual(info["name"], "20261128")
        self.assertEqual(info["blake3"], full)  # the full computed hash is recorded
        self.assertIn("short hash from the builds page", self.get("/admin/").data.decode())

    def test_wrong_short_hash_is_a_mismatch(self):
        path = self.home.add_inbox_build("20261128.pmtiles")
        wrong = "0" * 8 if not file_hash(path).startswith("0" * 8) else "1" * 8
        self.post("/admin/check", {"file": "20261128.pmtiles", "expected": "b3:" + wrong})
        self.assertFalse(self.wait_for_hash().matched)
        page = self.get("/admin/").data.decode()
        self.assertIn("Hash MISMATCH", page)
        self.assertIn("first 8 characters", page)

    def test_file_changed_after_check_needs_recheck(self):
        path = self.home.add_inbox_build("20261127.pmtiles")
        self.post("/admin/check", {"file": "20261127.pmtiles", "expected": file_hash(path)})
        self.wait_for_hash()
        self.home.add_inbox_build("20261127.pmtiles", version="4.9.9")  # replaced by new upload
        r = self.post("/admin/activate", {"file": "20261127.pmtiles"}, follow_redirects=True)
        self.assertIn(b"has not passed a hash check", r.data)

    def test_progress_page_refreshes_while_hashing(self):
        hasher = self.app.extensions["qdvc"]["hasher"]
        self.home.add_inbox_build("20261127.pmtiles")
        from qdvc_tileserver.hashing import HashJob
        hasher._job = HashJob("20261127.pmtiles", "/x", "a" * 64, total=1000, done=250)
        page = self.get("/admin/").data.decode()
        self.assertIn('http-equiv="refresh"', page)
        self.assertIn("25.0%", page)
        hasher._job = None

    def test_major_version_warning(self):
        self.activate_build("20261120.pmtiles")
        self.home.add_inbox_build("20261127.pmtiles", version="5.0.0")
        self.assertIn(b"Basemap major version differs", self.get("/admin/").data)

    def test_unreadable_file(self):
        if os.geteuid() == 0:
            self.skipTest("root can read any file")
        path = self.home.add_inbox_build("20261127.pmtiles")
        os.chmod(path, 0)
        self.assertIn(b"chmod g+r", self.get("/admin/").data)


class PublicEndpointTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.set_up_admin()
        self.activate_build("20261127.pmtiles")

    def test_tile_gzip_passthrough_and_decompression(self):
        r = self.get("/1/0/0.mvt", headers={"Accept-Encoding": "gzip, deflate"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["Content-Encoding"], "gzip")
        self.assertEqual(gzip.decompress(r.data), b"tile 1/0/0 20261127.pmtiles")
        self.assertEqual(r.headers["Content-Type"], "application/vnd.mapbox-vector-tile")
        self.assertEqual(r.headers["Vary"], "Accept-Encoding")
        r = self.get("/1/0/0.mvt", headers={"Accept-Encoding": "identity"})
        self.assertNotIn("Content-Encoding", r.headers)
        self.assertEqual(r.data, b"tile 1/0/0 20261127.pmtiles")
        self.assertEqual(self.get("/1/0/0.pbf").status_code, 200)

    def test_missing_and_out_of_range(self):
        self.assertEqual(self.get("/1/1/1.mvt").status_code, 204)  # hole: (1+1)%3 == 2
        self.assertEqual(self.get("/9/0/0.mvt").status_code, 404)  # above maxzoom
        self.assertEqual(self.get("/1/2/0.mvt").status_code, 404)  # x out of range
        self.assertEqual(self.get("/1/0/0.png").status_code, 404)  # wrong type

    def test_etag_and_cache(self):
        r = self.get("/1/0/0.mvt", headers={"Accept-Encoding": "gzip"})
        etag = r.headers["ETag"]
        self.assertIn("20261127", etag)
        self.assertEqual(r.headers["Cache-Control"], "public, max-age=3600")
        r2 = self.get("/1/0/0.mvt", headers={"Accept-Encoding": "gzip", "If-None-Match": etag})
        self.assertEqual(r2.status_code, 304)
        r3 = self.get("/1/0/0.mvt", headers={"Accept-Encoding": "identity", "If-None-Match": etag})
        self.assertEqual(r3.status_code, 200)  # different representation, different ETag

    def test_versioned_path(self):
        r = self.get("/20261127/1/0/0.mvt")
        self.assertEqual(r.status_code, 200)
        self.assertIn("immutable", r.headers["Cache-Control"])
        self.assertEqual(self.get("/20261120/1/0/0.mvt").status_code, 404)

    @unittest.skipIf(TEST_CLIENT_IGNORES_COOKIE_SCOPE, "this Werkzeug test client ignores cookie Path")
    def test_tile_responses_never_touch_the_admin_session(self):
        # The admin is signed in in this test client, yet tiles must not set or vary on cookies.
        r = self.get("/1/0/0.mvt", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Set-Cookie", r.headers)
        self.assertEqual(r.headers["Vary"], "Accept-Encoding")
        self.assertIn("Path=/admin", self.post("/admin/logout").headers.get("Set-Cookie", "Path=/admin"))

    def test_cors_and_dataset_header(self):
        r = self.get("/1/0/0.mvt")
        self.assertEqual(r.headers["Access-Control-Allow-Origin"], "*")
        self.assertIn("X-QDVC-Dataset", r.headers["Access-Control-Expose-Headers"])
        self.assertEqual(r.headers["X-QDVC-Dataset"], "20261127")
        r = self.client.options("/1/0/0.mvt", base_url=HTTPS,
                                headers={"Origin": "https://app.lan", "Access-Control-Request-Method": "GET",
                                         "Access-Control-Request-Headers": "if-none-match"})
        self.assertEqual(r.headers["Access-Control-Allow-Headers"], "*")
        # admin pages never get CORS headers
        self.assertNotIn("Access-Control-Allow-Origin", self.get("/admin/").headers)

    def test_dataset_and_tilejson(self):
        info = self.get("/dataset").get_json()
        self.assertEqual(info["basemap_version"], "4.2.0")
        self.assertEqual(info["osm_replication_time"], "2026-11-27T05:00:00Z")
        self.assertEqual(info["tiles_url"], HTTPS + "/{z}/{x}/{y}.mvt")
        self.assertEqual(len(info["blake3"]), 64)
        tj = self.get("/tiles.json").get_json()
        self.assertEqual(tj["tilejson"], "3.0.0")
        self.assertEqual(tj["tiles"], [HTTPS + "/20261127/{z}/{x}/{y}.mvt"])
        self.assertEqual(tj["maxzoom"], 3)
        self.assertEqual(tj["vector_layers"][0]["id"], "water")
        self.assertEqual(self.get("/metadata").get_json()["version"], "4.2.0")
        self.assertEqual(self.get("/healthz").get_json()["dataset"], "20261127")

    def test_public_url_override(self):
        self.make_app(public_url="https://maps.example.lan:8450")
        self.assertEqual(self.get("/dataset").get_json()["tilejson_url"],
                         "https://maps.example.lan:8450/tiles.json")

    def test_fonts(self):
        r = self.get("/fonts/Noto%20Sans%20Regular/0-255.pbf")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, b"\x0a\x05glyph")
        r = self.get("/fonts/Missing%20Font,Noto%20Sans%20Regular/0-255.pbf")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.get("/fonts/Noto%20Sans%20Regular/256-511.pbf").status_code, 404)
        self.assertEqual(self.get("/fonts/..%2F..%2Fstate/0-255.pbf").status_code, 404)

    def test_sprites(self):
        self.assertEqual(self.get("/sprites/v4/light.json").status_code, 200)
        self.assertEqual(self.get("/sprites/v4/light@2x.png").headers["Content-Type"], "image/png")
        self.assertEqual(self.get("/sprites/v4/../../state/state.json").status_code, 404)
        self.assertEqual(self.get("/sprites/v4/dark.json").status_code, 404)

    def test_styles_rewritten_to_this_server(self):
        listing = self.get("/styles/").get_json()
        self.assertEqual(listing["styles"][0]["url"], HTTPS + "/styles/light.json")
        style = self.get("/styles/light.json").get_json()
        self.assertEqual(style["glyphs"], HTTPS + "/fonts/{fontstack}/{range}.pbf")
        self.assertEqual(style["sprite"], HTTPS + "/sprites/v4/light")
        self.assertEqual(style["sources"]["protomaps"], {"type": "vector", "url": HTTPS + "/tiles.json",
                                                         "attribution": "Protomaps"})
        self.assertNotIn("protomaps.github.io", json.dumps(style))

    def test_certificate_endpoint(self):
        self.assertEqual(self.get("/certificate.pem").status_code, 404)
        with open(self.home.path("tls", "cert.pem"), "w") as f:
            f.write("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
        r = self.get("/certificate.pem")
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers["Content-Disposition"])

    def test_landing_page(self):
        r = self.get("/")
        self.assertIn(b"20261127", r.data)


class UnitTests(unittest.TestCase):
    def test_password_hash_roundtrip(self):
        stored = hash_password("pässwörd long", iterations=1000)
        self.assertTrue(verify_password("pässwörd long", stored))
        self.assertFalse(verify_password("password long", stored))
        self.assertFalse(verify_password("x", "garbage"))

    def test_rewrite_style_sprite_list(self):
        style = {"sprite": [{"id": "default", "url": "https://x/sprites/v4/dark"}], "sources": {}}
        out = rewrite_style(style, "https://h")
        self.assertEqual(out["sprite"][0]["url"], "https://h/sprites/v4/dark")
        self.assertEqual(style["sprite"][0]["url"], "https://x/sprites/v4/dark")  # input unchanged


if __name__ == "__main__":
    unittest.main()
