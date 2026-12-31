"""Environment settings and path resolution for FileFlow Puller."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger("fileflow.settings")


def _parse_bool(val: str | None, default: bool) -> bool:
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _parse_optional_int(val: str | None) -> int | None:
    if val is None or val.strip() == "":
        return None
    try:
        return int(val.strip())
    except ValueError:
        return None


def get_timezone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        logger.warning("Invalid TZ %r; falling back to UTC", tz_name)
        return ZoneInfo("UTC")


@dataclass
class Settings:
    host: str = "0.0.0.0"
    port: int = 8080
    tz_name: str = "Asia/Shanghai"
    log_level: str = "info"
    log_max_bytes: int = 10 * 1024 * 1024
    log_backup_count: int = 5

    data_dir: Path = field(default_factory=lambda: Path("./runtime/data"))
    download_dir: Path = field(default_factory=lambda: Path("./runtime/download"))
    log_dir: Path = field(default_factory=lambda: Path("./runtime/logs"))
    db_path: Path = field(default_factory=lambda: Path("./runtime/data/fileflow.db"))
    log_file: Path = field(default_factory=lambda: Path("./runtime/logs/agent.log"))

    default_uid: int | None = None
    default_gid: int | None = None

    min_free_disk_mb: int = 512
    part_retention_days: int = 7
    socket_read_timeout_seconds: float = 15.0
    notification_cooldown_minutes: int = 360

    master_key: str | None = None

    auth_enabled: bool = False
    auth_username: str = "admin"
    auth_password: str = "admin"
    auth_api_token: str = ""
    auth_secret: str = field(default_factory=lambda: secrets.token_hex(32))

    @classmethod
    def from_env(cls) -> "Settings":
        repo_root = Path(__file__).resolve().parent.parent
        in_container = os.name != "nt" and (
            Path("/.dockerenv").exists() or os.environ.get("FILEFLOW_CONTAINER") == "1"
        )
        base_default = Path("/") if in_container else (repo_root / "runtime")

        def _default_dir(docker_path: str, local_sub: str) -> Path:
            return Path(docker_path) if in_container else (base_default / local_sub)

        data_dir = Path(os.environ.get("DATA_DIR") or _default_dir("/data", "data")).resolve()
        download_dir = Path(os.environ.get("DOWNLOAD_DIR") or _default_dir("/download", "download")).resolve()
        log_dir = Path(os.environ.get("LOG_DIR") or _default_dir("/var/log/fileflow", "logs")).resolve()

        db_path = Path(os.environ.get("DB_PATH") or (data_dir / "fileflow.db")).resolve()
        log_file = Path(os.environ.get("LOG_FILE") or (log_dir / "agent.log")).resolve()

        uid = _parse_optional_int(os.environ.get("PUID") or os.environ.get("DOWNLOAD_UID"))
        gid = _parse_optional_int(os.environ.get("PGID") or os.environ.get("DOWNLOAD_GID"))

        has_explicit_creds = bool(
            os.environ.get("AUTH_PASSWORD") or os.environ.get("AUTH_API_TOKEN")
        )
        auth_enabled = _parse_bool(os.environ.get("AUTH_ENABLED"), default=has_explicit_creds)
        auth_username = os.environ.get("AUTH_USERNAME", "admin").strip() or "admin"
        auth_password = os.environ.get("AUTH_PASSWORD", "admin")
        auth_api_token = os.environ.get("AUTH_API_TOKEN", "").strip()
        auth_secret = os.environ.get("AUTH_SECRET_KEY") or secrets.token_hex(32)

        return cls(
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8080")),
            tz_name=os.environ.get("TZ", "Asia/Shanghai"),
            log_level=os.environ.get("LOG_LEVEL", "info").lower(),
            log_max_bytes=int(os.environ.get("LOG_MAX_BYTES", str(10 * 1024 * 1024))),
            log_backup_count=int(os.environ.get("LOG_BACKUP_COUNT", "5")),
            data_dir=data_dir,
            download_dir=download_dir,
            log_dir=log_dir,
            db_path=db_path,
            log_file=log_file,
            default_uid=uid,
            default_gid=gid,
            min_free_disk_mb=int(os.environ.get("MIN_FREE_DISK_MB", "512")),
            part_retention_days=int(os.environ.get("PART_RETENTION_DAYS", "7")),
            socket_read_timeout_seconds=float(os.environ.get("SOCKET_READ_TIMEOUT_SECONDS", "15")),
            notification_cooldown_minutes=int(os.environ.get("NOTIFICATION_COOLDOWN_MINUTES", "360")),
            master_key=os.environ.get("FILEFLOW_MASTER_KEY"),
            auth_enabled=auth_enabled,
            auth_username=auth_username,
            auth_password=auth_password,
            auth_api_token=auth_api_token,
            auth_secret=auth_secret,
        )

    def ensure_directories(self) -> None:
        for d in (
            self.data_dir,
            self.download_dir,
            self.log_dir,
            self.db_path.parent,
            self.log_file.parent,
        ):
            d.mkdir(parents=True, exist_ok=True)

    @property
    def tz(self) -> ZoneInfo:
        return get_timezone(self.tz_name)

    def now_utc(self) -> datetime:
        return datetime.now(timezone.utc)


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.from_env()
    return _settings


def set_settings(new_settings: Settings) -> None:
    global _settings
    _settings = new_settings
