"""Runtime configuration, read from environment variables."""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(value: str | None, default: int) -> int:
    if value is None or value.strip() == "":
        return default
    return int(value)


def _networks(value: str | None) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    nets = []
    for part in (value or "").replace(";", ",").split(","):
        part = part.strip()
        if part:
            nets.append(ipaddress.ip_network(part, strict=False))
    return nets


@dataclass
class Settings:
    data_dir: Path
    storage_backend: str = "local"
    cookie_secure: bool = True
    trusted_proxies: list = field(default_factory=list)
    session_hours: int = 12
    max_upload_bytes: int = 50 * 1024**3
    max_chunk_bytes: int = 64 * 1024**2
    max_zip_members: int = 50
    login_max_failures_user: int = 5
    login_max_failures_ip: int = 20
    login_window_seconds: int = 900
    lockout_seconds: int = 900
    transcode_quality: int = 5
    transcode_gop: int = 30
    transcode_max_height: int = 720
    transcode_threads: int = 0
    worker_poll_seconds: float = 2.0
    hsts_seconds: int = 31536000
    log_level: str = "info"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "db.sqlite3"

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def storage_dir(self) -> Path:
        return self.data_dir / "storage"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        e = os.environ if env is None else env
        return cls(
            data_dir=Path(e.get("KR_DATA_DIR", "/data")),
            storage_backend=e.get("KR_STORAGE_BACKEND", "local"),
            cookie_secure=_bool(e.get("KR_COOKIE_SECURE"), True),
            trusted_proxies=_networks(e.get("KR_TRUSTED_PROXIES")),
            session_hours=_int(e.get("KR_SESSION_HOURS"), 12),
            max_upload_bytes=_int(e.get("KR_MAX_UPLOAD_BYTES"), 50 * 1024**3),
            max_chunk_bytes=_int(e.get("KR_MAX_CHUNK_BYTES"), 64 * 1024**2),
            transcode_quality=_int(e.get("KR_TRANSCODE_QUALITY"), 5),
            transcode_gop=_int(e.get("KR_TRANSCODE_GOP"), 30),
            transcode_max_height=_int(e.get("KR_TRANSCODE_MAX_HEIGHT"), 720),
            transcode_threads=_int(e.get("KR_TRANSCODE_THREADS"), 0),
            hsts_seconds=_int(e.get("KR_HSTS_SECONDS"), 31536000),
            log_level=e.get("KR_LOG_LEVEL", "info"),
        )

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.upload_dir, self.storage_dir, self.work_dir):
            d.mkdir(parents=True, exist_ok=True)
