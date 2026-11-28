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
    # Offline regions (prepared-region cache under $XDG_CACHE_HOME, see regions.py).
    region_enabled: bool = True
    region_max_tiles: int = 4000000
    region_max_queue: int = 8
    region_cache_days: int = 7
    region_cache_max_gb: float = 0.0   # 0 = no size cap
    region_min_free_gb: float = 10.0   # a cut is refused if it would leave less free space

    @property
    def region_cache_max_bytes(self):
        return int(self.region_cache_max_gb * 1e9) if self.region_cache_max_gb > 0 else None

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

    def get_float(section: str, key: str, default: float) -> float:
        try:
            return float(get(section, key, str(default)))
        except ValueError:
            return default

    def get_bool(section: str, key: str, default: bool) -> bool:
        return get(section, key, "true" if default else "false").lower() in ("1", "true", "yes", "on")

    return Config(
        home=home,
        public_url=get("server", "public_url", "").rstrip("/"),
        cors_allow_origin=get("server", "cors_allow_origin", "*"),
        tile_max_age=get_int("server", "tile_cache_max_age", 3600),
        leaf_cache_size=get_int("server", "leaf_cache_size", 256),
        b3sum=get("hashing", "b3sum", "b3sum"),
        upload_settle_seconds=get_int("inbox", "upload_settle_seconds", 60),
        region_enabled=get_bool("regions", "enabled", True),
        region_max_tiles=max(1, get_int("regions", "max_tiles", 4000000)),
        region_max_queue=max(1, get_int("regions", "max_queue", 8)),
        region_cache_days=max(0, get_int("regions", "cache_days", 7)),
        region_cache_max_gb=max(0.0, get_float("regions", "cache_max_gb", 0.0)),
        region_min_free_gb=max(0.0, get_float("regions", "min_free_gb", 10.0)),
    )
