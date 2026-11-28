"""Public region endpoints (Flask 2.0 compatible).

Intended location: qdvc_tileserver/regions_api.py. wiring.patch registers it in
create_app(), creates the RegionCache there (only when [regions] enabled = true), adds
"regions_api" to PUBLIC_BLUEPRINTS (CORS headers, as for tiles) and sends X-QDVC-Dataset
on its responses. After a dataset is activated, admin.activate() calls cache.expire() so
entries for the old dataset go at once.

A request is the dataset name plus W,S,E,N and Z, in the same versioned style as tiles
(/{dataset}/{z}/{x}/{y}.mvt). Coordinates are normalised to 5 decimals; a request for a
dataset that isn't live gets 404, exactly like a versioned tile URL.

    GET    /{dataset}/regions/{W},{S},{E},{N}/{Z}/estimate        size; nothing is cut or stored
    GET    /{dataset}/regions/{W},{S},{E},{N}/{Z}                 absent | queued | running | failed | ready (+ manifest)
    POST   /{dataset}/regions/{W},{S},{E},{N}/{Z}                 prepare it (idempotent): 202 while working, 200 when ready
    GET    /{dataset}/regions/{W},{S},{E},{N}/{Z}/manifest.json
    GET    /{dataset}/regions/{W},{S},{E},{N}/{Z}/tiles.pmtiles   the file; Range (206) and If-Range
    DELETE /{dataset}/regions/{W},{S},{E},{N}/{Z}                 "I have it": drop the cached file (204)

The world overview is the same call with -180,-85.05113,180,85.05113 and Z = 6.
"""

from __future__ import annotations

from flask import Blueprint, abort, current_app, jsonify, send_file

from . import region_extract as rx
from . import regions
from .web_common import json_error

bp = Blueprint("regions_api", __name__)
BASE = "/<dataset>/regions/<bbox>/<int:z>"


def _cache() -> regions.RegionCache:
    cache = current_app.extensions["qdvc"].get("regions")
    if cache is None:                  # feature switched off in config.ini
        abort(404)
    return cache


def _resolve(dataset: str, bbox: str, z: int):
    """(cache, key) or an error response."""
    cache = _cache()
    try:
        return cache, cache.resolve(dataset, bbox, z), None
    except regions.NoDataset as exc:
        return None, None, json_error(503, str(exc))
    except regions.NotLive as exc:
        return None, None, json_error(404, str(exc))
    except rx.ExtractError as exc:
        return None, None, json_error(400, str(exc))


def _json(body: dict, status: int = 200):
    response = jsonify(body)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get(BASE + "/estimate")
def estimate(dataset: str, bbox: str, z: int):
    cache, key, error = _resolve(dataset, bbox, z)
    if error:
        return error
    try:
        return _json(cache.estimate(key))
    except rx.ExtractError as exc:
        return json_error(400, str(exc))


@bp.get(BASE)
def status(dataset: str, bbox: str, z: int):
    cache, key, error = _resolve(dataset, bbox, z)
    return error or _json(cache.status(key))


@bp.post(BASE)
def prepare(dataset: str, bbox: str, z: int):
    cache, key, error = _resolve(dataset, bbox, z)
    if error:
        return error
    try:
        body = cache.prepare(key)
    except regions.QueueFull as exc:
        return json_error(429, str(exc))
    except rx.ExtractError as exc:
        return json_error(400, str(exc))
    return _json(body, 200 if body["state"] == "ready" else 202)


@bp.delete(BASE)
def confirm(dataset: str, bbox: str, z: int):
    cache, key, error = _resolve(dataset, bbox, z)
    if error:
        return error
    cache.confirm(key)
    return "", 204


@bp.get(BASE + "/<name>")
def region_file(dataset: str, bbox: str, z: int, name: str):
    cache, key, error = _resolve(dataset, bbox, z)
    if error:
        return error
    path = cache.file_path(key, name)
    if path is None:
        return json_error(404, "Not prepared (POST to the region URL first), or no such file.")
    if name == "manifest.json":
        try:
            return send_file(path, mimetype="application/json", max_age=0)
        except FileNotFoundError:
            return json_error(404, "Not prepared (POST to the region URL first), or no such file.")
    manifest = cache.manifest(key)
    if manifest is None:
        return json_error(404, "Not prepared (POST to the region URL first), or no such file.")
    cache.touch(key)                       # expiry counts from the last download request
    sha256 = manifest["files"][0]["sha256"]
    # The ETag is the content hash: identical on every server holding the same dataset
    # (the output is deterministic), so If-Range resumes are safe even across servers.
    # conditional=True gives Range (206) and If-Range handling.
    try:
        return send_file(path, mimetype="application/vnd.pmtiles", conditional=True,
                         etag=sha256, max_age=0)
    except FileNotFoundError:              # confirmed or expired between lookup and open
        return json_error(404, "Not prepared (POST to the region URL first), or no such file.")
