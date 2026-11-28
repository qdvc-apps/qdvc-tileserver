"""Application factory. Run under gunicorn with ONE worker process and several threads:

    python3 -m gunicorn --workers 1 --worker-class gthread --threads 16 \
        --bind 0.0.0.0:8450 --certfile .../cert.pem --keyfile .../key.pem \
        'qdvc_tileserver.app:create_app()'

One process is required: the live dataset, the hash job and the login
throttle live in memory, which is what makes dataset switches instant.
"""

from __future__ import annotations

import logging
import secrets
import sys
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from flask import Flask, request

from . import admin, assets, public
from .config import Config, load_config
from .datasets import DatasetManager
from .hashing import Hasher
from .state import StateStore

PUBLIC_BLUEPRINTS = {"public", "assets"}
HTML_SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; img-src 'self'; "
                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def _setup_logging() -> None:
    logger = logging.getLogger("qdvc_tileserver")
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False


def _secret_key(store: StateStore) -> str:
    def apply(state: Dict[str, Any]) -> str:
        if not state.get("secret_key"):
            state["secret_key"] = secrets.token_hex(32)
        return state["secret_key"]

    return store.update(apply)


def create_app(config: Optional[Config] = None) -> Flask:
    _setup_logging()
    config = config or load_config()
    store = StateStore(config.state_dir)
    hasher = Hasher(config.b3sum)
    manager = DatasetManager(config, store, hasher)
    manager.load_from_state()

    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=_secret_key(store),
        SESSION_COOKIE_NAME="qdvc_tileserver_session",
        # Scope the cookie to /admin. Flask refreshes a permanent session on EVERY request
        # that carries the cookie (Set-Cookie + "Vary: Cookie"), which would otherwise hit
        # every tile request from the admin's browser and spoil tile caching.
        SESSION_COOKIE_PATH="/admin",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        # Largest accepted request: the map-assets ZIP upload (~7 MB today). Other admin
        # forms are limited to 256 KB in admin._guard (Flask 2.0 has no per-route limit).
        MAX_CONTENT_LENGTH=64 * 1024 * 1024,
    )
    app.extensions["qdvc"] = {"config": config, "store": store, "hasher": hasher,
                              "datasets": manager}

    app.register_blueprint(public.bp)
    app.register_blueprint(assets.bp)
    admin.init_app(app)

    app.add_template_filter(_filesize, "filesize")
    app.add_template_filter(_localtime, "localtime")
    app.add_template_filter(_duration, "duration")

    @app.after_request
    def _headers(response):
        if request.blueprint in PUBLIC_BLUEPRINTS:
            if config.cors_allow_origin:
                response.headers["Access-Control-Allow-Origin"] = config.cors_allow_origin
                response.headers["Access-Control-Expose-Headers"] = "ETag, X-QDVC-Dataset"
                if request.method == "OPTIONS":
                    response.headers["Access-Control-Allow-Methods"] = "GET, HEAD, OPTIONS"
                    response.headers["Access-Control-Allow-Headers"] = "*"
                    response.headers["Access-Control-Max-Age"] = "86400"
            active = manager.active
            if active is not None and request.blueprint == "public":
                response.headers["X-QDVC-Dataset"] = active.name
        if response.mimetype == "text/html":
            for key, value in HTML_SECURITY_HEADERS.items():
                response.headers.setdefault(key, value)
        return response

    return app


def _filesize(num: Any) -> str:
    try:
        value = float(num)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return ("%d %s" if unit == "B" else "%.1f %s") % (value, unit)
        value /= 1000.0
    return "?"


def _localtime(value: Any) -> str:
    if value in (None, ""):
        return "—"
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(value).astimezone()
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone()
    except (ValueError, OSError, OverflowError):
        return str(value)
    return dt.strftime("%Y-%m-%d %H:%M %Z").strip()


def _duration(seconds: Any) -> str:
    if seconds is None:
        return "estimating…"
    seconds = int(seconds)
    if seconds < 60:
        return "%d s" % seconds
    if seconds < 3600:
        return "%d min %d s" % (seconds // 60, seconds % 60)
    return "%d h %d min" % (seconds // 3600, (seconds % 3600) // 60)
