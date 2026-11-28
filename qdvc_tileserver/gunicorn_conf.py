"""gunicorn settings, loaded with:  python3 -m gunicorn --config python:qdvc_tileserver.gunicorn_conf

Binding is chosen at start-up so .local names work over IPv6 as well as IPv4
(Avahi publishes both), without breaking hosts where IPv6 is disabled:

- IPv6 unavailable                -> 0.0.0.0:PORT          (IPv4 only)
- IPv6 dual-stack (Linux default) -> [::]:PORT             (accepts IPv4 too)
- net.ipv6.bindv6only = 1         -> 0.0.0.0:PORT and [::]:PORT

gunicorn does not set IPV6_V6ONLY itself, so with the Linux default a [::]
socket also takes IPv4, and binding 0.0.0.0 as well would fail with
"address already in use".

Override with QDVC_TILESERVER_BIND (comma-separated gunicorn bind strings),
e.g. via `sudo systemctl edit qdvc-tileserver`.
"""

import functools
import os
import socket
import ssl

# --- Safety net for unpatched gunicorn 20.1 on Python >= 3.12 -----------------
# gunicorn 20.1.0 calls ssl.wrap_socket(), which Python 3.12 removed, so every
# HTTPS connection fails. Ubuntu 24.04's original python3-gunicorn (20.1.0-6)
# has this bug; the fix (20.1.0-6ubuntu0.1) only arrived as an update, which an
# off-grid server installed from release media may never get (LP: #2147117).
# Recreate the old function on top of SSLContext only when it is missing.
# gunicorn 21+ uses SSLContext directly and never calls this.
if not hasattr(ssl, "wrap_socket"):

    @functools.lru_cache(maxsize=4)
    def _server_context(certfile, keyfile, cert_reqs, ca_certs, ciphers):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.verify_mode = cert_reqs
        if ca_certs:
            context.load_verify_locations(ca_certs)
        context.load_cert_chain(certfile, keyfile)
        if ciphers:
            context.set_ciphers(ciphers)
        return context

    def _wrap_socket_compat(sock, keyfile=None, certfile=None, server_side=False,
                            cert_reqs=ssl.CERT_NONE, ssl_version=None, ca_certs=None,
                            do_handshake_on_connect=True, suppress_ragged_eofs=True,
                            ciphers=None):
        if not server_side:
            raise NotImplementedError("compat shim only supports server sockets")
        context = _server_context(certfile, keyfile, cert_reqs, ca_certs, ciphers)
        return context.wrap_socket(sock, server_side=True,
                                   do_handshake_on_connect=do_handshake_on_connect,
                                   suppress_ragged_eofs=suppress_ragged_eofs)

    ssl.wrap_socket = _wrap_socket_compat

PORT = int(os.environ.get("QDVC_TILESERVER_PORT", "8450"))
HOME = os.environ.get("QDVC_TILESERVER_HOME", "/home/qdvc-tileserver")


def ipv6_mode():
    """Return None (no IPv6), 'dual' (IPv6 socket also accepts IPv4) or 'v6only'."""
    if not socket.has_ipv6:
        return None
    try:
        probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    except OSError:
        return None
    try:
        probe.bind(("::", 0))
        v6only = probe.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY)
    except OSError:
        return None
    finally:
        probe.close()
    return "v6only" if v6only else "dual"


def choose_binds(port, mode, override=None):
    if override and override.strip():
        return [b.strip() for b in override.split(",") if b.strip()]
    if mode == "dual":
        return ["[::]:%d" % port]
    if mode == "v6only":
        return ["0.0.0.0:%d" % port, "[::]:%d" % port]
    return ["0.0.0.0:%d" % port]


bind = choose_binds(PORT, ipv6_mode(), os.environ.get("QDVC_TILESERVER_BIND"))

# ONE worker process is required: the live dataset, the hash job and the login
# throttle are held in memory. Threads provide the concurrency.
workers = 1
worker_class = "gthread"
threads = 16

certfile = os.path.join(HOME, "tls", "cert.pem")
keyfile = os.path.join(HOME, "tls", "key.pem")

graceful_timeout = 10
errorlog = "-"
accesslog = None  # one line per tile would flood the journal
