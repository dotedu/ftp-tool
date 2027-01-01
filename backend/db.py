"""SQLite persistence layer with credential encryption, TOFU host keys, dedup state, notifiers, and notification cooldown states."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator
import uuid

from .contracts import (
    JOB_STATUS_CANCELLED,
    JOB_STATUS_FAILED,
    JOB_STATUS_PAUSED,
    JOB_STATUS_RUNNING,
    JOB_STATUS_SUCCESS,
    MASKED_SECRET,
)
from .crypto import CredentialCipher, CryptoError, is_encrypted
from .filters import RuleDedupSnapshot
from .logging_setup import secret_registry
from .models import (
    ConnectionPayload,
    ConnectionResponse,
    DirectoryRulePayload,
    DirectoryRuleResponse,
    JobExecutionConfig,
    JobPayload,
    JobResponse,
    NetworkProxyConfig,
    NetworkProxyConfigResponse,
    NotifierPayload,
    TimeFilterConfig,
)
from .network_proxy import default_lan_routing_rules
from .settings import DownloadPathPolicy, Settings
from .transports.base import TransportCapability, TransportRegistry


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


INTERRUPTED_BY_RESTART_MESSAGE = "Interrupted by service restart"


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS connections (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    protocol TEXT NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    username TEXT NOT NULL,
    auth_type TEXT NOT NULL DEFAULT 'password',
    password TEXT,
    private_key TEXT,
    private_key_path TEXT,
    passphrase TEXT,
    proxy_policy TEXT NOT NULL DEFAULT 'auto',
    host_key_type TEXT,
    host_key_base64 TEXT,
    host_key_fingerprint TEXT,
    passive_mode INTEGER NOT NULL DEFAULT 1,
    encoding TEXT NOT NULL DEFAULT 'utf-8',
    options_json TEXT NOT NULL DEFAULT '{}',
    timeout_seconds INTEGER NOT NULL DEFAULT 30,
    max_concurrent_sessions INTEGER NOT NULL DEFAULT 2,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    run_on_startup INTEGER NOT NULL DEFAULT 0,
    schedule TEXT NOT NULL,
    connection_id TEXT NOT NULL REFERENCES connections(id) ON DELETE RESTRICT,
    target_root TEXT,
    execution_json TEXT NOT NULL,
    last_run_at TEXT,
    last_success_at TEXT,
    last_failure_at TEXT,
    last_status TEXT NOT NULL DEFAULT 'idle',
    last_error TEXT,
    total_downloaded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS directory_rules (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    remote_path TEXT NOT NULL,
    target_subdir TEXT NOT NULL DEFAULT '',
    recursive INTEGER NOT NULL DEFAULT 0,
    exclude_dirs_json TEXT NOT NULL DEFAULT '[]',
    time_filter_json TEXT NOT NULL DEFAULT '{"mode":"none"}',
    include_json TEXT NOT NULL DEFAULT '[]',
    exclude_json TEXT NOT NULL DEFAULT '[]',
    min_file_size INTEGER,
    max_file_size INTEGER,
    delete_remote_after_download INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT,
    last_status TEXT,
    last_downloaded_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    UNIQUE(job_id, name)
);

CREATE TABLE IF NOT EXISTS download_records (
    job_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    remote_host TEXT NOT NULL,
    remote_path TEXT NOT NULL,
    filename TEXT NOT NULL,
    mtime INTEGER NOT NULL,
    size INTEGER NOT NULL,
    digest TEXT NOT NULL,
    local_path TEXT NOT NULL,
    downloaded_at TEXT NOT NULL,
    PRIMARY KEY (job_id, rule_id, remote_host, remote_path, filename, mtime, size, digest)
);

CREATE INDEX IF NOT EXISTS idx_dedup_meta
    ON download_records(job_id, rule_id, remote_host, remote_path, filename);

CREATE INDEX IF NOT EXISTS idx_dedup_digest
    ON download_records(job_id, rule_id, remote_host, size, digest);

CREATE TABLE IF NOT EXISTS job_runs (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    job_name TEXT NOT NULL,
    rule_id TEXT,
    rule_name TEXT,
    trigger_type TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    scanned_files INTEGER NOT NULL DEFAULT 0,
    downloaded_files INTEGER NOT NULL DEFAULT 0,
    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
    skipped_files INTEGER NOT NULL DEFAULT 0,
    failed_files INTEGER NOT NULL DEFAULT 0,
    pruned_dirs INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    summary_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_job_runs_job_started
    ON job_runs(job_id, started_at DESC);

CREATE TABLE IF NOT EXISTS run_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    level TEXT NOT NULL,
    logger TEXT,
    job_id TEXT,
    job_name TEXT,
    rule_id TEXT,
    rule_name TEXT,
    run_id TEXT,
    message TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_run_logs_job ON run_logs(job_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_run_logs_rule ON run_logs(rule_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_run_logs_run ON run_logs(run_id, id ASC);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifiers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    channel_type TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL DEFAULT '{}',
    proxy_policy TEXT NOT NULL DEFAULT 'auto',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_states (
    job_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    last_fingerprint TEXT,
    last_sent_at TEXT,
    in_failure INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (job_id, event_type)
);
"""


class Database:
    """Thread-safe SQLite database engine with WAL concurrency and credential encryption."""

    def __init__(
        self,
        db_path: Path,
        *,
        cipher: CredentialCipher | None = None,
        transports: TransportRegistry | None = None,
        notifier_secret_fields: dict[str, tuple[str, ...]] | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._settings = settings
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.cipher = cipher or CredentialCipher(None)
        if transports is None:
            from .bootstrap import build_registries

            transports = build_registries().transports
        self._transports = transports
        self._transport_caps: dict[str, TransportCapability] = {
            cap.protocol_id: cap for cap in transports.capabilities()
        }
        self._notifier_secret_fields = notifier_secret_fields or {}
        self._write_lock = threading.RLock()
        self._log_counter = 0
        self._init_schema()
        self._migrate_credentials()

    def set_transports(self, transports: TransportRegistry) -> None:
        self._transports = transports
        self._transport_caps = {cap.protocol_id: cap for cap in transports.capabilities()}

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    def _init_schema(self) -> None:
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.executescript(SCHEMA_SQL)
                existing_cols = {
                    r["name"] for r in conn.execute("PRAGMA table_info(connections)").fetchall()
                }
                for col, col_def in (
                    ("proxy_policy", "TEXT NOT NULL DEFAULT 'auto'"),
                    ("host_key_type", "TEXT"),
                    ("host_key_base64", "TEXT"),
                    ("host_key_fingerprint", "TEXT"),
                    ("options_json", "TEXT NOT NULL DEFAULT '{}'"),
                ):
                    if col not in existing_cols:
                        conn.execute(f"ALTER TABLE connections ADD COLUMN {col} {col_def}")
                job_cols = {
                    r["name"] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()
                }
                if "run_on_startup" not in job_cols:
                    conn.execute(
                        "ALTER TABLE jobs ADD COLUMN run_on_startup INTEGER NOT NULL DEFAULT 0"
                    )
                conn.commit()
            finally:
                conn.close()

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    # ---------------- Credential migration / encryption helpers ----------------

    def _process_stored_secret(self, value: str | None, label: str) -> str | None:
        if value is None or value == "":
            return value
        if is_encrypted(value):
            if not self.cipher.enabled:
                raise CryptoError(
                    f"Database contains encrypted value for {label} but FILEFLOW_MASTER_KEY is not set"
                )
            self.cipher.decrypt(value)
            return value
        secret_registry.register(value)
        if self.cipher.enabled:
            return self.cipher.encrypt(value)
        return value

    def _migrate_credentials(self) -> None:
        with self.write_tx() as conn:
            rows = conn.execute("SELECT * FROM connections").fetchall()
            for row in rows:
                protocol = str(row["protocol"])
                cap = self._transport_caps.get(protocol)
                allowed = (
                    set((cap.config_schema.get("properties") or {}).keys()) if cap is not None else None
                )
                try:
                    cfg = json.loads(row["options_json"] or "{}")
                    if not isinstance(cfg, dict):
                        cfg = {}
                except Exception:
                    cfg = {}
                legacy_map = {
                    "auth_type": "auth_type",
                    "password": "password",
                    "private_key": "private_key",
                    "private_key_path": "private_key_path",
                    "passphrase": "passphrase",
                    "passive_mode": "passive_mode",
                    "encoding": "encoding",
                }
                changed = False
                for col, key in legacy_map.items():
                    try:
                        val = row[col]
                    except (IndexError, KeyError):
                        val = None
                    if val is None or val == "":
                        continue
                    if allowed is not None and key not in allowed:
                        continue
                    if key not in cfg or cfg[key] in (None, ""):
                        cfg[key] = bool(val) if key == "passive_mode" and isinstance(val, int) else val
                        changed = True

                secret_fields = tuple(cap.secret_fields) if cap is not None else ()
                for field in secret_fields:
                    if cfg.get(field) not in (None, ""):
                        old_val = cfg[field]
                        new_val = self._process_stored_secret(
                            str(old_val), f"connections.{protocol}.options.{field}"
                        )
                        if new_val != old_val:
                            cfg[field] = new_val
                            changed = True
                for key, val in list(cfg.items()):
                    if isinstance(val, str) and is_encrypted(val):
                        self._process_stored_secret(val, f"connections.{protocol}.options.{key}")

                conn.execute(
                    """
                    UPDATE connections SET
                        options_json = ?,
                        password = NULL,
                        private_key = NULL,
                        private_key_path = NULL,
                        passphrase = NULL
                    WHERE id = ?
                    """,
                    (json.dumps(cfg, ensure_ascii=False), row["id"]),
                )

            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'network_proxy_config'"
            ).fetchone()
            if row:
                try:
                    data = json.loads(row["value"])
                except Exception:
                    data = None
                if isinstance(data, dict) and data.get("password"):
                    old_pw = data["password"]
                    new_pw = self._process_stored_secret(old_pw, "network_proxy_config.password")
                    if new_pw != old_pw:
                        data["password"] = new_pw
                        conn.execute(
                            "UPDATE app_settings SET value = ? WHERE key = 'network_proxy_config'",
                            (json.dumps(data, ensure_ascii=False),),
                        )

            nrows = conn.execute("SELECT * FROM notifiers").fetchall()
            for row in nrows:
                try:
                    cfg = json.loads(row["config_json"] or "{}")
                except Exception:
                    cfg = {}
                if not isinstance(cfg, dict):
                    continue
                changed = False
                secret_fields = self._notifier_secret_fields.get(row["channel_type"], ())
                for field in secret_fields:
                    if cfg.get(field):
                        old_val = cfg[field]
                        new_val = self._process_stored_secret(
                            str(old_val), f"notifiers.{row['channel_type']}.{field}"
                        )
                        if new_val != old_val:
                            cfg[field] = new_val
                            changed = True
                for key, val in list(cfg.items()):
                    if isinstance(val, str) and is_encrypted(val):
                        self._process_stored_secret(val, f"notifiers.{row['channel_type']}.{key}")
                if changed:
                    conn.execute(
                        "UPDATE notifiers SET config_json = ? WHERE id = ?",
                        (json.dumps(cfg, ensure_ascii=False), row["id"]),
                    )

    def _encrypt_for_storage(self, value: str | None, label: str) -> str | None:
        if value is None or value == "":
            return value
        secret_registry.register(value)
        if is_encrypted(value):
            return value
        return self.cipher.encrypt(value)

    def _transport_secret_fields(self, protocol: str) -> tuple[str, ...]:
        cap = self._transport_caps.get(protocol)
        return tuple(cap.secret_fields) if cap is not None else ()

    def _decrypt_connection_row(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        raw_options = out.pop("options_json", None)
        cfg = self._parse_config_json(raw_options if raw_options is not None else "{}")
        secret_fields = set(self._transport_secret_fields(str(out.get("protocol", ""))))
        for key, val in list(cfg.items()):
            if isinstance(val, str) and val:
                if key in secret_fields or is_encrypted(val):
                    plain = self.cipher.decrypt(val)
                    cfg[key] = plain
                    if plain:
                        secret_registry.register(plain)
        out["options"] = cfg
        for legacy in (
            "auth_type",
            "password",
            "private_key",
            "private_key_path",
            "passphrase",
            "passive_mode",
            "encoding",
        ):
            out.pop(legacy, None)
        return out

    def _resolve_connection_port(self, protocol: str, port: int | None) -> int:
        if port is not None:
            if not (1 <= int(port) <= 65535):
                raise ValueError("Port must be between 1 and 65535")
            return int(port)
        cap = self._transport_caps.get(protocol)
        if cap is None:
            raise ValueError(f"Cannot resolve default port for unregistered protocol: {protocol}")
        return int(cap.default_port)

    def _encode_connection_options(
        self,
        protocol: str,
        options: dict[str, Any],
        existing_raw_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        secret_fields = set(self._transport_secret_fields(protocol))
        existing = existing_raw_options or {}
        stored: dict[str, Any] = {}
        for key, val in (options or {}).items():
            if key in secret_fields:
                if val is None or val == MASKED_SECRET:
                    old_val = existing.get(key)
                    if old_val not in (None, ""):
                        stored[key] = old_val
                    continue
                if val == "":
                    continue
                stored[key] = self._encrypt_for_storage(
                    str(val), f"connections.{protocol}.options.{key}"
                )
            else:
                stored[key] = val
        for key in secret_fields:
            if key not in (options or {}) and existing.get(key) not in (None, ""):
                stored[key] = existing[key]
        return stored

    # ---------------- App Settings ----------------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.write_tx() as conn:
            conn.execute(
                "INSERT INTO app_settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # ---------------- Network Proxy Config ----------------

    def get_network_proxy_config(self) -> NetworkProxyConfig:
        raw = self.get_setting("network_proxy_config")
        if not raw:
            return NetworkProxyConfig(
                enabled=False,
                host="",
                port=7890,
                default_policy="PROXY",
                rules=default_lan_routing_rules(),
            )
        try:
            data = json.loads(raw)
            pw = data.get("password")
            if pw:
                data["password"] = self.cipher.decrypt(pw)
                if data["password"]:
                    secret_registry.register(data["password"])
            return NetworkProxyConfig(**data)
        except CryptoError:
            raise
        except Exception:
            return NetworkProxyConfig(
                enabled=False,
                host="",
                port=7890,
                default_policy="PROXY",
                rules=default_lan_routing_rules(),
            )

    def save_network_proxy_config(self, incoming: NetworkProxyConfig) -> NetworkProxyConfig:
        existing = self.get_network_proxy_config()
        pw = self._clean_secret_input(incoming.password, existing.password)
        for idx, r in enumerate(incoming.rules):
            if not r.id:
                r.id = f"rule-{idx + 1}-{uuid.uuid4().hex[:6]}"
        if pw:
            secret_registry.register(pw)
        stored_pw = self._encrypt_for_storage(pw, "network_proxy_config.password")
        to_save = incoming.model_copy(update={"password": stored_pw})
        self.set_setting("network_proxy_config", to_save.model_dump_json())
        return incoming.model_copy(update={"password": pw})

    @staticmethod
    def to_network_proxy_response(cfg: NetworkProxyConfig) -> NetworkProxyConfigResponse:
        has_pw = bool(cfg.password)
        return NetworkProxyConfigResponse(
            enabled=cfg.enabled,
            protocol=cfg.protocol,
            host=cfg.host,
            port=cfg.port,
            username=cfg.username,
            has_password=has_pw,
            password_masked=MASKED_SECRET if has_pw else None,
            default_policy=cfg.default_policy,
            rules=cfg.rules,
        )

    # ---------------- Connections & TOFU Host Key Pinning ----------------

    def list_connection_rows(self) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT c.*,
                       (SELECT COUNT(*) FROM jobs j WHERE j.connection_id = c.id) AS referenced_jobs_count
                FROM connections c
                ORDER BY c.name ASC
                """
            ).fetchall()
        return [self._decrypt_connection_row(dict(r)) for r in rows]

    def _get_connection_raw(self, ref: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT c.*,
                       (SELECT COUNT(*) FROM jobs j WHERE j.connection_id = c.id) AS referenced_jobs_count
                FROM connections c
                WHERE c.id = ? OR c.name = ?
                """,
                (ref, ref),
            ).fetchone()
        return dict(row) if row else None

    def get_connection_row(self, ref: str) -> dict[str, Any] | None:
        raw = self._get_connection_raw(ref)
        return self._decrypt_connection_row(raw) if raw else None

    @staticmethod
    def _clean_secret_input(new_val: str | None, existing_val: str | None) -> str | None:
        if new_val is None or new_val == MASKED_SECRET:
            return existing_val
        if new_val == "":
            return None
        return new_val

    def create_connection(self, payload: ConnectionPayload) -> dict[str, Any]:
        now = utc_now_iso()
        cid = str(uuid.uuid4())
        port = self._resolve_connection_port(payload.protocol, payload.port)
        stored_options = self._encode_connection_options(payload.protocol, payload.options)
        with self.write_tx() as conn:
            existing = conn.execute(
                "SELECT id FROM connections WHERE LOWER(name) = LOWER(?)", (payload.name,)
            ).fetchone()
            if existing:
                raise ValueError(f"Connection name '{payload.name}' already exists")
            conn.execute(
                """
                INSERT INTO connections (
                    id, name, protocol, host, port, username,
                    proxy_policy, host_key_type, host_key_base64, host_key_fingerprint,
                    options_json, timeout_seconds, max_concurrent_sessions, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    payload.name,
                    payload.protocol,
                    payload.host,
                    port,
                    payload.username,
                    payload.proxy_policy,
                    payload.host_key_type or None,
                    payload.host_key_base64 or None,
                    payload.host_key_fingerprint or None,
                    json.dumps(stored_options, ensure_ascii=False),
                    payload.timeout_seconds,
                    payload.max_concurrent_sessions,
                    now,
                    now,
                ),
            )
        row = self.get_connection_row(cid)
        assert row is not None
        return row

    def update_connection(self, conn_id: str, payload: ConnectionPayload) -> dict[str, Any]:
        existing_raw = self._get_connection_raw(conn_id)
        if not existing_raw:
            raise KeyError(f"Connection '{conn_id}' not found")
        cid = existing_raw["id"]
        now = utc_now_iso()
        port = self._resolve_connection_port(payload.protocol, payload.port)
        existing_options_raw = self._parse_config_json(existing_raw.get("options_json"))
        stored_options = self._encode_connection_options(
            payload.protocol, payload.options, existing_options_raw
        )

        endpoint_changed = (
            existing_raw["host"].lower() != payload.host.lower()
            or int(existing_raw["port"]) != port
            or payload.protocol != existing_raw["protocol"]
        )
        if payload.host_key_base64:
            hk_type = payload.host_key_type
            hk_b64 = payload.host_key_base64
            hk_fp = payload.host_key_fingerprint
        elif endpoint_changed:
            hk_type = None
            hk_b64 = None
            hk_fp = None
        else:
            hk_type = existing_raw.get("host_key_type")
            hk_b64 = existing_raw.get("host_key_base64")
            hk_fp = existing_raw.get("host_key_fingerprint")

        with self.write_tx() as conn:
            dup = conn.execute(
                "SELECT id FROM connections WHERE LOWER(name) = LOWER(?) AND id != ?",
                (payload.name, cid),
            ).fetchone()
            if dup:
                raise ValueError(f"Connection name '{payload.name}' already exists")
            conn.execute(
                """
                UPDATE connections SET
                    name = ?, protocol = ?, host = ?, port = ?, username = ?,
                    proxy_policy = ?,
                    host_key_type = ?, host_key_base64 = ?, host_key_fingerprint = ?,
                    options_json = ?, timeout_seconds = ?,
                    max_concurrent_sessions = ?, updated_at = ?,
                    password = NULL, private_key = NULL, private_key_path = NULL, passphrase = NULL
                WHERE id = ?
                """,
                (
                    payload.name,
                    payload.protocol,
                    payload.host,
                    port,
                    payload.username,
                    payload.proxy_policy,
                    hk_type,
                    hk_b64,
                    hk_fp,
                    json.dumps(stored_options, ensure_ascii=False),
                    payload.timeout_seconds,
                    payload.max_concurrent_sessions,
                    now,
                    cid,
                ),
            )
        row = self.get_connection_row(cid)
        assert row is not None
        return row

    def pin_connection_host_key(
        self,
        conn_id: str,
        *,
        key_type: str,
        key_base64: str,
        fingerprint: str,
    ) -> None:
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE connections SET
                    host_key_type = ?,
                    host_key_base64 = ?,
                    host_key_fingerprint = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (key_type, key_base64, fingerprint, utc_now_iso(), conn_id),
            )

    def reset_connection_host_key(self, conn_id: str) -> dict[str, Any]:
        existing = self._get_connection_raw(conn_id)
        if not existing:
            raise KeyError(f"Connection '{conn_id}' not found")
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE connections SET
                    host_key_type = NULL,
                    host_key_base64 = NULL,
                    host_key_fingerprint = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (utc_now_iso(), existing["id"]),
            )
        row = self.get_connection_row(existing["id"])
        assert row is not None
        return row

    def delete_connection(self, conn_id: str) -> None:
        existing = self._get_connection_raw(conn_id)
        if not existing:
            raise KeyError(f"Connection '{conn_id}' not found")
        if existing.get("referenced_jobs_count", 0) > 0:
            raise ValueError(
                f"Cannot delete connection '{existing['name']}' because it is referenced by {existing['referenced_jobs_count']} job(s)"
            )
        with self.write_tx() as conn:
            conn.execute("DELETE FROM connections WHERE id = ?", (existing["id"],))

    def to_connection_response(
        self,
        row: dict[str, Any],
        *,
        active_sessions: int = 0,
    ) -> ConnectionResponse:
        secret_fields = set(self._transport_secret_fields(str(row["protocol"])))
        masked_options: dict[str, Any] = {}
        for key, val in (row.get("options") or {}).items():
            if key in secret_fields:
                if val not in (None, ""):
                    masked_options[key] = MASKED_SECRET
            elif isinstance(val, str) and is_encrypted(val):
                masked_options[key] = MASKED_SECRET
            else:
                masked_options[key] = val
        pinned = bool(row.get("host_key_base64"))
        return ConnectionResponse(
            id=row["id"],
            name=row["name"],
            protocol=row["protocol"],
            host=row["host"],
            port=row["port"],
            username=row["username"],
            proxy_policy=row.get("proxy_policy") or "auto",
            host_key_pinned=pinned,
            host_key_type=row.get("host_key_type"),
            host_key_fingerprint=row.get("host_key_fingerprint"),
            options=masked_options,
            timeout_seconds=row["timeout_seconds"],
            max_concurrent_sessions=row["max_concurrent_sessions"],
            active_sessions=active_sessions,
            referenced_jobs_count=int(row.get("referenced_jobs_count", 0)),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ---------------- Notifiers ----------------

    @staticmethod
    def _parse_config_json(raw: str | None) -> dict[str, Any]:
        try:
            data = json.loads(raw or "{}")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def create_notifier(self, payload: NotifierPayload, secret_fields: tuple[str, ...]) -> dict[str, Any]:
        now = utc_now_iso()
        nid = str(uuid.uuid4())
        stored_cfg: dict[str, Any] = {}
        for key, val in payload.config.items():
            if key in secret_fields:
                if val is None or val == "":
                    continue
                stored_cfg[key] = self._encrypt_for_storage(
                    str(val), f"notifiers.{payload.channel_type}.{key}"
                )
            else:
                stored_cfg[key] = val
        with self.write_tx() as conn:
            dup = conn.execute(
                "SELECT id FROM notifiers WHERE LOWER(name) = LOWER(?)", (payload.name,)
            ).fetchone()
            if dup:
                raise ValueError(f"Notifier name '{payload.name}' already exists")
            conn.execute(
                """
                INSERT INTO notifiers (id, name, channel_type, enabled, config_json, proxy_policy, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    nid,
                    payload.name,
                    payload.channel_type,
                    int(payload.enabled),
                    json.dumps(stored_cfg, ensure_ascii=False),
                    payload.proxy_policy,
                    now,
                    now,
                ),
            )
        row = self.get_notifier_row_raw(nid)
        assert row is not None
        return row

    def update_notifier(
        self, notifier_ref: str, payload: NotifierPayload, secret_fields: tuple[str, ...]
    ) -> dict[str, Any]:
        existing = self.get_notifier_row_raw(notifier_ref)
        if not existing:
            raise KeyError(f"Notifier '{notifier_ref}' not found")
        nid = existing["id"]
        existing_cfg = self._parse_config_json(existing["config_json"])
        existing_secret_fields = self._notifier_secret_fields.get(
            existing["channel_type"], secret_fields
        )
        stored_cfg: dict[str, Any] = {}
        for key, val in payload.config.items():
            if key in secret_fields:
                if val is None or val == MASKED_SECRET:
                    old_val = existing_cfg.get(key)
                    if old_val:
                        stored_cfg[key] = old_val
                elif val == "":
                    continue
                else:
                    stored_cfg[key] = self._encrypt_for_storage(
                        str(val), f"notifiers.{payload.channel_type}.{key}"
                    )
            else:
                stored_cfg[key] = val
        if payload.channel_type == existing["channel_type"]:
            for key in existing_secret_fields:
                if key not in secret_fields and existing_cfg.get(key):
                    stored_cfg[key] = existing_cfg[key]
        with self.write_tx() as conn:
            dup = conn.execute(
                "SELECT id FROM notifiers WHERE LOWER(name) = LOWER(?) AND id != ?",
                (payload.name, nid),
            ).fetchone()
            if dup:
                raise ValueError(f"Notifier name '{payload.name}' already exists")
            conn.execute(
                """
                UPDATE notifiers SET
                    name = ?, channel_type = ?, enabled = ?, config_json = ?,
                    proxy_policy = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    payload.name,
                    payload.channel_type,
                    int(payload.enabled),
                    json.dumps(stored_cfg, ensure_ascii=False),
                    payload.proxy_policy,
                    utc_now_iso(),
                    nid,
                ),
            )
        row = self.get_notifier_row_raw(nid)
        assert row is not None
        return row

    def list_notifier_rows_raw(self) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT * FROM notifiers ORDER BY name ASC").fetchall()
        return [dict(r) for r in rows]

    def get_notifier_row_raw(self, ref: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM notifiers WHERE id = ? OR name = ?", (ref, ref)
            ).fetchone()
        return dict(row) if row else None

    def delete_notifier(self, ref: str) -> None:
        existing = self.get_notifier_row_raw(ref)
        if not existing:
            raise KeyError(f"Notifier '{ref}' not found")
        with self.write_tx() as conn:
            conn.execute("DELETE FROM notifiers WHERE id = ?", (existing["id"],))

    def decrypt_notifier_config(
        self, row: dict[str, Any], secret_fields: tuple[str, ...]
    ) -> dict[str, Any]:
        cfg = self._parse_config_json(row.get("config_json"))
        for key, val in list(cfg.items()):
            if isinstance(val, str) and val:
                if key in secret_fields or is_encrypted(val):
                    plain = self.cipher.decrypt(val)
                    cfg[key] = plain
                    if plain:
                        secret_registry.register(plain)
        return cfg

    def to_notifier_response(
        self, row: dict[str, Any], secret_fields: tuple[str, ...]
    ) -> dict[str, Any]:
        cfg = self._parse_config_json(row.get("config_json"))
        masked: dict[str, Any] = {}
        for key, val in cfg.items():
            if key in secret_fields:
                if val:
                    masked[key] = MASKED_SECRET
            elif isinstance(val, str) and is_encrypted(val):
                masked[key] = MASKED_SECRET
            else:
                masked[key] = val
        return {
            "id": row["id"],
            "name": row["name"],
            "channel_type": row["channel_type"],
            "enabled": bool(row["enabled"]),
            "config": masked,
            "proxy_policy": row.get("proxy_policy") or "auto",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # ---------------- Jobs & Directory Rules ----------------

    def _resolve_connection_id(self, conn: sqlite3.Connection, ref: str) -> str:
        row = conn.execute(
            "SELECT id FROM connections WHERE id = ? OR name = ?", (ref, ref)
        ).fetchone()
        if not row:
            raise ValueError(f"Referenced connection '{ref}' does not exist")
        return row["id"]

    def _load_rules_for_job(self, conn: sqlite3.Connection, job_id: str) -> list[DirectoryRuleResponse]:
        rows = conn.execute(
            """
            SELECT r.*,
                   (SELECT COUNT(*) FROM download_records dr WHERE dr.job_id = r.job_id AND dr.rule_id = r.id) AS dedup_count
            FROM directory_rules r
            WHERE r.job_id = ?
            ORDER BY r.sort_order ASC, r.rowid ASC
            """,
            (job_id,),
        ).fetchall()
        result: list[DirectoryRuleResponse] = []
        for r in rows:
            payload = DirectoryRulePayload(
                id=r["id"],
                name=r["name"],
                enabled=bool(r["enabled"]),
                remote_path=r["remote_path"],
                target_subdir=r["target_subdir"] or "",
                recursive=bool(r["recursive"]),
                exclude_dirs=json.loads(r["exclude_dirs_json"] or "[]"),
                time_filter=TimeFilterConfig(**json.loads(r["time_filter_json"] or '{"mode":"none"}')),
                include=json.loads(r["include_json"] or "[]"),
                exclude=json.loads(r["exclude_json"] or "[]"),
                min_file_size=r["min_file_size"],
                max_file_size=r["max_file_size"],
                delete_remote_after_download=bool(r["delete_remote_after_download"]),
            )
            payload_dump = payload.model_dump()
            payload_dump.pop("id", None)
            result.append(
                DirectoryRuleResponse(
                    **payload_dump,
                    id=r["id"],
                    job_id=r["job_id"],
                    sort_order=r["sort_order"],
                    effective_target_subdir=payload.compute_effective_target_subdir(),
                    dedup_records_count=int(r["dedup_count"]),
                    last_run_at=r["last_run_at"],
                    last_status=r["last_status"],
                    last_downloaded_count=int(r["last_downloaded_count"] or 0),
                    last_error=r["last_error"],
                )
            )
        return result

    def _path_policy(self, default_download_dir: Path) -> DownloadPathPolicy:
        if self._settings is not None:
            return self._settings.download_path_policy()
        return DownloadPathPolicy.from_download_dir(default_download_dir)

    def _effective_target_root_str(
        self, target_root: str | None, default_download_dir: Path
    ) -> str:
        """Resolve for display; legacy rows with illegal paths must stay readable."""
        if target_root:
            try:
                return str(self._path_policy(default_download_dir).resolve_target_root(target_root))
            except ValueError:
                try:
                    return str(Path(target_root).resolve())
                except (OSError, ValueError):
                    return target_root
        try:
            return str(default_download_dir)
        except Exception:
            return str(default_download_dir)

    def _validate_job_paths(
        self, payload: JobPayload, default_download_dir: Path
    ) -> None:
        self._path_policy(default_download_dir).validate_job(
            payload.target_root, payload.directory_rules
        )

    def _row_to_job_response(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        default_download_dir: Path,
        is_running: bool = False,
        next_run_at: str | None = None,
    ) -> JobResponse:
        exec_cfg = JobExecutionConfig(**json.loads(row["execution_json"]))
        rules = self._load_rules_for_job(conn, row["id"])
        eff_root = self._effective_target_root_str(row["target_root"], default_download_dir)
        return JobResponse(
            id=row["id"],
            name=row["name"],
            enabled=bool(row["enabled"]),
            run_on_startup=bool(row["run_on_startup"]),
            schedule=row["schedule"],
            connection_id=row["connection_id"],
            connection_ref=row["connection_name"],
            connection_protocol=row["connection_protocol"],
            connection_host=f"{row['connection_host']}:{row['connection_port']}",
            target_root=row["target_root"],
            effective_target_root=eff_root,
            execution=exec_cfg,
            directory_rules=rules,
            is_running=is_running,
            next_run_at=next_run_at,
            last_run_at=row["last_run_at"],
            last_success_at=row["last_success_at"],
            last_failure_at=row["last_failure_at"],
            last_status=row["last_status"],
            last_error=row["last_error"],
            total_downloaded=int(row["total_downloaded"] or 0),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def list_jobs(self, default_download_dir: Path) -> list[JobResponse]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT j.*,
                       c.name AS connection_name,
                       c.protocol AS connection_protocol,
                       c.host AS connection_host,
                       c.port AS connection_port
                FROM jobs j
                JOIN connections c ON c.id = j.connection_id
                ORDER BY j.name ASC
                """
            ).fetchall()
            return [self._row_to_job_response(conn, r, default_download_dir) for r in rows]

    def get_job(self, ref: str, default_download_dir: Path) -> JobResponse | None:
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT j.*,
                       c.name AS connection_name,
                       c.protocol AS connection_protocol,
                       c.host AS connection_host,
                       c.port AS connection_port
                FROM jobs j
                JOIN connections c ON c.id = j.connection_id
                WHERE j.id = ? OR j.name = ?
                """,
                (ref, ref),
            ).fetchone()
            if not row:
                return None
            return self._row_to_job_response(conn, row, default_download_dir)

    def create_job(self, payload: JobPayload, default_download_dir: Path) -> JobResponse:
        self._validate_job_paths(payload, default_download_dir)
        now = utc_now_iso()
        job_id = str(uuid.uuid4())
        with self.write_tx() as conn:
            dup = conn.execute(
                "SELECT id FROM jobs WHERE LOWER(name) = LOWER(?)", (payload.name,)
            ).fetchone()
            if dup:
                raise ValueError(f"Job name '{payload.name}' already exists")
            conn_id = self._resolve_connection_id(conn, payload.connection_ref)
            conn.execute(
                """
                INSERT INTO jobs (
                    id, name, enabled, run_on_startup, schedule, connection_id, target_root,
                    execution_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    payload.name,
                    int(payload.enabled),
                    int(payload.run_on_startup),
                    payload.schedule,
                    conn_id,
                    payload.target_root,
                    payload.execution.model_dump_json(),
                    now,
                    now,
                ),
            )
            self._sync_rules_tx(conn, job_id, payload.directory_rules)
        job = self.get_job(job_id, default_download_dir)
        assert job is not None
        return job

    def _sync_rules_tx(
        self,
        conn: sqlite3.Connection,
        job_id: str,
        rules: list[DirectoryRulePayload],
    ) -> None:
        existing_rows = conn.execute(
            "SELECT id, name FROM directory_rules WHERE job_id = ?", (job_id,)
        ).fetchall()
        by_id = {r["id"]: r["id"] for r in existing_rows}
        by_name = {r["name"].lower(): r["id"] for r in existing_rows}

        keep_ids: set[str] = set()
        for rule in rules:
            rid = None
            if rule.id and rule.id in by_id:
                rid = rule.id
            elif rule.name.lower() in by_name:
                rid = by_name[rule.name.lower()]
            if not rid or rid in keep_ids:
                rid = str(uuid.uuid4())
            keep_ids.add(rid)

        for old_id in list(by_id.keys()):
            if old_id not in keep_ids:
                conn.execute("DELETE FROM directory_rules WHERE id = ?", (old_id,))
                conn.execute(
                    "DELETE FROM download_records WHERE job_id = ? AND rule_id = ?",
                    (job_id, old_id),
                )

        for rid in keep_ids:
            if rid in by_id:
                conn.execute(
                    "UPDATE directory_rules SET name = ? WHERE id = ?",
                    (f"__tmp_{rid}", rid),
                )

        used_ids: set[str] = set()
        for idx, rule in enumerate(rules):
            rid = None
            if rule.id and rule.id in by_id and rule.id not in used_ids:
                rid = rule.id
            elif rule.name.lower() in by_name and by_name[rule.name.lower()] not in used_ids:
                rid = by_name[rule.name.lower()]
            if not rid:
                rid = str(uuid.uuid4())
            used_ids.add(rid)

            if rid in by_id:
                conn.execute(
                    """
                    UPDATE directory_rules SET
                        sort_order = ?, name = ?, enabled = ?, remote_path = ?,
                        target_subdir = ?, recursive = ?, exclude_dirs_json = ?,
                        time_filter_json = ?, include_json = ?, exclude_json = ?,
                        min_file_size = ?, max_file_size = ?, delete_remote_after_download = ?
                    WHERE id = ?
                    """,
                    (
                        idx,
                        rule.name,
                        int(rule.enabled),
                        rule.remote_path,
                        rule.target_subdir,
                        int(rule.recursive),
                        json.dumps(rule.exclude_dirs, ensure_ascii=False),
                        rule.time_filter.model_dump_json(),
                        json.dumps(rule.include, ensure_ascii=False),
                        json.dumps(rule.exclude, ensure_ascii=False),
                        rule.min_file_size,
                        rule.max_file_size,
                        int(rule.delete_remote_after_download),
                        rid,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO directory_rules (
                        id, job_id, sort_order, name, enabled, remote_path,
                        target_subdir, recursive, exclude_dirs_json, time_filter_json,
                        include_json, exclude_json, min_file_size, max_file_size,
                        delete_remote_after_download
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rid,
                        job_id,
                        idx,
                        rule.name,
                        int(rule.enabled),
                        rule.remote_path,
                        rule.target_subdir,
                        int(rule.recursive),
                        json.dumps(rule.exclude_dirs, ensure_ascii=False),
                        rule.time_filter.model_dump_json(),
                        json.dumps(rule.include, ensure_ascii=False),
                        json.dumps(rule.exclude, ensure_ascii=False),
                        rule.min_file_size,
                        rule.max_file_size,
                        int(rule.delete_remote_after_download),
                    ),
                )

    def update_job(self, job_ref: str, payload: JobPayload, default_download_dir: Path) -> JobResponse:
        existing = self.get_job(job_ref, default_download_dir)
        if not existing:
            raise KeyError(f"Job '{job_ref}' not found")
        self._validate_job_paths(payload, default_download_dir)
        job_id = existing.id
        now = utc_now_iso()
        with self.write_tx() as conn:
            dup = conn.execute(
                "SELECT id FROM jobs WHERE LOWER(name) = LOWER(?) AND id != ?",
                (payload.name, job_id),
            ).fetchone()
            if dup:
                raise ValueError(f"Job name '{payload.name}' already exists")
            conn_id = self._resolve_connection_id(conn, payload.connection_ref)
            conn.execute(
                """
                UPDATE jobs SET
                    name = ?, enabled = ?, run_on_startup = ?, schedule = ?, connection_id = ?,
                    target_root = ?, execution_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    payload.name,
                    int(payload.enabled),
                    int(payload.run_on_startup),
                    payload.schedule,
                    conn_id,
                    payload.target_root,
                    payload.execution.model_dump_json(),
                    now,
                    job_id,
                ),
            )
            self._sync_rules_tx(conn, job_id, payload.directory_rules)
        updated = self.get_job(job_id, default_download_dir)
        assert updated is not None
        return updated

    def set_job_enabled(self, job_ref: str, enabled: bool, default_download_dir: Path) -> JobResponse:
        existing = self.get_job(job_ref, default_download_dir)
        if not existing:
            raise KeyError(f"Job '{job_ref}' not found")
        with self.write_tx() as conn:
            conn.execute(
                "UPDATE jobs SET enabled = ?, updated_at = ? WHERE id = ?",
                (int(enabled), utc_now_iso(), existing.id),
            )
        updated = self.get_job(existing.id, default_download_dir)
        assert updated is not None
        return updated

    def delete_job(self, job_ref: str, default_download_dir: Path) -> None:
        existing = self.get_job(job_ref, default_download_dir)
        if not existing:
            raise KeyError(f"Job '{job_ref}' not found")
        with self.write_tx() as conn:
            conn.execute("DELETE FROM download_records WHERE job_id = ?", (existing.id,))
            conn.execute("DELETE FROM jobs WHERE id = ?", (existing.id,))
            conn.execute(
                "DELETE FROM notification_states WHERE job_id = ?", (existing.id,)
            )

    # ---------------- Deduplication State ----------------

    def load_rule_dedup(self, *, job_id: str, rule_id: str, remote_host: str) -> RuleDedupSnapshot:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT remote_path, filename, size, mtime, digest
                FROM download_records
                WHERE job_id = ? AND rule_id = ? AND remote_host = ?
                """,
                (job_id, rule_id, remote_host),
            ).fetchall()
        meta: set[tuple[str, str, int, int]] = set()
        digests: set[tuple[int, str]] = set()
        for r in rows:
            meta.add((r["remote_path"], r["filename"], int(r["size"]), int(r["mtime"])))
            digests.add((int(r["size"]), r["digest"]))
        return RuleDedupSnapshot(meta_keys=meta, digest_keys=digests)

    def check_metadata_downloaded(
        self,
        *,
        job_id: str,
        rule_id: str,
        remote_host: str,
        remote_dir: str,
        filename: str,
        mtime: int,
        size: int,
    ) -> bool:
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM download_records
                WHERE job_id = ? AND rule_id = ? AND remote_host = ?
                  AND remote_path = ? AND filename = ? AND mtime = ? AND size = ?
                LIMIT 1
                """,
                (job_id, rule_id, remote_host, remote_dir, filename, mtime, size),
            ).fetchone()
        return row is not None

    def check_digest_exists(
        self,
        *,
        job_id: str,
        rule_id: str,
        remote_host: str,
        size: int,
        digest: str,
    ) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT local_path, remote_path, filename, mtime
                FROM download_records
                WHERE job_id = ? AND rule_id = ? AND remote_host = ?
                  AND size = ? AND digest = ?
                LIMIT 1
                """,
                (job_id, rule_id, remote_host, size, digest),
            ).fetchone()
        return dict(row) if row else None

    def record_download(
        self,
        *,
        job_id: str,
        rule_id: str,
        remote_host: str,
        remote_dir: str,
        filename: str,
        mtime: int,
        size: int,
        digest: str,
        local_path: str,
    ) -> None:
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO download_records (
                    job_id, rule_id, remote_host, remote_path, filename,
                    mtime, size, digest, local_path, downloaded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    rule_id,
                    remote_host,
                    remote_dir,
                    filename,
                    mtime,
                    size,
                    digest,
                    local_path,
                    utc_now_iso(),
                ),
            )

    def reset_rule_dedup(self, job_id: str, rule_id: str) -> int:
        with self.write_tx() as conn:
            cur = conn.execute(
                "DELETE FROM download_records WHERE job_id = ? AND rule_id = ?",
                (job_id, rule_id),
            )
            return cur.rowcount

    # ---------------- Notification Cooldown State ----------------

    def get_notification_state(self, job_id: str, event_type: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM notification_states WHERE job_id = ? AND event_type = ?",
                (job_id, event_type),
            ).fetchone()
        return dict(row) if row else None

    def upsert_notification_state(
        self,
        job_id: str,
        event_type: str,
        *,
        last_fingerprint: str | None,
        last_sent_at: str | None,
        in_failure: bool,
    ) -> None:
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO notification_states (job_id, event_type, last_fingerprint, last_sent_at, in_failure)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(job_id, event_type) DO UPDATE SET
                    last_fingerprint = excluded.last_fingerprint,
                    last_sent_at = excluded.last_sent_at,
                    in_failure = excluded.in_failure
                """,
                (job_id, event_type, last_fingerprint, last_sent_at, int(in_failure)),
            )

    def clear_notification_state(self, job_id: str, event_type: str) -> None:
        with self.write_tx() as conn:
            conn.execute(
                "DELETE FROM notification_states WHERE job_id = ? AND event_type = ?",
                (job_id, event_type),
            )

    # ---------------- Execution Runs & Persisted Logs ----------------

    def recover_interrupted_runs(self) -> tuple[int, int]:
        """Reconcile runs and jobs left in 'running' by an unclean shutdown."""
        now = utc_now_iso()
        with self.write_tx() as conn:
            runs = conn.execute(
                """
                UPDATE job_runs SET
                    status = 'failed', finished_at = ?, error_message = ?
                WHERE status = 'running'
                """,
                (now, INTERRUPTED_BY_RESTART_MESSAGE),
            )
            jobs = conn.execute(
                """
                UPDATE jobs SET
                    last_status = ?, last_failure_at = ?, last_error = ?
                WHERE last_status = ?
                """,
                (JOB_STATUS_FAILED, now, INTERRUPTED_BY_RESTART_MESSAGE, JOB_STATUS_RUNNING),
            )
        return runs.rowcount, jobs.rowcount

    def create_job_run(
        self,
        *,
        job_id: str,
        job_name: str,
        trigger_type: str,
        rule_id: str | None = None,
        rule_name: str | None = None,
    ) -> str:
        run_id = str(uuid.uuid4())
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO job_runs (
                    id, job_id, job_name, rule_id, rule_name,
                    trigger_type, status, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?)
                """,
                (run_id, job_id, job_name, rule_id, rule_name, trigger_type, now),
            )
            conn.execute(
                "UPDATE jobs SET last_run_at = ?, last_status = ? WHERE id = ?",
                (now, JOB_STATUS_RUNNING, job_id),
            )
        return run_id

    def finish_job_run(
        self,
        run_id: str,
        *,
        job_id: str,
        status: str,
        scanned_files: int,
        downloaded_files: int,
        downloaded_bytes: int,
        skipped_files: int,
        failed_files: int,
        pruned_dirs: int,
        error_message: str | None,
        summary: dict[str, Any],
    ) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE job_runs SET
                    status = ?, finished_at = ?, scanned_files = ?,
                    downloaded_files = ?, downloaded_bytes = ?, skipped_files = ?,
                    failed_files = ?, pruned_dirs = ?, error_message = ?, summary_json = ?
                WHERE id = ?
                """,
                (
                    status,
                    now,
                    scanned_files,
                    downloaded_files,
                    downloaded_bytes,
                    skipped_files,
                    failed_files,
                    pruned_dirs,
                    error_message,
                    json.dumps(summary, ensure_ascii=False),
                    run_id,
                ),
            )
            if status == JOB_STATUS_SUCCESS:
                conn.execute(
                    """
                    UPDATE jobs SET
                        last_status = ?, last_success_at = ?, last_error = NULL,
                        total_downloaded = total_downloaded + ?
                    WHERE id = ?
                    """,
                    (status, now, downloaded_files, job_id),
                )
            elif status == JOB_STATUS_PAUSED:
                conn.execute(
                    """
                    UPDATE jobs SET
                        last_status = ?, last_error = NULL, total_downloaded = total_downloaded + ?
                    WHERE id = ?
                    """,
                    (status, downloaded_files, job_id),
                )
            elif status == JOB_STATUS_CANCELLED:
                conn.execute(
                    """
                    UPDATE jobs SET
                        last_status = ?, last_error = ?, total_downloaded = total_downloaded + ?
                    WHERE id = ?
                    """,
                    (status, error_message or "Cancelled by user", downloaded_files, job_id),
                )
            elif status == "skipped_locked":
                pass
            else:
                conn.execute(
                    """
                    UPDATE jobs SET
                        last_status = ?, last_failure_at = ?, last_error = ?,
                        total_downloaded = total_downloaded + ?
                    WHERE id = ?
                    """,
                    (status, now, error_message, downloaded_files, job_id),
                )

    def update_rule_run_status(
        self,
        rule_id: str,
        *,
        status: str,
        downloaded_count: int,
        error_message: str | None = None,
    ) -> None:
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE directory_rules SET
                    last_run_at = ?, last_status = ?,
                    last_downloaded_count = ?, last_error = ?
                WHERE id = ?
                """,
                (utc_now_iso(), status, downloaded_count, error_message, rule_id),
            )

    def list_job_runs(
        self,
        *,
        job_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            if job_id:
                rows = conn.execute(
                    "SELECT * FROM job_runs WHERE job_id = ? ORDER BY started_at DESC LIMIT ?",
                    (job_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM job_runs ORDER BY started_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["summary"] = json.loads(d.pop("summary_json") or "{}")
            out.append(d)
        return out

    def append_log_entry(self, entry: dict[str, Any]) -> None:
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO run_logs (
                        timestamp, level, logger, job_id, job_name,
                        rule_id, rule_name, run_id, message
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry["timestamp"],
                        entry["level"],
                        entry.get("logger"),
                        entry.get("job_id"),
                        entry.get("job_name"),
                        entry.get("rule_id"),
                        entry.get("rule_name"),
                        entry.get("run_id"),
                        entry["message"],
                    ),
                )
                self._log_counter += 1
                if self._log_counter % 500 == 0:
                    conn.execute(
                        """
                        DELETE FROM run_logs
                        WHERE id NOT IN (
                            SELECT id FROM run_logs ORDER BY id DESC LIMIT 50000
                        )
                        """
                    )
                conn.commit()
            finally:
                conn.close()

    def query_logs(
        self,
        *,
        job_id: str | None = None,
        rule_id: str | None = None,
        run_id: str | None = None,
        level: str | None = None,
        search: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if job_id:
            clauses.append("job_id = ?")
            params.append(job_id)
        if rule_id:
            clauses.append("rule_id = ?")
            params.append(rule_id)
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        if level:
            lvl = level.strip().upper()
            if lvl == "WARN":
                lvl = "WARNING"
            clauses.append("level = ?")
            params.append(lvl)
        if search:
            clauses.append("message LIKE ?")
            params.append(f"%{search.strip()}%")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(min(max(limit, 1), 2000))
        with self.read_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM run_logs {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        items = [dict(r) for r in rows]
        items.reverse()
        return items

    def get_overview_stats(self) -> dict[str, Any]:
        with self.read_conn() as conn:
            conn_count = conn.execute("SELECT COUNT(*) AS c FROM connections").fetchone()["c"]
            job_row = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS enabled_count
                FROM jobs
                """
            ).fetchone()
            dedup_count = conn.execute("SELECT COUNT(*) AS c FROM download_records").fetchone()["c"]
            runs_row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS success_runs,
                    SUM(CASE WHEN status IN ('failed', 'partial') THEN 1 ELSE 0 END) AS failed_runs,
                    SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END) AS cancelled_runs,
                    COALESCE(SUM(downloaded_files), 0) AS total_files,
                    COALESCE(SUM(downloaded_bytes), 0) AS total_bytes
                FROM job_runs
                """
            ).fetchone()
        return {
            "connections_count": int(conn_count or 0),
            "jobs_total": int(job_row["total"] or 0),
            "jobs_enabled": int(job_row["enabled_count"] or 0),
            "dedup_records_total": int(dedup_count or 0),
            "success_runs": int(runs_row["success_runs"] or 0),
            "failed_runs": int(runs_row["failed_runs"] or 0),
            "cancelled_runs": int(runs_row["cancelled_runs"] or 0),
            "downloaded_files_total": int(runs_row["total_files"] or 0),
            "downloaded_bytes_total": int(runs_row["total_bytes"] or 0),
        }
