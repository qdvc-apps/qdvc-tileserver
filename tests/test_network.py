"""Bind selection, certificate names and the Avahi service file."""

import os
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from qdvc_tileserver import certinfo
from qdvc_tileserver.gunicorn_conf import choose_binds

from helpers import TEST_CLIENT_IGNORES_COOKIE_SCOPE
from test_app import AppTestCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OPENSSL = shutil.which("openssl")


def make_cert(directory, san, days=825):
    cert, key = os.path.join(directory, "cert.pem"), os.path.join(directory, "key.pem")
    cmd = [OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-days", str(days), "-nodes",
           "-keyout", key, "-out", cert, "-subj", "/CN=test"]
    if san:
        cmd += ["-addext", "subjectAltName=" + san]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return cert


@unittest.skipIf(OPENSSL is None, "openssl not installed")
class TlsShimTests(unittest.TestCase):
    """gunicorn 20.1 calls ssl.wrap_socket(), removed in Python 3.12; gunicorn_conf restores it."""

    def test_wrap_socket_available_and_handshakes(self):
        import socket
        import ssl
        import threading
        import qdvc_tileserver.gunicorn_conf  # noqa: F401 (installs the shim if needed)
        self.assertTrue(hasattr(ssl, "wrap_socket"))
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        cert = make_cert(directory, "DNS:localhost")
        key = os.path.join(directory, "key.pem")
        server_raw, client_raw = socket.socketpair()
        result = {}

        def serve():
            # exactly how gunicorn 20.1's gthread worker calls it
            conn = ssl.wrap_socket(server_raw, server_side=True, keyfile=key, certfile=cert,
                                   cert_reqs=ssl.CERT_NONE, ca_certs=None,
                                   suppress_ragged_eofs=True, do_handshake_on_connect=True,
                                   ciphers=None)
            result["data"] = conn.recv(5)
            conn.sendall(b"pong!")
            conn.close()

        thread = threading.Thread(target=serve)
        thread.start()
        client_ctx = ssl.create_default_context(cafile=cert)
        with client_ctx.wrap_socket(client_raw, server_hostname="localhost") as client:
            client.sendall(b"ping!")
            self.assertEqual(client.recv(5), b"pong!")
        thread.join(5)
        self.assertEqual(result["data"], b"ping!")


class BindTests(unittest.TestCase):
    def test_choices(self):
        self.assertEqual(choose_binds(8450, None), ["0.0.0.0:8450"])
        self.assertEqual(choose_binds(8450, "dual"), ["[::]:8450"])
        self.assertEqual(choose_binds(8450, "v6only"), ["0.0.0.0:8450", "[::]:8450"])
        self.assertEqual(choose_binds(8450, "dual", " 10.0.0.5:8450 , [fd00::5]:8450 "),
                         ["10.0.0.5:8450", "[fd00::5]:8450"])
        self.assertEqual(choose_binds(8450, "dual", "  "), ["[::]:8450"])


@unittest.skipIf(OPENSSL is None, "openssl not installed")
class CertInfoTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_names_and_expiry(self):
        path = make_cert(self.dir, "DNS:tileserver.local,DNS:tileserver,IP:192.168.1.50,IP:fd12:3456::1")
        info = certinfo.load(path)
        self.assertEqual(info.dns_names, ["tileserver.local", "tileserver"])
        self.assertEqual(info.ip_addresses, ["192.168.1.50", "fd12:3456::1"])
        self.assertTrue(820 <= info.days_left <= 825)
        out = subprocess.run([OPENSSL, "x509", "-in", path, "-noout", "-fingerprint", "-sha256"],
                             capture_output=True, text=True).stdout
        self.assertIn(info.sha256, out)
        for host in ("tileserver.local", "TILESERVER.LOCAL.", "tileserver", "192.168.1.50",
                     "[fd12:3456::1]", "::ffff:192.168.1.50"):
            self.assertTrue(info.covers(host), host)
        for host in ("other.local", "192.168.1.51", "server.local"):
            self.assertFalse(info.covers(host), host)

    def test_wildcard_and_no_san(self):
        info = certinfo.load(make_cert(self.dir, "DNS:*.lan"))
        self.assertTrue(info.covers("maps.lan"))
        self.assertFalse(info.covers("a.b.lan"))
        self.assertFalse(info.covers("lan"))
        os.remove(os.path.join(self.dir, "cert.pem"))
        info = certinfo.load(make_cert(self.dir, None))
        self.assertEqual(info.names, [])
        self.assertFalse(info.covers("test"))

    def test_generalized_time(self):
        info = certinfo.load(make_cert(self.dir, "DNS:x", days=20000))  # beyond 2049
        self.assertGreater(info.not_after, datetime(2049, 12, 31, tzinfo=timezone.utc))

    def test_garbage(self):
        path = os.path.join(self.dir, "bad.pem")
        with open(path, "w") as f:
            f.write("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n")
        self.assertIsNone(certinfo.load(path))
        self.assertIsNone(certinfo.load(os.path.join(self.dir, "missing.pem")))

    def test_san_entry(self):
        self.assertEqual(certinfo.san_entry("TileServer.local."), "DNS:tileserver.local")
        self.assertEqual(certinfo.san_entry("192.168.1.50"), "IP:192.168.1.50")
        self.assertEqual(certinfo.san_entry("[fd00::1]"), "IP:fd00::1")

    def test_split_host(self):
        self.assertEqual(certinfo.split_host("tileserver.local:8450"), "tileserver.local")
        self.assertEqual(certinfo.split_host("[fd00::1]:8450"), "[fd00::1]")
        self.assertEqual(certinfo.split_host("fd00::1"), "fd00::1")
        self.assertEqual(certinfo.split_host("tileserver.local"), "tileserver.local")


@unittest.skipIf(OPENSSL is None, "openssl not installed")
class DashboardCertificateTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.set_up_admin()
        make_cert(self.home.path("tls"), "DNS:tiles.lan,IP:192.168.1.50")

    def test_no_warning_for_covered_host(self):
        page = self.get("/admin/").data.decode()
        self.assertIn("<code>tiles.lan</code>", page)
        self.assertIn("<code>192.168.1.50</code>", page)
        self.assertNotIn("does not include that name", page)

    @unittest.skipIf(TEST_CLIENT_IGNORES_COOKIE_SCOPE, "this Werkzeug test client ignores cookie Domain")
    def test_warning_for_uncovered_local_name(self):
        r = self.client.get("/admin/", base_url="https://tileserver.local:8450")
        # session cookie was issued for tiles.lan, so this lands on the login page;
        # sign in under the .local name first
        self.assertEqual(r.status_code, 302)
        csrf = "local-token"
        with self.client.session_transaction("/admin/", base_url="https://tileserver.local:8450") as s:
            s["csrf"] = csrf
        self.client.post("/admin/login", base_url="https://tileserver.local:8450",
                         data={"csrf": csrf, "username": "admin", "password": "correct horse"})
        page = self.client.get("/admin/", base_url="https://tileserver.local:8450").data.decode()
        self.assertIn("You opened this page as <strong>tileserver.local</strong>", page)
        self.assertIn("<code>DNS:tileserver.local</code> added", page)
        self.assertNotIn("IP:tileserver.local", page)


class AvahiServiceFileTests(unittest.TestCase):
    def test_well_formed_and_matches_port(self):
        tree = ET.parse(os.path.join(ROOT, "deploy", "avahi", "qdvc-tileserver.service"))
        services = tree.getroot().findall("service")
        self.assertEqual({s.findtext("type") for s in services}, {"_https._tcp", "_qdvc-tiles._tcp"})
        self.assertEqual({s.findtext("port") for s in services}, {"8450"})
        # DNS-SD service names are limited to 15 characters
        for s in services:
            self.assertLessEqual(len(s.findtext("type").split(".")[0].lstrip("_")), 15)


if __name__ == "__main__":
    unittest.main()
