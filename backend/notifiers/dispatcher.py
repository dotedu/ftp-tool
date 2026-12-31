"""Asynchronous notification dispatcher with per-run aggregation, failure cooldown, and recovery notices."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
import queue
import threading
from typing import TYPE_CHECKING, Any

from ..contracts import NotificationEventType, RegistryError
from ..dialers.base import DialerRegistry
from .base import NotificationEvent, NotifierRegistry
from .http import NotifierHttpClient

if TYPE_CHECKING:
    from ..db import Database
    from ..settings import Settings

logger = logging.getLogger("fileflow.notifier.dispatcher")

HIGH_PRIORITY_EVENTS = frozenset(
    {NotificationEventType.HOST_KEY_MISMATCH, NotificationEventType.LOW_DISK}
)
FAILED_EVENT = NotificationEventType.JOB_FAILED
RECOVERED_EVENT = NotificationEventType.JOB_RECOVERED
NEW_FILES_EVENT = NotificationEventType.NEW_FILES_SYNCED


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


class NotificationDispatcher:
    def __init__(
        self,
        *,
        db: "Database",
        registry: NotifierRegistry,
        dialers: DialerRegistry,
        settings: "Settings",
        cooldown_default_minutes: int = 360,
    ) -> None:
        self.db = db
        self.registry = registry
        self.dialers = dialers
        self.settings = settings
        self._cooldown_default = cooldown_default_minutes
        self._queue: "queue.Queue[NotificationEvent | None]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._state_lock = threading.Lock()

    def start(self) -> None:
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._worker_loop, name="ff-notifier-dispatcher", daemon=True
            )
            self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        with self._start_lock:
            thread = self._thread
            self._thread = None
        if thread is None or not thread.is_alive():
            return
        self._queue.put(None)
        thread.join(timeout=timeout)

    def emit(self, event: NotificationEvent) -> None:
        self.start()
        self._queue.put(event)

    def flush(self, timeout: float = 5.0) -> bool:
        if self._thread is None or not self._thread.is_alive():
            return self._queue.unfinished_tasks == 0
        deadline = datetime.now(timezone.utc).timestamp() + timeout
        while self._queue.unfinished_tasks > 0:
            if datetime.now(timezone.utc).timestamp() >= deadline:
                return False
            threading.Event().wait(0.01)
        return True

    def _cooldown_minutes(self) -> float:
        raw = self.db.get_setting("notification_cooldown_minutes")
        if raw is None or not str(raw).strip():
            return float(self._cooldown_default)
        try:
            return float(raw)
        except ValueError:
            return float(self._cooldown_default)

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                self._process(item)
            except Exception:
                logger.warning("Notification processing failed unexpectedly", exc_info=True)
            finally:
                self._queue.task_done()

    def _process(self, event: NotificationEvent) -> None:
        if event.event_type == FAILED_EVENT and event.job_id:
            self._process_failed(event)
            return
        if event.event_type == RECOVERED_EVENT:
            self._process_recovered(event)
            return
        self._deliver(event)

    def _process_failed(self, event: NotificationEvent) -> None:
        assert event.job_id is not None
        fingerprint = event.fingerprint or hashlib.sha256(
            (event.message or event.title).encode("utf-8", errors="replace")
        ).hexdigest()
        event.fingerprint = fingerprint
        now = datetime.now(timezone.utc)
        with self._state_lock:
            state = self.db.get_notification_state(event.job_id, FAILED_EVENT)
            if state and int(state.get("in_failure") or 0):
                last_sent = _parse_iso(state.get("last_sent_at"))
                same = state.get("last_fingerprint") == fingerprint
                cooldown = self._cooldown_minutes() * 60.0
                if same and last_sent is not None and (now - last_sent).total_seconds() < cooldown:
                    logger.info(
                        "Suppressed duplicate failure notification for job=%s within cooldown",
                        event.job_name or event.job_id,
                    )
                    return
            self._deliver(event)
            self.db.upsert_notification_state(
                event.job_id,
                FAILED_EVENT,
                last_fingerprint=fingerprint,
                last_sent_at=now.isoformat(),
                in_failure=True,
            )

    def _process_recovered(self, event: NotificationEvent) -> None:
        if not event.job_id:
            return
        with self._state_lock:
            state = self.db.get_notification_state(event.job_id, FAILED_EVENT)
            if not state or not int(state.get("in_failure") or 0):
                return
            self._deliver(event)
            self.db.clear_notification_state(event.job_id, FAILED_EVENT)

    def _deliver(self, event: NotificationEvent) -> None:
        try:
            rows = self.db.list_notifier_rows_raw()
        except Exception:
            logger.warning("Failed to load notifier configurations", exc_info=True)
            return
        enabled_rows = [r for r in rows if int(r.get("enabled") or 0)]
        if not enabled_rows:
            return
        try:
            proxy_cfg = self.db.get_network_proxy_config()
        except Exception:
            proxy_cfg = None
        for row in enabled_rows:
            try:
                plugin = self.registry.get(str(row["channel_type"]))
                config = self.db.decrypt_notifier_config(row, plugin.capability.secret_fields)
                if proxy_cfg is None:
                    raise RuntimeError("network proxy configuration unavailable")
                http = NotifierHttpClient(
                    dialers=self.dialers,
                    proxy_cfg=proxy_cfg,
                    proxy_policy=row.get("proxy_policy") or "auto",
                    timeout=10.0,
                    max_retries=2,
                )
                plugin.send(event, config, http=http)
            except RegistryError as exc:
                logger.warning("Skipping notifier row with unknown channel: %s", exc)
            except Exception as exc:
                logger.warning(
                    "Notification delivery failed for event=%s channel=%s: %s",
                    event.event_type,
                    row.get("channel_type"),
                    exc,
                )

    def send_test(
        self,
        *,
        channel_type: str,
        config: dict[str, Any],
        proxy_policy: str = "auto",
        event: NotificationEvent | None = None,
    ) -> NotificationEvent:
        plugin = self.registry.get(channel_type)
        test_event = event or NotificationEvent(
            event_type="notifier.test",
            severity="info",
            title="FileFlow test notification",
            message="This is a FileFlow notifier connectivity test.",
        )
        http = NotifierHttpClient(
            dialers=self.dialers,
            proxy_cfg=self.db.get_network_proxy_config(),
            proxy_policy=proxy_policy,  # type: ignore[arg-type]
            timeout=10.0,
            max_retries=2,
        )
        plugin.send(test_event, config, http=http)
        return test_event
