"""Unauthenticated endpoints for LAN clients: tiles, TileJSON, dataset info."""

from __future__ import annotations

import gzip
import os

from flask import Blueprint, Response, jsonify, render_template, request, send_file

from . import __version__
from .pmtiles import TILE_CONTENT_TYPES, TILE_EXTENSIONS
from .web_common import base_url, config, datasets, json_error

bp = Blueprint("public", __name__)

_ENCODING_TOKENS = {2: "gzip", 3: "br", 4: "zstd"}


def _tile_ext(tile_type: int) -> str:
    return TILE_EXTENSIONS.get(tile_type, ("bin",))[0]


@bp.get("/")
def index():
    return render_template("index.html", active=datasets().active, base=base_url(),
                           version=__version__)


@bp.get("/favicon.ico")
def favicon():
    return Response(status=204)  # browsers ask for it; answer quietly instead of logging a 404


@bp.get("/<int:z>/<int:x>/<int:y>.<ext>")
def tile(z: int, x: int, y: int, ext: str):
    return _serve_tile(z, x, y, ext, None)


@bp.get("/<dataset>/<int:z>/<int:x>/<int:y>.<ext>")
def versioned_tile(dataset: str, z: int, x: int, y: int, ext: str):
    return _serve_tile(z, x, y, ext, dataset)


def _serve_tile(z: int, x: int, y: int, ext: str, wanted: str = None):
    active = datasets().active
    if active is None:
        return json_error(503, "No dataset is active.")
    if wanted is not None and wanted != active.name:
        return json_error(404, "Dataset %s is not being served (current: %s)." % (wanted, active.name))
    header = active.reader.header
    if ext not in TILE_EXTENSIONS.get(header.tile_type, ()):
        return json_error(404, "This dataset serves .%s tiles." % _tile_ext(header.tile_type))
    if z < header.min_zoom or z > header.max_zoom or x >= (1 << z) or y >= (1 << z):
        return json_error(404, "Tile outside the dataset's range (zoom %d-%d)."
                          % (header.min_zoom, header.max_zoom))

    data = active.reader.get_tile(z, x, y)

    encoding = None
    if data is not None and header.tile_compression in _ENCODING_TOKENS:
        token = _ENCODING_TOKENS[header.tile_compression]
        if request.accept_encodings[token]:
            encoding = token
        elif header.tile_compression == 2:
            data = gzip.decompress(data)
        else:
            return json_error(406, "Tiles are %s-compressed and the client does not accept %s."
                              % (token, token))

    etag = "%s-%d-%d-%d-%s" % (active.name, z, x, y, encoding or "identity")
    if wanted is not None:
        cache_control = "public, max-age=31536000, immutable"
    else:
        cache_control = "public, max-age=%d" % config().tile_max_age

    if etag in request.if_none_match:
        response = Response(status=304)
    elif data is None:
        response = Response(status=204)
    else:
        response = Response(data, mimetype=TILE_CONTENT_TYPES.get(header.tile_type,
                                                                   "application/octet-stream"))
        if encoding:
            response.headers["Content-Encoding"] = encoding
    response.set_etag(etag)
    response.headers["Cache-Control"] = cache_control
    response.headers["Vary"] = "Accept-Encoding"
    return response


@bp.get("/dataset")
def dataset_info():
    active = datasets().active
    if active is None:
        return json_error(503, "No dataset is active.")
    base = base_url()
    ext = _tile_ext(active.reader.header.tile_type)
    body = dict(active.summary)
    body.update(
        name=active.name,
        file=active.filename,
        activated_at=active.activated_at,
        blake3=active.blake3,
        tiles_url=base + "/{z}/{x}/{y}." + ext,
        versioned_tiles_url=base + "/" + active.name + "/{z}/{x}/{y}." + ext,
        tilejson_url=base + "/tiles.json",
    )
    response = jsonify(body)
    response.headers["Cache-Control"] = "no-cache"
    return response


@bp.get("/tiles.json")
def tilejson():
    active = datasets().active
    if active is None:
        return json_error(503, "No dataset is active.")
    header = active.reader.header
    meta = active.reader.metadata
    base = base_url()
    doc = {
        "tilejson": "3.0.0",
        "name": meta.get("name") or active.name,
        "description": meta.get("description", ""),
        "version": meta.get("version", "1.0.0"),
        "attribution": meta.get("attribution", ""),
        "scheme": "xyz",
        # Versioned URL: a dataset switch changes the URL, so client caches never mix builds.
        "tiles": [base + "/" + active.name + "/{z}/{x}/{y}." + _tile_ext(header.tile_type)],
        "minzoom": header.min_zoom,
        "maxzoom": header.max_zoom,
        "bounds": list(header.bounds),
        "center": list(header.center),
        "vector_layers": meta.get("vector_layers", []),
    }
    response = jsonify(doc)
    response.headers["Cache-Control"] = "no-cache"
    return response


@bp.get("/metadata")
def metadata():
    active = datasets().active
    if active is None:
        return json_error(503, "No dataset is active.")
    response = jsonify(active.reader.metadata)
    response.headers["Cache-Control"] = "no-cache"
    return response


@bp.get("/healthz")
def healthz():
    manager = datasets()
    active = manager.active
    body = {"status": "ok" if active else "no-dataset", "dataset": active.name if active else None,
            "version": __version__}
    if manager.load_error:
        body["error"] = manager.load_error
    response = jsonify(body)
    response.status_code = 200 if active else 503
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/certificate.pem")
def certificate():
    path = os.path.join(config().tls_dir, "cert.pem")
    if not os.path.isfile(path):
        return json_error(404, "No certificate found.")
    return send_file(path, mimetype="application/x-pem-file", as_attachment=True,
                     download_name="qdvc-tileserver.pem", max_age=0)
