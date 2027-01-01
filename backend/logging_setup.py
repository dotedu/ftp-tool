"""Logging subsystem with stdout + rotating file + SQLite persistence + SSE broadcast + secret redaction."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import sys
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class LogContext:
    job_id: str | None = None
    job_name: str | None = None
    rule_id: str | None = None
    rule_name: str | None = None
    run_id: str | None = None


_log_ctx_var: contextvars.ContextVar[LogContext] = contextvars.ContextVar(
    "fileflow_log_ctx", default=LogContext()
)


class log_context_scope:
    """Context manager attaching Job/Rule/Run identifiers to all emitted logs in scope."""

    def __init__(
        self,
        *,
        job_id: str | None = None,
        job_name: str | None = None,
        rule_id: str | None = None,
        rule_name: str | None = None,
        run_id: str | None = None,
    ) -> None:
        cur = _log_ctx_var.get()
        self._next = LogContext(
            job_id=job_id if job_id is not None else cur.job_id,
            job_name=job_name if job_name is not None else cur.job_name,
            rule_id=rule_id if rule_id is not None else cur.rule_id,
            rule_name=rule_name if rule_name is not None else cur.rule_name,
            run_id=run_id if run_id is not None else cur.run_id,
        )
        self._token: contextvars.Token[LogContext] | None = None

    def __enter__(self) -> LogContext:
        self._token = _log_ctx_var.set(self._next)
        return self._next

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._token is not None:
            _log_ctx_var.reset(self._token)


_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|passphrase|secret|api_token|auth_token|private_key)\s*([:=])\s*(['\"]?)([^\s,'\";]+)\3"
)
_FTP_PASS_CMD_RE = re.compile(r"(?i)\bPASS\s+\S+")


class SecretRegistry:
    """Thread-safe registry of runtime secrets that must never appear in logs."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._secrets: set[str] = set()

    def register(self, *values: str | None) -> None:
        with self._lock:
            for val in values:
                if val and len(val.strip()) >= 3:
                    self._secrets.add(val.strip())
                    for line in val.splitlines():
                        s = line.strip()
                        if len(s) >= 12 and not s.startswith("-----"):
                            self._secrets.add(s)

    def redact(self, text: str) -> str:
        if not text:
            return text
        out = _PRIVATE_KEY_RE.sub("[REDACTED PRIVATE KEY]", text)
        out = _FTP_PASS_CMD_RE.sub("PASS [REDACTED]", out)
        out = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", out)
        with self._lock:
            ordered = sorted(self._secrets, key=len, reverse=True)
        for secret in ordered:
            if secret in out:
                out = out.replace(secret, "[REDACTED]")
        return out


secret_registry = SecretRegistry()


class SecretRedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ctx = getattr(record, "ff_ctx", None) or _log_ctx_var.get()
        prefix_parts = []
        if ctx.job_name:
            prefix_parts.append(f"job={ctx.job_name}")
        if ctx.rule_name:
            prefix_parts.append(f"rule={ctx.rule_name}")
        if ctx.run_id:
            prefix_parts.append(f"run={ctx.run_id[:8]}")
        ctx_tag = f" [{' '.join(prefix_parts)}]" if prefix_parts else ""

        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S.%f"
        )[:-3] + "Z"
        msg = record.getMessage()
        if record.exc_info:
            msg = f"{msg}\n{self.formatException(record.exc_info)}"
        raw = f"{ts} [{record.levelname:<5}] {record.name}{ctx_tag}: {msg}"
        return secret_registry.redact(raw)


class SSELogBroadcaster:
    """In-memory ring buffer + async pub/sub broadcaster for real-time Web UI log streaming."""

    def __init__(self, max_history: int = 500) -> None:
        self._lock = threading.Lock()
        self._history: deque[dict[str, Any]] = deque(maxlen=max_history)
        self._subscribers: set[ tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]] ] = set()
        self._db_sink: Callable[[dict[str, Any]], None] | None = None

    def set_db_sink(self, sink: Callable[[dict[str, Any]], None] | None) -> None:
        self._db_sink = sink

    def publish(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._history.append(entry)
            subs = list(self._subscribers)
        if self._db_sink is not None:
            try:
                self._db_sink(entry)
            except Exception:
                pass
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(self._push_nowait, queue, entry)
            except RuntimeError:
                pass

    @staticmethod
    def _push_nowait(queue: asyncio.Queue[dict[str, Any]], entry: dict[str, Any]) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(entry)
        except asyncio.QueueFull:
            pass

    def recent(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._history)
        return items[-limit:]

    def subscribe(self) -> tuple[asyncio.Queue[dict[str, Any]], Callable[[], None]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=250)
        item = (loop, queue)
        with self._lock:
            self._subscribers.add(item)

        def _unsubscribe() -> None:
            with self._lock:
                self._subscribers.discard(item)

        return queue, _unsubscribe


log_broadcaster = SSELogBroadcaster()


class BroadcastAndPersistenceHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(("uvicorn.access", "httpcore", "httpx")):
            return
        try:
            ctx = getattr(record, "ff_ctx", None) or _log_ctx_var.get()
            msg = record.getMessage()
            if record.exc_info and self.formatter:
                msg = f"{msg}\n{self.formatter.formatException(record.exc_info)}"
            clean_msg = secret_registry.redact(msg)
            ts = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat()
            entry = {
                "timestamp": ts,
                "level": record.levelname,
                "logger": record.name,
                "job_id": ctx.job_id,
                "job_name": ctx.job_name,
                "rule_id": ctx.rule_id,
                "rule_name": ctx.rule_name,
                "run_id": ctx.run_id,
                "message": clean_msg,
            }
            log_broadcaster.publish(entry)
        except Exception:
            pass


_LEVEL_MAP = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warn": logging.WARNING,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}

_configured_file_handler: RotatingFileHandler | None = None
_setup_lock = threading.RLock()


def parse_log_level(level_name: str) -> int:
    return _LEVEL_MAP.get(level_name.strip().lower(), logging.INFO)


def setup_logging(
    *,
    log_file: Path,
    level_name: str = "info",
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
) -> None:
    global _configured_file_handler
    log_file.parent.mkdir(parents=True, exist_ok=True)
    level = parse_log_level(level_name)

    # Serialize reconfigure so concurrent lifespan starts can never double-add handlers
    # (which would print every record twice) or leave stale closed handlers behind.
    with _setup_lock:
        root = logging.getLogger()
        for h in list(root.handlers):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        fileflow_logger = logging.getLogger("fileflow")
        for h in list(fileflow_logger.handlers):
            fileflow_logger.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        fileflow_logger.propagate = True

        formatter = SecretRedactingFormatter()

        stdout_handler = logging.StreamHandler(sys.stdout)
        stdout_handler.setFormatter(formatter)

        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        _configured_file_handler = file_handler

        broadcast_handler = BroadcastAndPersistenceHandler()
        broadcast_handler.setFormatter(formatter)

        root.setLevel(level)
        root.addHandler(stdout_handler)
        root.addHandler(file_handler)
        root.addHandler(broadcast_handler)

        # Keep paramiko transport quiet unless debug is requested, and never leak key material
        logging.getLogger("paramiko").setLevel(
            logging.INFO if level == logging.DEBUG else logging.WARNING
        )
        logging.getLogger("apscheduler").setLevel(
            logging.INFO if level <= logging.INFO else logging.WARNING
        )


def set_runtime_log_level(level_name: str) -> str:
    normalized = level_name.strip().lower()
    if normalized == "warning":
        normalized = "warn"
    if normalized not in ("debug", "info", "warn", "error"):
        raise ValueError(f"Unsupported log level: {level_name}")
    level = parse_log_level(normalized)
    root = logging.getLogger()
    root.setLevel(level)
    logging.getLogger("paramiko").setLevel(
        logging.INFO if level == logging.DEBUG else logging.WARNING
    )
    return normalized
