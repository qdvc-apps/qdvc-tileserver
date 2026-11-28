"""Single-admin web UI: first-run setup, login, hash checks, switching datasets."""

from __future__ import annotations

import logging
import os
import secrets
from typing import Any, Dict, Optional

from flask import (Blueprint, abort, current_app, flash, g, redirect, render_template,
                   request, session, url_for)

from . import __version__, asset_upload, certinfo, region_admin
from .assets import available_fonts, available_sprites, available_styles
from .auth import (LoginThrottle, credential_fingerprint, hash_password, new_setup_code,
                   setup_code_matches, validate_new_credentials, verify_password)
from .datasets import DatasetError, dataset_name, major_version, now_iso
from .pmtiles import TILE_EXTENSIONS
from .web_common import base_url, config, datasets, hasher, store

log = logging.getLogger("qdvc_tileserver")

bp = Blueprint("admin", __name__, url_prefix="/admin")
_OPEN_ENDPOINTS = {"admin.login", "admin.setup"}
_UPLOAD_ENDPOINTS = {"admin.upload_assets", "admin.upload_style"}
FORM_LIMIT = 256 * 1024  # every admin form except the uploads is tiny


def ensure_setup_code(announce: bool = True) -> Optional[str]:
    """Create a one-time setup code if no admin exists. Returns the code (or None)."""

    def apply(state: Dict[str, Any]) -> Optional[str]:
        if state.get("admin"):
            state.pop("setup_code", None)
            return None
        if not state.get("setup_code"):
            state["setup_code"] = new_setup_code()
        return state["setup_code"]

    code = store().update(apply)
    if code and announce:
        log.warning("No admin account yet. Open https://<server>:8450/admin/setup and enter "
                    "the one-time setup code: %s", code)
    return code


def _throttle() -> LoginThrottle:
    return current_app.extensions["qdvc"]["throttle"]


def _signed_in(state: Dict[str, Any]) -> bool:
    admin = state.get("admin")
    return bool(admin and session.get("user") == admin.get("username")
                and session.get("cred") == credential_fingerprint(admin.get("password_hash", "")))


def _csrf_token() -> str:
    token = session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf"] = token
    return token


@bp.app_context_processor
def _inject():
    return {"csrf_token": _csrf_token, "app_version": __version__}


@bp.before_request
def _guard():
    if (request.method == "POST" and request.endpoint not in _UPLOAD_ENDPOINTS
            and (request.content_length or 0) > FORM_LIMIT):
        abort(413)
    g.state = store().read()
    if request.method == "POST":
        sent = request.form.get("csrf", "")
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            abort(400, "Form expired. Go back, reload the page and try again.")
    if not g.state.get("admin"):
        if request.endpoint != "admin.setup":
            return redirect(url_for("admin.setup"))
        return None
    if request.endpoint in _OPEN_ENDPOINTS:
        return None
    if not _signed_in(g.state):
        return redirect(url_for("admin.login"))
    return None


@bp.after_request
def _no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


# ----- first run, login, password ------------------------------------------

@bp.route("/setup", methods=["GET", "POST"])
def setup():
    if g.state.get("admin"):
        return redirect(url_for("admin.login"))
    expected = g.state.get("setup_code") or ensure_setup_code()
    error = None
    username = ""
    if request.method == "POST":
        client = request.remote_addr or "?"
        wait = _throttle().wait_seconds(client)
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if wait:
            error = "Too many attempts. Try again in %d seconds." % wait
        elif not setup_code_matches(request.form.get("code", ""), expected):
            _throttle().failed(client)
            error = "That setup code is not correct."
        else:
            error = validate_new_credentials(username, password, request.form.get("confirm", ""))
        if error is None:
            stored = hash_password(password)

            def apply(state: Dict[str, Any]) -> bool:
                if state.get("admin"):
                    return False
                state["admin"] = {"username": username, "password_hash": stored}
                state.pop("setup_code", None)
                return True

            if store().update(apply):
                _throttle().succeeded(client)
                _start_session(username, stored)
                log.info("admin account created: %s", username)
                flash("Admin account created. You are signed in.", "ok")
                return redirect(url_for("admin.dashboard"))
            return redirect(url_for("admin.login"))
    return render_template("setup.html", error=error, username=username)


def _start_session(username: str, stored_hash: str) -> None:
    session.clear()
    session.permanent = True
    session["user"] = username
    session["cred"] = credential_fingerprint(stored_hash)
    session["csrf"] = secrets.token_urlsafe(32)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if _signed_in(g.state):
        return redirect(url_for("admin.dashboard"))
    error = None
    if request.method == "POST":
        client = request.remote_addr or "?"
        wait = _throttle().wait_seconds(client)
        admin = g.state["admin"]
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if wait:
            error = "Too many failed attempts. Try again in %d seconds." % wait
        elif username == admin["username"] and verify_password(password, admin["password_hash"]):
            _throttle().succeeded(client)
            _start_session(username, admin["password_hash"])
            return redirect(url_for("admin.dashboard"))
        else:
            _throttle().failed(client)
            log.warning("failed admin login from %s", client)
            error = "Wrong username or password."
    return render_template("login.html", error=error)


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("admin.login"))


@bp.route("/password", methods=["GET", "POST"])
def password():
    error = None
    if request.method == "POST":
        admin = g.state["admin"]
        new = request.form.get("new", "")
        if not verify_password(request.form.get("current", ""), admin["password_hash"]):
            error = "Current password is wrong."
        else:
            error = validate_new_credentials(admin["username"], new, request.form.get("confirm", ""))
        if error is None:
            stored = hash_password(new)

            def apply(state: Dict[str, Any]) -> None:
                state["admin"]["password_hash"] = stored

            store().update(apply)
            _start_session(admin["username"], stored)
            flash("Password changed.", "ok")
            return redirect(url_for("admin.dashboard"))
    return render_template("password.html", error=error)


# ----- dashboard and actions ------------------------------------------------

def _certificate_info():
    return certinfo.load(os.path.join(config().tls_dir, "cert.pem"))


@bp.get("/")
def dashboard():
    manager = datasets()
    inbox, ignored = manager.inbox_items()
    active = manager.active
    job = hasher().job
    ext = TILE_EXTENSIONS.get(active.reader.header.tile_type, ("mvt",))[0] if active else "mvt"
    cert = _certificate_info()
    host = certinfo.split_host(request.host)
    return render_template(
        "dashboard.html",
        active=active,
        load_error=manager.load_error,
        inbox=inbox,
        ignored=ignored,
        inbox_exists=os.path.isdir(config().inbox_dir),
        stored=manager.data_items(),
        job=job,
        refresh=job is not None and job.running,
        b3sum=hasher().available(),
        disk=manager.disk_usage(),
        cert=cert,
        host=host,
        host_uncovered=bool(cert and not cert.covers(host)),
        san_hint=certinfo.san_entry(host),
        fonts=available_fonts(),
        sprites=available_sprites(),
        styles=available_styles(),
        assets_info=g.state.get("assets"),
        base=base_url(),
        ext=ext,
        home=config().home,
        **region_admin.card_context(current_app.extensions["qdvc"].get("regions")),
    )


@bp.post("/check")
def check():
    filename = request.form.get("file", "")
    try:
        datasets().start_check(filename, request.form.get("expected", ""))
        flash("Checking %s. This page refreshes until it finishes." % filename, "ok")
    except DatasetError as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin.dashboard"))


@bp.post("/check/cancel")
def cancel_check():
    hasher().cancel()
    flash("Hash check cancelled.", "ok")
    return redirect(url_for("admin.dashboard"))


def _confirm_context(filename: str) -> Dict[str, Any]:
    manager = datasets()
    where, path = manager.locate(filename)
    st = os.stat(path)
    record = manager._record_for(g.state, filename, st)
    summary = (record or {}).get("summary") or manager._summary(path, st)
    if not isinstance(summary, dict):
        summary = None
    active = manager.active
    major_change = False
    if active and summary:
        new, old = major_version(summary.get("basemap_version")), major_version(active.summary.get("basemap_version"))
        major_change = bool(new and old and new != old)
    return {"filename": filename, "name": dataset_name(filename), "where": where,
            "record": record, "summary": summary, "active": active, "size": st.st_size,
            "major_change": major_change}


@bp.route("/activate", methods=["GET", "POST"])
def activate():
    filename = request.values.get("file", "")
    try:
        if request.method == "POST":
            active = datasets().activate(filename)
            cache = current_app.extensions["qdvc"].get("regions")
            if cache is not None:
                cache.expire()          # regions prepared from the previous dataset go at once
            flash("Now serving %s. Clients see it on their next request." % active.name, "ok")
            return redirect(url_for("admin.dashboard"))
        context = _confirm_context(filename)
        datasets().verified_record(filename, os.path.join(
            config().inbox_dir if context["where"] == "inbox" else config().data_dir, filename))
        return render_template("confirm.html", action="activate", **context)
    except (DatasetError, OSError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.dashboard"))


@bp.post("/regions/clear")
def clear_region_cache():
    return region_admin.clear(current_app.extensions["qdvc"].get("regions"))


@bp.route("/delete", methods=["GET", "POST"])
def delete():
    filename = request.values.get("file", "")
    try:
        if request.method == "POST":
            where = datasets().delete(filename)
            flash("Deleted %s from %s." % (filename, where), "ok")
            return redirect(url_for("admin.dashboard"))
        return render_template("confirm.html", action="delete", **_confirm_context(filename))
    except (DatasetError, OSError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.dashboard"))


@bp.post("/assets/upload")
def upload_assets():
    upload = request.files.get("zipfile")
    if upload is None or not upload.filename:
        flash("Choose the basemaps-assets ZIP file first.", "error")
        return redirect(url_for("admin.dashboard") + "#assets")
    try:
        result = asset_upload.install_assets_zip(upload.stream, config().assets_dir)
    except asset_upload.AssetError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.dashboard") + "#assets")
    except OSError as exc:
        log.exception("asset upload failed")
        flash("Could not install the assets: %s" % exc.strerror, "error")
        return redirect(url_for("admin.dashboard") + "#assets")
    installed_at = now_iso()

    def apply(state: Dict[str, Any]) -> None:
        state["assets"] = {"commit": result.commit, "installed_at": installed_at,
                           "source": os.path.basename(upload.filename)[:200],
                           "fonts": result.fonts, "sprites": result.sprites}

    store().update(apply)
    flash("Installed %d fonts and %d sprite sets (%d files)%s." % (
        len(result.fonts), len(result.sprites), result.files,
        ", basemaps-assets commit " + result.commit[:7] if result.commit else ""), "ok")
    for warning in result.warnings:
        flash(warning, "warn")
    return redirect(url_for("admin.dashboard") + "#assets")


@bp.post("/styles/upload")
def upload_style():
    upload = request.files.get("style")
    if upload is None or not upload.filename:
        flash("Choose a style JSON file first.", "error")
        return redirect(url_for("admin.dashboard") + "#assets")
    try:
        data = upload.stream.read(asset_upload.MAX_STYLE_BYTES + 1)
        name = asset_upload.install_style(data, upload.filename, request.form.get("name", ""),
                                          os.path.join(config().assets_dir, "styles"))
        flash("Style %s installed. Clients can use %s/styles/%s.json" % (name, base_url(), name), "ok")
    except asset_upload.AssetError as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin.dashboard") + "#assets")


@bp.post("/styles/remove")
def remove_style():
    name = request.form.get("name", "")
    try:
        asset_upload.remove_style(name, os.path.join(config().assets_dir, "styles"))
        flash("Style %s removed." % name, "ok")
    except asset_upload.AssetError as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin.dashboard") + "#assets")


def init_app(app) -> None:
    app.extensions["qdvc"]["throttle"] = LoginThrottle()
    app.register_blueprint(bp)
    with app.app_context():
        ensure_setup_code(announce=True)
