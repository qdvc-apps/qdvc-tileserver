import io
import json
import os
import unittest
import zipfile

from qdvc_tileserver import asset_upload

from test_app import HTTPS, AppTestCase

COMMIT = "028c18f713baecad011301ff7a69acc39bcc2ae7"


def github_zip(fonts=("Noto Sans Regular", "Noto Sans Medium"), extra=None, comment=COMMIT, top="basemaps-assets-main/"):
    """A ZIP laid out like GitHub's 'Download ZIP' of protomaps/basemaps-assets."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(top, "")
        z.writestr(top + "README.md", "readme")
        z.writestr(top + "scripts/create_fonts.sh", "#!/bin/sh\necho hi\n")
        z.writestr(top + "fonts/OFL.txt", "licence")
        for font in fonts:
            for rng in ("0-255", "256-511"):
                z.writestr("%sfonts/%s/%s.pbf" % (top, font, rng), b"\x0a\x03" + font.encode())
        for flavour in ("light", "dark"):
            for suffix in ("", "@2x"):
                z.writestr("%ssprites/v4/%s%s.json" % (top, flavour, suffix), "{}")
                z.writestr("%ssprites/v4/%s%s.png" % (top, flavour, suffix), b"\x89PNG")
        for name, data in (extra or {}).items():
            z.writestr(name, data)
        if comment is not None:
            z.comment = comment.encode()
    buf.seek(0)
    return buf


def style_json(sprite="https://protomaps.github.io/basemaps-assets/sprites/v4/dark"):
    return json.dumps({"version": 8, "sprite": sprite,
                       "glyphs": "https://protomaps.github.io/basemaps-assets/fonts/{fontstack}/{range}.pbf",
                       "sources": {"protomaps": {"type": "vector", "url": "https://build-tiles.protomaps.dev/null.json"}},
                       "layers": [{"id": "bg", "type": "background"}]}).encode()


class AssetUploadTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.set_up_admin()

    def upload_zip(self, buf, filename="basemaps-assets-main.zip"):
        return self.post("/admin/assets/upload", {"zipfile": (buf, filename)},
                         content_type="multipart/form-data", follow_redirects=True)

    def upload_style(self, data, filename, name=""):
        return self.post("/admin/styles/upload", {"style": (io.BytesIO(data), filename), "name": name},
                         content_type="multipart/form-data", follow_redirects=True)

    def test_github_zip_installs_fonts_and_sprites(self):
        r = self.upload_zip(github_zip())
        self.assertIn(b"Installed 2 fonts and 2 sprite sets", r.data)
        self.assertIn(b"commit 028c18f", r.data)
        self.assertTrue(os.path.isfile(self.home.path("assets", "fonts", "Noto Sans Medium", "256-511.pbf")))
        self.assertTrue(os.path.isfile(self.home.path("assets", "fonts", "OFL.txt")))
        self.assertTrue(os.path.isfile(self.home.path("assets", "sprites", "v4", "dark@2x.png")))
        self.assertFalse(os.path.exists(self.home.path("assets", "scripts")))
        self.assertFalse(os.path.exists(self.home.path("assets", "README.md")))
        self.assertEqual(self.state()["assets"]["commit"], COMMIT)
        self.assertEqual(self.get("/fonts/Noto%20Sans%20Medium/0-255.pbf").status_code, 200)
        self.assertEqual(self.get("/sprites/v4/dark.json").status_code, 200)
        leftovers = [n for n in os.listdir(self.home.path("assets")) if n.startswith(".")]
        self.assertEqual(leftovers, [])

    def test_upload_replaces_previous_assets(self):
        self.upload_zip(github_zip(fonts=("Old Font",)))
        self.assertTrue(os.path.isdir(self.home.path("assets", "fonts", "Old Font")))
        self.upload_zip(github_zip(fonts=("New Font",)))
        self.assertFalse(os.path.exists(self.home.path("assets", "fonts", "Old Font")))
        self.assertTrue(os.path.isdir(self.home.path("assets", "fonts", "New Font")))
        self.assertTrue(os.path.isfile(self.home.path("assets", "styles", "light.json")))  # styles untouched

    def test_hostile_entries_are_ignored(self):
        extra = {
            "../../escape.txt": "x",
            "/etc/qdvc-evil": "x",
            "basemaps-assets-main/fonts/../../../outside/0-255.pbf": "x",
            "basemaps-assets-main/fonts/Comma,Font/0-255.pbf": "x",
            "basemaps-assets-main/sprites/v4/../../evil.json": "x",
            "basemaps-assets-main/sprites/v4/sub/dir.png": "x",
        }
        r = self.upload_zip(github_zip(extra=extra))
        self.assertIn(b"Installed 2 fonts", r.data)
        root = os.path.dirname(self.home.root)
        self.assertFalse(os.path.exists(os.path.join(root, "escape.txt")))
        self.assertFalse(os.path.exists("/etc/qdvc-evil"))
        self.assertFalse(os.path.exists(self.home.path("outside")))
        self.assertFalse(os.path.exists(self.home.path("assets", "fonts", "Comma,Font")))
        for dirpath, _, files in os.walk(self.home.path("assets")):
            for f in files:
                self.assertNotIn(f, ("escape.txt", "evil.json", "dir.png"))

    def test_rejects_wrong_uploads(self):
        r = self.upload_zip(io.BytesIO(b"this is not a zip"), "assets.zip")
        self.assertIn(b"not a ZIP archive", r.data)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("something-else/readme.txt", "hi")
        buf.seek(0)
        r = self.upload_zip(buf)
        self.assertIn(b"No fonts/ and sprites/ folders found", r.data)
        r = self.post("/admin/assets/upload", {}, follow_redirects=True)
        self.assertIn(b"Choose the basemaps-assets ZIP", r.data)

    def test_size_caps(self):
        original = asset_upload.MAX_MEMBER_BYTES
        asset_upload.MAX_MEMBER_BYTES = 10
        try:
            r = self.upload_zip(github_zip())
        finally:
            asset_upload.MAX_MEMBER_BYTES = original
        self.assertIn(b"unexpectedly large", r.data)
        self.assertFalse(os.path.exists(self.home.path("assets", "fonts", "Noto Sans Medium")))

    def test_zip_without_commit_comment(self):
        r = self.upload_zip(github_zip(comment=None, top=""))  # also: no top folder
        self.assertIn(b"Installed 2 fonts and 2 sprite sets (", r.data)
        self.assertIsNone(self.state()["assets"]["commit"])

    def test_style_upload_naming_and_removal(self):
        r = self.upload_style(style_json(), "my-style.json", "night")
        self.assertIn(b"Style night installed", r.data)
        self.upload_style(style_json(), "white.json")                 # name from file name
        self.upload_style(style_json(), "style.json")                 # npm-style default name: use sprite flavour
        r = self.upload_style(style_json(sprite="https://x/sprites/v4/grayscale"), "style (1).json", "")
        self.assertIn(b"Style grayscale installed", r.data)              # browser-renamed duplicate download
        for name in ("night", "white", "dark", "grayscale"):
            self.assertTrue(os.path.isfile(self.home.path("assets", "styles", name + ".json")), name)
        served = self.get("/styles/dark.json").get_json()
        self.assertEqual(served["sources"]["protomaps"]["url"], HTTPS + "/tiles.json")
        self.assertEqual(served["sprite"], HTTPS + "/sprites/v4/dark")
        self.post("/admin/styles/remove", {"name": "night"})
        self.assertFalse(os.path.exists(self.home.path("assets", "styles", "night.json")))

    def test_style_upload_rejections(self):
        self.assertIn(b"not valid JSON", self.upload_style(b"{nope", "x.json").data)
        self.assertIn(b"not a MapLibre style", self.upload_style(b'{"version": 7}', "x.json").data)
        self.assertIn(b"only letters, digits", self.upload_style(style_json(), "x.json", "bad name!").data)
        self.assertIn(b"Give the style a name",
                      self.upload_style(style_json(sprite="https://x/y.png"), "style.json").data)

    def test_big_posts_rejected_except_uploads(self):
        r = self.post("/admin/check", {"file": "x.pmtiles", "expected": "a" * 300_000})
        self.assertEqual(r.status_code, 413)

    def test_dashboard_shows_assets_and_hash_hint(self):
        self.upload_zip(github_zip())
        page = self.get("/admin/").data.decode()
        self.assertIn("basemaps-assets commit <code>028c18f</code>", page)
        self.assertIn("Replace fonts and sprites", page)
        self.home.add_inbox_build("20261128.pmtiles")
        page = self.get("/admin/").data.decode()
        self.assertIn("choose <strong>Inspect</strong>", page)


if __name__ == "__main__":
    unittest.main()
