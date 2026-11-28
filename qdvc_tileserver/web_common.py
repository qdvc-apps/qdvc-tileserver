"""Small helpers shared by the blueprints."""

from __future__ import annotations

from flask import current_app, jsonify, request

from .config import Config
from .datasets import DatasetManager
from .hashing import Hasher
from .state import StateStore


def config() -> Config:
    return current_app.extensions["qdvc"]["config"]


def datasets() -> DatasetManager:
    return current_app.extensions["qdvc"]["datasets"]


def store() -> StateStore:
    return current_app.extensions["qdvc"]["store"]


def hasher() -> Hasher:
    return current_app.extensions["qdvc"]["hasher"]


def base_url() -> str:
    """Public base URL: configured value, else derived from the request's Host header."""
    return config().public_url or request.host_url.rstrip("/")


def json_error(status: int, message: str):
    response = jsonify(error=message)
    response.status_code = status
    response.headers["Cache-Control"] = "no-cache"
    return response
