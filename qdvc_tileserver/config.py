"""Hand-edited configuration (INI, read-only to the app).

INI via configparser rather than TOML: tomllib only exists from Python 3.11,
and AlmaLinux 9 ships Python 3.9.
"""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass

DEFAULT_HOME = "/home/qdvc-tileserver"
HOME_ENV = "QDVC_TILESERVER_HOME"


@dataclass(frozen=True)
class Config:
    home: str
    public_url: str
    cors_allow_origin: str
    tile_max_age: int
    leaf_cache_size: int
    b3sum: str
    upload_settle_seconds: int

    @property
    def inbox_dir(self) -> str:
        return os.path.join(self.home, "inbox")

    @property
    def data_dir(self) -> str:
        return os.path.join(self.home, "data")

    @property
    def assets_dir(self) -> str:
        return os.path.join(self.home, "assets")

    @property
    def state_dir(self) -> str:
        return os.path.join(self.home, "state")

    @property
    def tls_dir(self) -> str:
        return os.path.join(self.home, "tls")

    @property
    def config_path(self) -> str:
        return os.path.join(self.home, "config", "config.ini")


def load_config(home: str = None) -> Config:
    home = home or os.environ.get(HOME_ENV) or DEFAULT_HOME
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(os.path.join(home, "config", "config.ini"), encoding="utf-8")

    def get(section: str, key: str, default: str) -> str:
        return parser.get(section, key, fallback=default).strip()

    def get_int(section: str, key: str, default: int) -> int:
        try:
            return int(get(section, key, str(default)))
        except ValueError:
            return default

    return Config(
        home=home,
        public_url=get("server", "public_url", "").rstrip("/"),
        cors_allow_origin=get("server", "cors_allow_origin", "*"),
        tile_max_age=get_int("server", "tile_cache_max_age", 3600),
        leaf_cache_size=get_int("server", "leaf_cache_size", 256),
        b3sum=get("hashing", "b3sum", "b3sum"),
        upload_settle_seconds=get_int("inbox", "upload_settle_seconds", 60),
    )
