"""Job and DirectoryRule execution engine: reliability mechanisms, progress tracking, cancellation, dedup, and dry-run."""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import posixpath
import shutil
import threading
import time
from typing import Any, Callable

from .contracts import (
    JOB_STATUS_CANCELLED,
    JOB_STATUS_FAILED,
    JOB_STATUS_PARTIAL,
    JOB_STATUS_PAUSED,
    JOB_STATUS_SUCCESS,
    NotificationEventType,
)
from .db import Database
from .dialers.base import DialerRegistry
from .filters import (
    RuleDedupSnapshot,
    compute_file_sha256,
    evaluate_file_pipeline,
    resolve_safe_local_destination,
    should_prune_directory,
    skip_reason_label_zh,
)
from .logging_setup import log_context_scope
from .models import (
    DirectoryRulePayload,
    DirectoryRuleResponse,
    JobResponse,
    PreviewFileItem,
    RulePreviewResult,
)
from .notifiers.base import NotificationEvent
from .settings import DownloadPathPolicy, Settings
from .transports.base import (
    GlobalConnectionLimiter,
    HostKeyVerificationError,
    RemoteConnectionError,
    RemoteEntry,
    RemoteSession,
    SharedJobConnectionContext,
    TransferCancelledError,
    TransportRegistry,
    global_connection_limiter,
)

logger = logging.getLogger("fileflow.engine")

READ_CHUNK_SIZE = 64 * 1024
TRANSFER_QUEUED_LIMIT = 200
TRANSFER_RECENT_LIMIT = 100

_TRIGGER_TYPE_LABELS_ZH: dict[str, str] = {
    "manual_job": "手动",
    "manual": "手动",
    "schedule": "定时",
    "startup": "启动",
    "resume": "继续",
}

_JOB_STATUS_LABELS_ZH: dict[str, str] = {
    "idle": "空闲",
    "running": "运行中",
    "success": "成功",
    "partial": "部分成功",
    "failed": "失败",
    "cancelled": "已取消",
    "paused": "已暂停",
}

_EXECUTION_MODE_LABELS_ZH: dict[str, str] = {
    "serial": "串行",
    "parallel": "并行",
}


def _trigger_label_zh(trigger_type: str) -> str:
    return _TRIGGER_TYPE_LABELS_ZH.get(trigger_type, trigger_type)


def _job_status_label_zh(status: str) -> str:
    return _JOB_STATUS_LABELS_ZH.get(status, status)


def _execution_mode_label_zh(mode: str) -> str:
    return _EXECUTION_MODE_LABELS_ZH.get(mode, mode)


class JobAlreadyRunningError(RuntimeError):
    """Raised when triggering a Job that currently holds an active non-reentrant lock."""


class JobPausedError(RuntimeError):
    """Raised when triggering a paused Job without an explicit resume."""


class InsufficientDiskSpaceError(RuntimeError):
    """Raised when free disk space minus pending bytes drops below the configured reserve."""


@dataclass
class ActiveJobLockInfo:
    job_id: str
    job_name: str
    run_id: str
    trigger_type: str
    rule_id: str | None
    started_at: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    status: str = "running"
    pause_requested: bool = False
    active_sessions: set[RemoteSession] = field(default_factory=set)
    snapshot: dict[str, Any] = field(default_factory=dict)


class JobLockRegistry:
    """Non-reentrant per-job lock registry holding cancellation handles and active session sets."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._active: dict[str, ActiveJobLockInfo] = {}
        self._downloading: dict[tuple[str, str], dict[str, Any]] = {}
        self._queued: dict[tuple[str, str], dict[str, Any]] = {}
        self._recent: deque[dict[str, Any]] = deque(maxlen=TRANSFER_RECENT_LIMIT)

    def try_acquire(
        self,
        *,
        job_id: str,
        job_name: str,
        run_id: str,
        trigger_type: str,
        rule_id: str | None = None,
    ) -> bool:
        with self._guard:
            if job_id in self._active:
                return False
            self._active[job_id] = ActiveJobLockInfo(
                job_id=job_id,
                job_name=job_name,
                run_id=run_id,
                trigger_type=trigger_type,
                rule_id=rule_id,
                started_at=datetime.now(timezone.utc).isoformat(),
            )
            return True

    def release(self, job_id: str) -> None:
        with self._guard:
            self._active.pop(job_id, None)

    def is_running(self, job_id: str) -> bool:
        with self._guard:
            return job_id in self._active

    def get(self, job_id: str) -> ActiveJobLockInfo | None:
        with self._guard:
            return self._active.get(job_id)

    def set_run_id(self, job_id: str, run_id: str) -> None:
        with self._guard:
            info = self._active.get(job_id)
            if info is not None:
                info.run_id = run_id

    def register_session(self, job_id: str, session: RemoteSession) -> None:
        with self._guard:
            info = self._active.get(job_id)
            if info is not None:
                info.active_sessions.add(session)

    def unregister_session(self, job_id: str, session: RemoteSession) -> None:
        with self._guard:
            info = self._active.get(job_id)
            if info is not None:
                info.active_sessions.discard(session)

    def _abort_sessions(self, sessions: list[RemoteSession]) -> None:
        for session in sessions:
            try:
                session.force_abort()
            except Exception:
                logger.warning("强制中止活动会话失败", exc_info=True)

    def request_cancel(self, job_id: str) -> ActiveJobLockInfo | None:
        with self._guard:
            info = self._active.get(job_id)
            if info is None:
                return None
            info.pause_requested = False
            info.status = "cancelling"
            info.cancel_event.set()
            sessions = list(info.active_sessions)
        self._abort_sessions(sessions)
        return info

    def request_pause(self, job_id: str) -> ActiveJobLockInfo | None:
        with self._guard:
            info = self._active.get(job_id)
            if info is None:
                return None
            info.pause_requested = True
            info.status = "pausing"
            info.cancel_event.set()
            sessions = list(info.active_sessions)
        self._abort_sessions(sessions)
        return info

    def update_snapshot(self, job_id: str, snapshot: dict[str, Any]) -> None:
        with self._guard:
            info = self._active.get(job_id)
            if info is not None:
                info.snapshot = dict(snapshot)

    def is_cancelling(self, job_id: str) -> bool:
        with self._guard:
            info = self._active.get(job_id)
            return bool(info is not None and info.cancel_event.is_set())

    def get_cancel_event(self, job_id: str) -> threading.Event | None:
        with self._guard:
            info = self._active.get(job_id)
            return info.cancel_event if info is not None else None

    # ---------------- Transfer snapshot state ----------------

    def set_downloading(self, key: tuple[str, str], slot: dict[str, Any]) -> None:
        with self._guard:
            self._downloading[key] = slot

    def remove_downloading(self, key: tuple[str, str]) -> None:
        with self._guard:
            self._downloading.pop(key, None)

    def set_rule_queued(
        self,
        *,
        job_id: str,
        job_name: str,
        rule_id: str,
        rule_name: str,
        entries: list[dict[str, Any]],
    ) -> None:
        with self._guard:
            self._queued[(job_id, rule_id)] = {
                "job_id": job_id,
                "job_name": job_name,
                "rule_id": rule_id,
                "rule_name": rule_name,
                "entries": list(entries[:TRANSFER_QUEUED_LIMIT]),
                "total": len(entries),
                "consumed": set(),
            }

    def remove_queued(self, job_id: str, rule_id: str, remote_path: str) -> None:
        with self._guard:
            bucket = self._queued.get((job_id, rule_id))
            if bucket is None:
                for (jid, _rid), candidate in self._queued.items():
                    if jid == job_id and candidate.get("rule_id") == rule_id:
                        bucket = candidate
                        break
            if bucket is None:
                return
            consumed = bucket.setdefault("consumed", set())
            if remote_path in consumed:
                return
            consumed.add(remote_path)
            entries = bucket["entries"]
            for idx, item in enumerate(entries):
                if item.get("remote_path") == remote_path:
                    entries.pop(idx)
                    break
            if int(bucket["total"]) > 0:
                bucket["total"] = int(bucket["total"]) - 1

    def clear_rule_queued(self, job_id: str, rule_id: str) -> None:
        with self._guard:
            self._queued.pop((job_id, rule_id), None)

    def add_recent(self, entry: dict[str, Any]) -> None:
        with self._guard:
            self._recent.append(dict(entry))

    def clear_job_transfers(self, job_id: str) -> None:
        with self._guard:
            for key in [k for k, v in self._downloading.items() if v.get("job_id") == job_id]:
                self._downloading.pop(key, None)
            for key in [k for k in self._queued if k[0] == job_id]:
                self._queued.pop(key, None)

    def transfers_snapshot(self) -> dict[str, Any]:
        with self._guard:
            downloading = [dict(v) for v in self._downloading.values()]
            queued: list[dict[str, Any]] = []
            queued_total = 0
            for bucket in self._queued.values():
                queued_total += int(bucket["total"])
                for item in bucket["entries"]:
                    if len(queued) >= TRANSFER_QUEUED_LIMIT:
                        break
                    queued.append(dict(item))
            recent = [dict(v) for v in self._recent]
            active_jobs = len(self._active)
        total_speed_bps = round(
            sum(float(item.get("speed_bps") or 0.0) for item in downloading), 2
        )
        return {
            "summary": {
                "active_files": len(downloading),
                "queued_files": queued_total,
                "paused_jobs": 0,
                "active_jobs": active_jobs,
                "total_speed_bps": total_speed_bps,
            },
            "downloading": downloading,
            "queued": queued[:TRANSFER_QUEUED_LIMIT],
            "queued_total": queued_total,
            "paused": [],
            "recent": recent,
        }

    def list_active(self) -> list[dict[str, Any]]:
        with self._guard:
            out: list[dict[str, Any]] = []
            for v in self._active.values():
                snapshot = dict(v.snapshot)
                pausing = bool(v.pause_requested and v.cancel_event.is_set())
                cancelling = bool(v.cancel_event.is_set() and not v.pause_requested)
                item = {
                    "job_id": v.job_id,
                    "job_name": v.job_name,
                    "run_id": v.run_id,
                    "trigger_type": v.trigger_type,
                    "rule_id": v.rule_id,
                    "started_at": v.started_at,
                    "status": "pausing" if pausing else ("cancelling" if cancelling else v.status),
                    "cancelling": cancelling,
                    "pausing": pausing,
                    "pause_requested": bool(v.pause_requested),
                    "current_file": None,
                    "current_rule": None,
                    "file_downloaded_bytes": 0,
                    "file_total_bytes": 0,
                    "percent": 0.0,
                    "speed_bps": 0.0,
                    "total_speed_bps": 0.0,
                    "eta_seconds": None,
                    "files_completed": 0,
                    "files_total": 0,
                    "downloaded_files": 0,
                    "downloaded_bytes": 0,
                }
                item.update(snapshot)
                item["status"] = (
                    "pausing" if pausing else ("cancelling" if cancelling else v.status)
                )
                item["cancelling"] = cancelling
                item["pausing"] = pausing
                item["pause_requested"] = bool(v.pause_requested)
                out.append(item)
            return out


class ProgressTracker:
    """Thread-safe live run progress snapshot + per-file transfer table."""

    def __init__(
        self,
        locks: JobLockRegistry,
        *,
        job_id: str,
        job_name: str,
        run_id: str,
        trigger_type: str,
    ) -> None:
        self._locks = locks
        self._job_id = job_id
        self._lock = threading.Lock()
        self._snap: dict[str, Any] = {
            "job_id": job_id,
            "job_name": job_name,
            "run_id": run_id,
            "trigger_type": trigger_type,
            "current_file": None,
            "current_rule": None,
            "file_downloaded_bytes": 0,
            "file_total_bytes": 0,
            "percent": 0.0,
            "speed_bps": 0.0,
            "total_speed_bps": 0.0,
            "eta_seconds": None,
            "files_completed": 0,
            "files_total": 0,
            "downloaded_files": 0,
            "downloaded_bytes": 0,
        }
        self._active: dict[tuple[str, str], dict[str, Any]] = {}
        self._tls = threading.local()
        self._last_emit = 0.0
        self._planned_by_rule: dict[str, int] = {}
        self._flush_locked()

    def _flush_locked(self) -> None:
        self._locks.update_snapshot(self._job_id, self._snap)

    def _update_total_speed_locked(self) -> float:
        total = round(
            sum(float(slot.get("speed_bps") or 0.0) for slot in self._active.values()), 2
        )
        self._snap["speed_bps"] = total
        self._snap["total_speed_bps"] = total
        return total

    def set_rule(
        self,
        rule_name: str,
        planned_files: int,
        *,
        rule_key: str | None = None,
    ) -> None:
        # files_completed accumulates across all rules in the run, so files_total
        # must be the sum over every rule's planned count rather than the latest
        # rule's count (parallel rules race to set the snapshot).
        key = rule_key if rule_key is not None else f"name:{rule_name}"
        with self._lock:
            self._snap["current_rule"] = rule_name
            self._planned_by_rule[key] = max(0, int(planned_files))
            self._snap["files_total"] = sum(self._planned_by_rule.values())
            self._flush_locked()

    def set_queued(
        self,
        *,
        entries: list[dict[str, Any]],
        rule_id: str,
        rule_name: str,
    ) -> None:
        self._locks.set_rule_queued(
            job_id=self._job_id,
            job_name=str(self._snap["job_name"]),
            rule_id=rule_id,
            rule_name=rule_name,
            entries=entries,
        )

    def start_file(
        self,
        filename: str,
        rule_name: str,
        total_bytes: int,
        offset: int,
        *,
        rule_id: str | None = None,
        remote_path: str | None = None,
        local_path: str | None = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        rid = rule_id or f"name:{rule_name}"
        rpath = remote_path or filename
        key = (rid, rpath)
        with self._lock:
            existing = self._active.get(key)
            started_at = str(existing["started_at"]) if existing else now_iso
            percent = (
                round(min(100.0, offset / total_bytes * 100.0), 2) if total_bytes > 0 else 0.0
            )
            slot: dict[str, Any] = {
                "job_id": self._job_id,
                "job_name": self._snap["job_name"],
                "rule_id": rid,
                "rule_name": rule_name,
                "filename": filename,
                "remote_path": rpath,
                "local_path": local_path or "",
                "downloaded_bytes": int(offset),
                "total_bytes": int(total_bytes),
                "percent": percent,
                "speed_bps": 0.0,
                "eta_seconds": None,
                "started_at": started_at,
            }
            self._active[key] = slot
            self._locks.set_downloading(key, slot)
            if remote_path is not None:
                self._locks.remove_queued(self._job_id, rid, rpath)
            self._snap["current_file"] = filename
            self._snap["current_rule"] = rule_name
            self._snap["file_total_bytes"] = int(total_bytes)
            self._snap["file_downloaded_bytes"] = int(offset)
            self._snap["percent"] = percent
            self._snap["eta_seconds"] = None
            self._update_total_speed_locked()
            self._last_emit = 0.0
            self._tls.key = key
            self._tls.base = int(offset)
            self._tls.started = time.monotonic()
            self._flush_locked()

    def update_file(self, downloaded_total: int, *, force: bool = False) -> None:
        now = time.monotonic()
        with self._lock:
            key = getattr(self._tls, "key", None)
            slot = self._active.get(key) if key is not None else None
            if slot is None:
                return
            total = int(slot["total_bytes"])
            done = int(downloaded_total)
            elapsed = max(now - getattr(self._tls, "started", now), 1e-6)
            transferred = max(0, done - int(getattr(self._tls, "base", 0)))
            speed = round(transferred / elapsed if elapsed > 0 else 0.0, 2)
            slot["downloaded_bytes"] = done
            slot["percent"] = (
                round(min(100.0, done / total * 100.0), 2) if total > 0 else 100.0
            )
            slot["speed_bps"] = speed
            if speed > 0 and total > done:
                slot["eta_seconds"] = round((total - done) / speed, 2)
            else:
                slot["eta_seconds"] = 0.0 if total and done >= total else None
            self._snap["current_file"] = slot["filename"]
            self._snap["current_rule"] = slot["rule_name"]
            self._snap["file_total_bytes"] = total
            self._snap["file_downloaded_bytes"] = done
            self._snap["percent"] = slot["percent"]
            self._snap["eta_seconds"] = slot["eta_seconds"]
            self._update_total_speed_locked()
            if force or now - self._last_emit >= 0.05:
                self._last_emit = now
                self._flush_locked()

    def finish_file(
        self,
        *,
        downloaded: bool,
        transferred: int,
        status: str | None = None,
        error: str | None = None,
        rule_id: str | None = None,
        rule_name: str | None = None,
        filename: str | None = None,
        remote_path: str | None = None,
        local_path: str | None = None,
        total_bytes: int | None = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            key = getattr(self._tls, "key", None)
            slot = self._active.pop(key, None) if key is not None else None
            if key is not None:
                try:
                    del self._tls.key
                except AttributeError:
                    pass
                self._locks.remove_downloading(key)
            source: dict[str, Any] | None = slot
            if source is None and (filename or remote_path or rule_id):
                resolved_name = filename or (
                    remote_path.rsplit("/", 1)[-1] if remote_path else ""
                )
                source = {
                    "job_id": self._job_id,
                    "job_name": self._snap["job_name"],
                    "rule_id": rule_id or "",
                    "rule_name": rule_name or self._snap["current_rule"] or "",
                    "filename": resolved_name,
                    "remote_path": remote_path or resolved_name,
                    "local_path": local_path or "",
                    "downloaded_bytes": int(transferred) if downloaded else 0,
                    "total_bytes": int(total_bytes if total_bytes is not None else 0),
                }
            if source is not None:
                outcome = status or ("completed" if downloaded else "skipped")
                if outcome in ("completed", "failed"):
                    entry: dict[str, Any] = {
                        "job_id": source["job_id"],
                        "job_name": source["job_name"],
                        "rule_id": source["rule_id"],
                        "rule_name": source["rule_name"],
                        "filename": source["filename"],
                        "remote_path": source["remote_path"],
                        "local_path": source["local_path"],
                        "status": outcome,
                        "downloaded_bytes": (
                            int(source.get("downloaded_bytes") or 0)
                            if outcome == "completed" or downloaded
                            else 0
                        ),
                        "total_bytes": int(source.get("total_bytes") or 0),
                        "finished_at": now_iso,
                    }
                    if error:
                        entry["error"] = str(error)
                    self._locks.add_recent(entry)
            self._snap["files_completed"] = int(self._snap["files_completed"]) + 1
            if downloaded:
                self._snap["downloaded_files"] = int(self._snap["downloaded_files"]) + 1
                self._snap["downloaded_bytes"] = int(self._snap["downloaded_bytes"]) + int(
                    transferred
                )
            self._update_total_speed_locked()
            self._flush_locked()

    def finish(self, status: str) -> None:
        with self._lock:
            self._snap["status"] = status
            self._flush_locked()


@dataclass
class RuleExecutionSummary:
    rule_id: str
    rule_name: str
    remote_path: str
    target_dir: str
    scanned_files: int = 0
    downloaded_files: int = 0
    downloaded_bytes: int = 0
    skipped_files: int = 0
    failed_files: int = 0
    pruned_dirs: list[str] = field(default_factory=list)
    reason_counts: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    downloaded_filenames: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_name": self.rule_name,
            "remote_path": self.remote_path,
            "target_dir": self.target_dir,
            "scanned_files": self.scanned_files,
            "downloaded_files": self.downloaded_files,
            "downloaded_bytes": self.downloaded_bytes,
            "skipped_files": self.skipped_files,
            "failed_files": self.failed_files,
            "pruned_dirs": self.pruned_dirs,
            "reason_counts": self.reason_counts,
            "errors": self.errors,
            "downloaded_filenames": self.downloaded_filenames,
        }


def apply_chown_tree(target_root: Path, leaf_file: Path, uid: int | None, gid: int | None) -> None:
    if uid is None and gid is None:
        return
    chown_fn = getattr(os, "chown", None)
    if chown_fn is None:
        logger.debug("当前系统不支持 os.chown，跳过 chown(%s, %s)", uid, gid)
        return

    eff_uid = uid if uid is not None else -1
    eff_gid = gid if gid is not None else -1
    root_resolved = target_root.resolve()
    cur = leaf_file.resolve()

    targets: list[Path] = []
    while True:
        targets.append(cur)
        if cur == root_resolved or cur.parent == cur:
            break
        try:
            cur.parent.relative_to(root_resolved)
        except ValueError:
            break
        cur = cur.parent

    for p in reversed(targets):
        if p == root_resolved:
            continue
        try:
            chown_fn(p, eff_uid, eff_gid)
        except PermissionError as exc:
            logger.warning("权限不足，无法对 %s 执行 chown(%s, %s)：%s", p, eff_uid, eff_gid, exc)
            break
        except OSError as exc:
            logger.warning("对 %s 执行 chown(%s, %s) 失败：%s", p, eff_uid, eff_gid, exc)
            break


def enumerate_remote_directory(
    session: RemoteSession,
    *,
    base_remote_path: str,
    recursive: bool,
    exclude_dirs: list[str],
) -> tuple[list[tuple[RemoteEntry, str]], list[str]]:
    files_found: list[tuple[RemoteEntry, str]] = []
    pruned_dirs: list[str] = []
    visited_dirs: set[str] = set()

    def _walk(current_dir: str, rel_prefix: str) -> None:
        norm_dir = posixpath.normpath(current_dir)
        if norm_dir in visited_dirs:
            return
        visited_dirs.add(norm_dir)

        entries = session.list_dir(current_dir)
        for entry in entries:
            rel_entry = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            if entry.is_dir:
                if not recursive:
                    continue
                if should_prune_directory(entry.name, rel_entry, exclude_dirs):
                    pruned_dirs.append(entry.full_path)
                    logger.info(
                        "遍历时已清理被排除的远程目录：%s（exclude_dirs=%s）",
                        entry.full_path,
                        exclude_dirs,
                    )
                    continue
                _walk(entry.full_path, rel_entry)
            else:
                files_found.append((entry, rel_entry))

    _walk(base_remote_path, "")
    return files_found, pruned_dirs


class SyncEngine:
    """Orchestrates Job executions, single-rule runs, cancellation, and dry-run previews."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        *,
        transports: TransportRegistry,
        dialers: DialerRegistry,
        limiter: GlobalConnectionLimiter = global_connection_limiter,
        notifier: Any = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.transports = transports
        self.dialers = dialers
        self.limiter = limiter
        self.notifier = notifier
        self.locks = JobLockRegistry()

    # ---------------- Runtime tunables ----------------

    def _runtime_int(self, key: str, default: int) -> int:
        raw = self.db.get_setting(key)
        if raw is None or not str(raw).strip():
            return int(default)
        try:
            return int(float(str(raw).strip()))
        except ValueError:
            return int(default)

    def _runtime_float(self, key: str, default: float) -> float:
        raw = self.db.get_setting(key)
        if raw is None or not str(raw).strip():
            return float(default)
        try:
            return float(str(raw).strip())
        except ValueError:
            return float(default)

    def _min_free_disk_mb(self) -> int:
        return max(0, self._runtime_int("min_free_disk_mb", self.settings.min_free_disk_mb))

    def _part_retention_days(self) -> int:
        return max(0, self._runtime_int("part_retention_days", self.settings.part_retention_days))

    def _socket_read_timeout(self) -> float:
        return max(0.05, self._runtime_float("socket_read_timeout_seconds", self.settings.socket_read_timeout_seconds))

    def _effective_uid_gid(self, job: JobResponse) -> tuple[int | None, int | None]:
        uid = job.execution.uid
        gid = job.execution.gid
        if uid is None:
            s_uid = self.db.get_setting("default_uid")
            uid = int(s_uid) if s_uid and s_uid.strip() else self.settings.default_uid
        if gid is None:
            s_gid = self.db.get_setting("default_gid")
            gid = int(s_gid) if s_gid and s_gid.strip() else self.settings.default_gid
        return uid, gid

    def _path_policy(self) -> DownloadPathPolicy:
        return self.settings.download_path_policy()

    def _effective_target_root(self, job: JobResponse) -> Path:
        return self._path_policy().resolve_target_root(job.target_root)

    def _paused_job_protected_dirs(self, job: JobResponse) -> list[Path]:
        try:
            root = self._effective_target_root(job)
        except ValueError:
            logger.warning(
                "已暂停的任务「%s」target_root 无效，跳过其 .part 保护",
                job.name,
            )
            return []
        dirs: list[Path] = []
        if job.target_root:
            dirs.append(root)
        for rule in job.directory_rules:
            try:
                subdir = rule.effective_target_subdir or rule.compute_effective_target_subdir()
                dest = (root / subdir).resolve()
                dest.relative_to(root)
                if dest not in dirs:
                    dirs.append(dest)
            except ValueError:
                continue
        if not dirs:
            dirs.append(root)
        return dirs

    # ---------------- Disk watermark & orphan cleanup ----------------

    def _check_disk_watermark(self, target_dir: Path, remaining_bytes: int) -> None:
        min_free_mb = self._min_free_disk_mb()
        required = int(min_free_mb) * 1024 * 1024
        target_dir.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(target_dir)
        if usage.free - int(remaining_bytes) < required:
            raise InsufficientDiskSpaceError(
                f"Insufficient disk space on {target_dir}: free={usage.free} B, "
                f"remaining_download={int(remaining_bytes)} B, "
                f"required_reserve={required} B (min_free_disk_mb={min_free_mb})"
            )

    def cleanup_orphan_parts(self, active_dirs: set[Path] | None = None) -> int:
        retention_days = self._part_retention_days()
        root = self.settings.download_dir.resolve()
        if not root.exists():
            return 0
        protected: list[Path] = list(active_dirs or ())
        if active_dirs is None:
            for info in self.locks.list_active():
                job = self.db.get_job(info["job_id"], self.settings.download_dir)
                if job is not None:
                    try:
                        protected.append(self._effective_target_root(job))
                    except ValueError:
                        logger.warning(
                            "运行中的任务「%s」target_root 无效，跳过 .part 保护",
                            job.name,
                        )
        for job in self.db.list_jobs(self.settings.download_dir):
            if job.last_status == JOB_STATUS_PAUSED:
                protected.extend(self._paused_job_protected_dirs(job))
        active_resolved = [p.resolve() for p in protected]

        def _is_active(path: Path) -> bool:
            rp = path.resolve()
            for active in active_resolved:
                try:
                    rp.relative_to(active)
                    return True
                except ValueError:
                    continue
            return False

        cutoff = time.time() - retention_days * 86400.0
        removed = 0
        for part in list(root.rglob("*.part")):
            if not part.is_file() or _is_active(part):
                continue
            try:
                if part.stat().st_mtime >= cutoff:
                    continue
                meta = part.with_name(part.name + ".meta")
                part.unlink(missing_ok=True)
                meta.unlink(missing_ok=True)
                removed += 1
                logger.info("已清理过期的孤儿 .part 文件：%s", part)
            except OSError as exc:
                logger.warning("删除孤儿 .part 文件失败：%s（%s）", part, exc)
        for meta in list(root.rglob("*.part.meta")):
            if not meta.is_file() or _is_active(meta):
                continue
            part = meta.with_name(meta.name[: -len(".meta")])
            if part.exists():
                continue
            try:
                if meta.stat().st_mtime >= cutoff:
                    continue
                meta.unlink(missing_ok=True)
                removed += 1
                logger.info("已清理孤儿 .part.meta 文件：%s", meta)
            except OSError as exc:
                logger.warning("删除孤儿 .part.meta 文件失败：%s（%s）", meta, exc)
        return removed

    # ---------------- Notifications ----------------

    def _emit_event(self, event: NotificationEvent) -> None:
        if self.notifier is None:
            return
        try:
            self.notifier.emit(event)
        except Exception:
            logger.warning("通知事件 %s 入队失败", event.event_type, exc_info=True)

    # ---------------- Preview / Dry-Run ----------------

    def preview_rule(
        self,
        *,
        conn_row: dict[str, Any],
        job_id: str,
        job_name: str,
        target_root: Path,
        rule: DirectoryRuleResponse,
    ) -> RulePreviewResult:
        remote_host = f"{conn_row['host']}:{conn_row['port']}"
        now_utc = datetime.now(timezone.utc)
        eff_target_dir = (target_root / rule.effective_target_subdir).resolve()

        ctx = SharedJobConnectionContext(
            conn_row,
            transports=self.transports,
            proxy_cfg=self.db.get_network_proxy_config(),
            dialers=self.dialers,
            limiter=self.limiter,
            socket_read_timeout_seconds=self._socket_read_timeout(),
        )
        try:
            with ctx.checkout_session() as session:
                enumerated, pruned_dirs = enumerate_remote_directory(
                    session,
                    base_remote_path=rule.remote_path,
                    recursive=rule.recursive,
                    exclude_dirs=rule.exclude_dirs,
                )
        finally:
            ctx.close()

        dedup = self.db.load_rule_dedup(job_id=job_id, rule_id=rule.id, remote_host=remote_host)
        items: list[PreviewFileItem] = []
        reason_counts: dict[str, int] = {}
        dl_count = 0
        dl_bytes = 0
        skip_count = 0

        for entry, rel_path in enumerated:
            local_dest = resolve_safe_local_destination(
                target_root,
                rule.effective_target_subdir,
                rel_path,
            )
            decision = evaluate_file_pipeline(
                job_id=job_id,
                rule=rule,
                remote_host=remote_host,
                remote_full_path=entry.full_path,
                rel_path=rel_path,
                filename=entry.name,
                size=entry.size,
                mtime_epoch=entry.mtime,
                local_dest=local_dest,
                dedup=dedup,
                default_tz=self.settings.tz,
                reference_now_utc=now_utc,
            )
            reason_counts[decision.reason] = reason_counts.get(decision.reason, 0) + 1
            if decision.should_download:
                dl_count += 1
                dl_bytes += entry.size
                action = "download"
            else:
                skip_count += 1
                action = "skip"

            items.append(
                PreviewFileItem(
                    remote_path=entry.full_path,
                    relative_path=rel_path,
                    filename=entry.name,
                    size=entry.size,
                    mtime_utc=datetime.fromtimestamp(entry.mtime, tz=timezone.utc).isoformat(),
                    mtime_epoch=entry.mtime,
                    local_target_path=str(local_dest),
                    action=action,  # type: ignore[arg-type]
                    reason=decision.reason,
                    detail=decision.detail,
                )
            )

        return RulePreviewResult(
            job_name=job_name,
            rule_name=rule.name,
            remote_path=rule.remote_path,
            effective_target_dir=str(eff_target_dir),
            enumerated_files=len(enumerated),
            pruned_dirs=pruned_dirs,
            will_download_count=dl_count,
            will_download_bytes=dl_bytes,
            skipped_count=skip_count,
            reason_counts=reason_counts,
            files=items,
        )

    def preview_adhoc_rule(
        self,
        *,
        connection_ref: str,
        rule_payload: DirectoryRulePayload,
        job_id: str | None = None,
        job_name: str = "adhoc-preview",
        target_root_override: str | None = None,
    ) -> RulePreviewResult:
        conn_row = self.db.get_connection_row(connection_ref)
        if not conn_row:
            raise KeyError(f"Connection '{connection_ref}' not found")
        target_root = self._path_policy().resolve_target_root(target_root_override)
        rule_dump = rule_payload.model_dump()
        rule_dump.pop("id", None)
        rule_resp = DirectoryRuleResponse(
            **rule_dump,
            id=rule_payload.id or "__preview__",
            job_id=job_id or "__preview_job__",
            sort_order=0,
            effective_target_subdir=rule_payload.compute_effective_target_subdir(),
        )
        return self.preview_rule(
            conn_row=conn_row,
            job_id=rule_resp.job_id,
            job_name=job_name,
            target_root=target_root,
            rule=rule_resp,
        )

    # ---------------- Download with .part resume & retries ----------------

    def _sleep_with_cancel(self, seconds: float, cancel_event: threading.Event) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            if cancel_event.is_set():
                raise TransferCancelledError("Job cancelled during retry backoff")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.05, remaining))

    def _download_file_with_retries(
        self,
        ctx: SharedJobConnectionContext,
        *,
        job: JobResponse,
        rule: DirectoryRuleResponse,
        remote_host: str,
        entry: RemoteEntry,
        local_dest: Path,
        target_root: Path,
        uid: int | None,
        gid: int | None,
        dedup: RuleDedupSnapshot,
        progress: ProgressTracker,
        cancel_event: threading.Event,
    ) -> tuple[str, int]:
        local_dest.parent.mkdir(parents=True, exist_ok=True)
        part_path = local_dest.with_name(f"{local_dest.name}.part")
        meta_path = local_dest.with_name(f"{local_dest.name}.part.meta")

        max_attempts = max(1, 1 + int(job.execution.retry_count))
        base_delay = float(job.execution.retry_delay_seconds)
        last_exc: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            if cancel_event.is_set():
                raise TransferCancelledError("Job cancelled before download attempt")
            try:
                offset = 0
                if job.execution.resume_download and part_path.exists() and meta_path.exists():
                    try:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        cur_size = part_path.stat().st_size
                        if (
                            meta.get("size") == entry.size
                            and meta.get("mtime") == entry.mtime
                            and 0 < cur_size <= entry.size
                        ):
                            offset = cur_size
                            if offset < entry.size:
                                logger.info(
                                    "断点续传 .part 文件 %s：从 %d/%d 字节继续（第 %d/%d 次尝试）",
                                    entry.full_path,
                                    offset,
                                    entry.size,
                                    attempt,
                                    max_attempts,
                                )
                    except Exception:
                        offset = 0

                if offset == 0:
                    part_path.unlink(missing_ok=True)
                    meta_path.write_text(
                        json.dumps({"size": entry.size, "mtime": entry.mtime}),
                        encoding="utf-8",
                    )

                progress.start_file(
                    entry.name,
                    rule.name,
                    entry.size,
                    offset,
                    rule_id=rule.id,
                    remote_path=entry.full_path,
                    local_path=str(local_dest),
                )
                bytes_transferred = 0

                if offset < entry.size or entry.size == 0:
                    mode = "ab" if offset > 0 else "wb"
                    with ctx.checkout_session() as session:
                        if attempt > 1 and offset > 0:
                            remote_now = session.stat_file(entry.full_path)
                            if remote_now.size != entry.size or remote_now.mtime != entry.mtime:
                                raise IOError(
                                    f"Remote file changed during resume for {entry.full_path}: "
                                    f"expected ({entry.size}, {entry.mtime}), got ({remote_now.size}, {remote_now.mtime})"
                                )
                        with part_path.open(mode) as out_f:
                            try:
                                with session.open_reader(
                                    entry.full_path, offset=offset, file_size=entry.size
                                ) as reader:
                                    while True:
                                        if cancel_event.is_set():
                                            raise TransferCancelledError("Job cancelled during transfer")
                                        chunk = reader.read(READ_CHUNK_SIZE)
                                        if not chunk:
                                            break
                                        out_f.write(chunk)
                                        bytes_transferred += len(chunk)
                                        progress.update_file(offset + bytes_transferred)
                                        if cancel_event.is_set():
                                            raise TransferCancelledError("Job cancelled during transfer")
                            finally:
                                try:
                                    out_f.flush()
                                    os.fsync(out_f.fileno())
                                except Exception:
                                    pass
                    progress.update_file(entry.size if entry.size > 0 else bytes_transferred, force=True)

                actual_size = part_path.stat().st_size
                if actual_size != entry.size:
                    part_path.unlink(missing_ok=True)
                    meta_path.unlink(missing_ok=True)
                    raise IOError(
                        f"Downloaded size mismatch for {entry.full_path}: got {actual_size} B, expected {entry.size} B"
                    )

                digest = compute_file_sha256(part_path)
                remote_dir = posixpath.dirname(entry.full_path) or "/"

                if (
                    (entry.size, digest) in dedup.digest_keys
                    and local_dest.exists()
                    and compute_file_sha256(local_dest) == digest
                ):
                    part_path.unlink(missing_ok=True)
                    meta_path.unlink(missing_ok=True)
                    self.db.record_download(
                        job_id=job.id,
                        rule_id=rule.id,
                        remote_host=remote_host,
                        remote_dir=remote_dir,
                        filename=entry.name,
                        mtime=entry.mtime,
                        size=entry.size,
                        digest=digest,
                        local_path=str(local_dest),
                    )
                    dedup.add(
                        remote_dir=remote_dir,
                        filename=entry.name,
                        size=entry.size,
                        mtime=entry.mtime,
                        digest=digest,
                    )
                    logger.info(
                        "跳过 %s [%s]：SHA-256 %s 与已校验的本地文件 %s 一致",
                        entry.full_path,
                        skip_reason_label_zh("DigestExists"),
                        digest[:12],
                        local_dest,
                    )
                    return "digest_exists", 0

                os.replace(part_path, local_dest)
                meta_path.unlink(missing_ok=True)

                try:
                    os.utime(local_dest, (time.time(), float(entry.mtime)))
                except OSError:
                    pass

                apply_chown_tree(target_root, local_dest, uid, gid)

                self.db.record_download(
                    job_id=job.id,
                    rule_id=rule.id,
                    remote_host=remote_host,
                    remote_dir=remote_dir,
                    filename=entry.name,
                    mtime=entry.mtime,
                    size=entry.size,
                    digest=digest,
                    local_path=str(local_dest),
                )
                dedup.add(
                    remote_dir=remote_dir,
                    filename=entry.name,
                    size=entry.size,
                    mtime=entry.mtime,
                    digest=digest,
                )

                logger.info(
                    "下载完成 %s -> %s（%d B，sha256=%s）",
                    entry.full_path,
                    local_dest,
                    entry.size,
                    digest[:12],
                )

                if rule.delete_remote_after_download:
                    try:
                        with ctx.checkout_session() as session:
                            session.delete_file(entry.full_path)
                        logger.warning("校验下载完成后已删除远程文件：%s", entry.full_path)
                    except TransferCancelledError:
                        raise
                    except Exception as del_exc:
                        logger.warning(
                            "下载完成后删除远程文件失败：%s（%s）",
                            entry.full_path,
                            del_exc,
                        )

                return "downloaded", bytes_transferred
            except TransferCancelledError:
                raise
            except (HostKeyVerificationError, InsufficientDiskSpaceError):
                raise
            except Exception as exc:
                last_exc = exc
                ctx.invalidate_connection()
                if attempt < max_attempts:
                    sleep_s = min(base_delay * (2 ** (attempt - 1)), 30.0)
                    logger.warning(
                        "%s 第 %d/%d 次下载失败（%s），重新连接并在 %.1f 秒后重试",
                        entry.full_path,
                        attempt,
                        max_attempts,
                        exc,
                        sleep_s,
                    )
                    self._sleep_with_cancel(sleep_s, cancel_event)
                else:
                    logger.error(
                        "%s 在 %d 次尝试后下载失败：%s",
                        entry.full_path,
                        max_attempts,
                        exc,
                    )

        assert last_exc is not None
        raise last_exc

    # ---------------- Rule execution ----------------

    def _execute_single_rule(
        self,
        ctx: SharedJobConnectionContext,
        *,
        job: JobResponse,
        rule: DirectoryRuleResponse,
        run_id: str,
        remote_host: str,
        target_root: Path,
        uid: int | None,
        gid: int | None,
        progress: ProgressTracker,
        cancel_event: threading.Event,
        is_paused: Callable[[], bool] | None = None,
    ) -> RuleExecutionSummary:
        eff_target_dir = (target_root / rule.effective_target_subdir).resolve()
        summary = RuleExecutionSummary(
            rule_id=rule.id,
            rule_name=rule.name,
            remote_path=rule.remote_path,
            target_dir=str(eff_target_dir),
        )
        now_utc = datetime.now(timezone.utc)

        with log_context_scope(
            job_id=job.id,
            job_name=job.name,
            rule_id=rule.id,
            rule_name=rule.name,
            run_id=run_id,
        ):
            logger.info(
                "开始执行规则「%s」：远程=%s -> 本地=%s（递归=%s，exclude_dirs=%s）",
                rule.name,
                rule.remote_path,
                eff_target_dir,
                "是" if rule.recursive else "否",
                rule.exclude_dirs,
            )
            try:
                if cancel_event.is_set():
                    raise TransferCancelledError("Job cancelled before rule start")
                dedup = self.db.load_rule_dedup(
                    job_id=job.id, rule_id=rule.id, remote_host=remote_host
                )
                with ctx.checkout_session() as session:
                    enumerated, pruned_dirs = enumerate_remote_directory(
                        session,
                        base_remote_path=rule.remote_path,
                        recursive=rule.recursive,
                        exclude_dirs=rule.exclude_dirs,
                    )
                if cancel_event.is_set():
                    raise TransferCancelledError("Job cancelled during directory enumeration")
                summary.pruned_dirs = pruned_dirs
                summary.scanned_files = len(enumerated)
                progress.set_rule(rule.name, len(enumerated), rule_key=rule.id)

                remaining_bytes = sum(e.size for e, _ in enumerated)
                prepared: list[tuple[RemoteEntry, str, Path, Any]] = []
                queued_entries: list[dict[str, Any]] = []
                for entry, rel_path in enumerated:
                    local_dest = resolve_safe_local_destination(
                        target_root,
                        rule.effective_target_subdir,
                        rel_path,
                    )
                    decision = evaluate_file_pipeline(
                        job_id=job.id,
                        rule=rule,
                        remote_host=remote_host,
                        remote_full_path=entry.full_path,
                        rel_path=rel_path,
                        filename=entry.name,
                        size=entry.size,
                        mtime_epoch=entry.mtime,
                        local_dest=local_dest,
                        dedup=dedup,
                        default_tz=self.settings.tz,
                        reference_now_utc=now_utc,
                    )
                    prepared.append((entry, rel_path, local_dest, decision))
                    if decision.should_download:
                        queued_entries.append(
                            {
                                "job_id": job.id,
                                "job_name": job.name,
                                "rule_id": rule.id,
                                "rule_name": rule.name,
                                "filename": entry.name,
                                "remote_path": entry.full_path,
                                "local_path": str(local_dest),
                                "total_bytes": entry.size,
                            }
                        )
                progress.set_queued(
                    entries=queued_entries, rule_id=rule.id, rule_name=rule.name
                )
                del queued_entries

                for entry, rel_path, local_dest, decision in prepared:
                    if cancel_event.is_set():
                        raise TransferCancelledError("Job cancelled during rule execution")
                    if not decision.should_download:
                        summary.skipped_files += 1
                        summary.reason_counts[decision.reason] = (
                            summary.reason_counts.get(decision.reason, 0) + 1
                        )
                        remaining_bytes -= entry.size
                        progress.finish_file(
                            downloaded=False,
                            transferred=0,
                            status="skipped",
                            rule_id=rule.id,
                            rule_name=rule.name,
                            filename=entry.name,
                            remote_path=entry.full_path,
                            local_path=str(local_dest),
                            total_bytes=entry.size,
                        )
                        logger.info(
                            "跳过 %s [%s]：%s",
                            entry.full_path,
                            skip_reason_label_zh(decision.reason),
                            decision.detail or "",
                        )
                        continue

                    self._check_disk_watermark(target_root, remaining_bytes)
                    try:
                        outcome, transferred = self._download_file_with_retries(
                            ctx,
                            job=job,
                            rule=rule,
                            remote_host=remote_host,
                            entry=entry,
                            local_dest=local_dest,
                            target_root=target_root,
                            uid=uid,
                            gid=gid,
                            dedup=dedup,
                            progress=progress,
                            cancel_event=cancel_event,
                        )
                        if outcome == "digest_exists":
                            summary.skipped_files += 1
                            summary.reason_counts["DigestExists"] = (
                                summary.reason_counts.get("DigestExists", 0) + 1
                            )
                            progress.finish_file(
                                downloaded=False,
                                transferred=0,
                                status="skipped",
                            )
                        else:
                            summary.downloaded_files += 1
                            summary.downloaded_bytes += transferred
                            summary.downloaded_filenames.append(entry.name)
                            summary.reason_counts["Downloaded"] = (
                                summary.reason_counts.get("Downloaded", 0) + 1
                            )
                            progress.finish_file(
                                downloaded=True,
                                transferred=transferred,
                                status="completed",
                            )
                    except (TransferCancelledError, HostKeyVerificationError, InsufficientDiskSpaceError):
                        raise
                    except Exception as file_exc:
                        summary.failed_files += 1
                        summary.errors.append(f"{entry.full_path}: {file_exc}")
                        progress.finish_file(
                            downloaded=False,
                            transferred=0,
                            status="failed",
                            error=str(file_exc),
                        )
                    finally:
                        remaining_bytes -= entry.size

                self.locks.clear_rule_queued(job.id, rule.id)

                rule_status = (
                    JOB_STATUS_FAILED
                    if summary.failed_files > 0 and summary.downloaded_files == 0
                    else (JOB_STATUS_PARTIAL if summary.failed_files > 0 else JOB_STATUS_SUCCESS)
                )
                self.db.update_rule_run_status(
                    rule.id,
                    status=rule_status,
                    downloaded_count=summary.downloaded_files,
                    error_message="; ".join(summary.errors[:3]) if summary.errors else None,
                )
                logger.info(
                    "规则「%s」执行结束：扫描=%d，下载=%d，跳过=%d，失败=%d，清理目录=%d",
                    rule.name,
                    summary.scanned_files,
                    summary.downloaded_files,
                    summary.skipped_files,
                    summary.failed_files,
                    len(summary.pruned_dirs),
                )
            except TransferCancelledError:
                paused = bool(is_paused and is_paused())
                self.db.update_rule_run_status(
                    rule.id,
                    status=JOB_STATUS_PAUSED if paused else JOB_STATUS_CANCELLED,
                    downloaded_count=summary.downloaded_files,
                    error_message="Paused by user" if paused else "Cancelled by user",
                )
                raise
            except (HostKeyVerificationError, InsufficientDiskSpaceError) as fatal_rule_exc:
                self.db.update_rule_run_status(
                    rule.id,
                    status="failed",
                    downloaded_count=summary.downloaded_files,
                    error_message=str(fatal_rule_exc),
                )
                raise
            except Exception as rule_exc:
                err_msg = str(rule_exc)
                summary.failed_files += 1
                summary.errors.append(err_msg)
                self.db.update_rule_run_status(
                    rule.id,
                    status="failed",
                    downloaded_count=summary.downloaded_files,
                    error_message=err_msg,
                )
                logger.error("规则「%s」执行出错中止：%s", rule.name, err_msg)

        return summary

    # ---------------- Job execution & cancellation ----------------

    def cancel_job(self, job_ref: str) -> dict[str, Any] | None:
        job = self.db.get_job(job_ref, self.settings.download_dir)
        if not job:
            raise KeyError(f"Job '{job_ref}' not found")
        info = self.locks.request_cancel(job.id)
        if info is None:
            return None
        holder = self.locks.get(job.id)
        run_id = holder.run_id if holder is not None else info.run_id
        logger.info("已请求取消任务「%s」（run=%s）", job.name, run_id)
        return {
            "job_id": job.id,
            "job_name": job.name,
            "run_id": run_id,
            "status": "cancelling",
        }

    def pause_job(self, job_ref: str) -> dict[str, Any] | None:
        job = self.db.get_job(job_ref, self.settings.download_dir)
        if not job:
            raise KeyError(f"Job '{job_ref}' not found")
        info = self.locks.request_pause(job.id)
        if info is None:
            return None
        holder = self.locks.get(job.id)
        run_id = holder.run_id if holder is not None else info.run_id
        logger.info("已请求暂停任务「%s」（run=%s）", job.name, run_id)
        return {
            "job_id": job.id,
            "job_name": job.name,
            "run_id": run_id,
            "status": "pausing",
        }

    def resume_job(self, job_ref: str) -> dict[str, Any]:
        job = self.db.get_job(job_ref, self.settings.download_dir)
        if not job:
            raise KeyError(f"Job '{job_ref}' not found")
        self._effective_target_root(job)
        if self.locks.is_running(job.id):
            raise JobAlreadyRunningError(f"Job '{job.name}' is already running")
        return self.trigger_async_run(job.id, trigger_type="resume")

    def transfers_snapshot(self) -> dict[str, Any]:
        snapshot = self.locks.transfers_snapshot()
        paused: list[dict[str, Any]] = []
        for job in self.db.list_jobs(self.settings.download_dir):
            if job.last_status != JOB_STATUS_PAUSED:
                continue
            try:
                effective_root = str(self._effective_target_root(job))
            except ValueError:
                effective_root = job.effective_target_root
            paused.append(
                {
                    "job_id": job.id,
                    "job_name": job.name,
                    "job_enabled": job.enabled,
                    "last_status": job.last_status,
                    "last_run_at": job.last_run_at,
                    "last_error": job.last_error,
                    "target_root": job.target_root,
                    "effective_target_root": effective_root,
                    "rules_count": len(job.directory_rules),
                }
            )
        snapshot["paused"] = paused
        snapshot["summary"]["paused_jobs"] = len(paused)
        return snapshot

    def execute_job(
        self,
        job_ref: str,
        *,
        trigger_type: str = "schedule",
        only_rule_id: str | None = None,
        preallocated_run_id: str | None = None,
    ) -> dict[str, Any]:
        job = self.db.get_job(job_ref, self.settings.download_dir)
        if not job:
            raise KeyError(f"Job '{job_ref}' not found")
        if job.last_status == JOB_STATUS_PAUSED and trigger_type != "resume":
            if trigger_type in ("schedule", "startup"):
                with log_context_scope(job_id=job.id, job_name=job.name):
                    logger.info(
                        "任务「%s」已暂停，跳过%s触发，恢复后再执行",
                        job.name,
                        _trigger_label_zh(trigger_type),
                    )
                return {"status": "skipped_paused", "job_id": job.id, "job_name": job.name}
            raise JobPausedError(f"Job '{job.name}' is paused; resume it first")
        conn_row = self.db.get_connection_row(job.connection_id)
        if not conn_row:
            raise KeyError(f"Connection '{job.connection_ref}' not found")
        target_root = self._effective_target_root(job)

        selected_rules: list[DirectoryRuleResponse]
        target_rule_name: str | None = None
        if only_rule_id:
            matched = [r for r in job.directory_rules if r.id == only_rule_id or r.name == only_rule_id]
            if not matched:
                raise KeyError(f"DirectoryRule '{only_rule_id}' not found in job '{job.name}'")
            selected_rules = matched
            target_rule_name = matched[0].name
        else:
            selected_rules = [r for r in job.directory_rules if r.enabled]

        if preallocated_run_id is None:
            if not self.locks.try_acquire(
                job_id=job.id,
                job_name=job.name,
                run_id="pending",
                trigger_type=trigger_type,
                rule_id=only_rule_id,
            ):
                if trigger_type == "schedule":
                    with log_context_scope(job_id=job.id, job_name=job.name):
                        logger.warning(
                            "任务「%s」上一次运行尚未结束，跳过本次定时触发",
                            job.name,
                        )
                    return {"status": "skipped_locked", "job_id": job.id, "job_name": job.name}
                raise JobAlreadyRunningError(f"Job '{job.name}' is already running")

        handle = self.locks.get(job.id)
        cancel_event = handle.cancel_event if handle is not None else threading.Event()

        def _is_paused() -> bool:
            return bool(handle is not None and handle.pause_requested)

        run_id = preallocated_run_id
        run_started = time.monotonic()

        try:
            if run_id is None:
                run_id = self.db.create_job_run(
                    job_id=job.id,
                    job_name=job.name,
                    trigger_type=trigger_type,
                    rule_id=selected_rules[0].id if only_rule_id and selected_rules else None,
                    rule_name=target_rule_name,
                )
                self.locks.set_run_id(job.id, run_id)

            progress = ProgressTracker(
                self.locks,
                job_id=job.id,
                job_name=job.name,
                run_id=run_id,
                trigger_type=trigger_type,
            )
            target_root.mkdir(parents=True, exist_ok=True)
            uid, gid = self._effective_uid_gid(job)
            remote_host = f"{conn_row['host']}:{conn_row['port']}"

            rule_summaries: list[RuleExecutionSummary] = []
            fatal_error: str | None = None
            host_key_mismatch = False
            low_disk = False
            cancelled = False
            effective_parallel = 1
            ctx: SharedJobConnectionContext | None = None

            with log_context_scope(job_id=job.id, job_name=job.name, run_id=run_id):
                self._check_disk_watermark(target_root, 0)
                if cancel_event.is_set():
                    raise TransferCancelledError("Job cancelled before start")

                if not selected_rules:
                    logger.info("任务「%s」没有可执行的已启用目录规则", job.name)
                    self.db.finish_job_run(
                        run_id,
                        job_id=job.id,
                        status="success",
                        scanned_files=0,
                        downloaded_files=0,
                        downloaded_bytes=0,
                        skipped_files=0,
                        failed_files=0,
                        pruned_dirs=0,
                        error_message=None,
                        summary={"rules": [], "tcp_connections_opened": 0, "sessions_opened": 0},
                    )
                    progress.finish("success")
                    self._emit_event(
                        NotificationEvent(
                            event_type=NotificationEventType.JOB_RECOVERED,
                            severity="info",
                            title="Job succeeded",
                            message=f"Job '{job.name}' completed successfully with no enabled rules.",
                            job_id=job.id,
                            job_name=job.name,
                        )
                    )
                    return {
                        "run_id": run_id,
                        "job_id": job.id,
                        "job_name": job.name,
                        "status": "success",
                        "downloaded_files": 0,
                    }

                max_conn_sessions = max(1, int(conn_row.get("max_concurrent_sessions") or 2))
                requested_parallel = (
                    1
                    if job.execution.mode == "serial" or only_rule_id
                    else max(1, int(job.execution.max_parallel_rules))
                )
                effective_parallel = min(requested_parallel, max_conn_sessions, len(selected_rules))

                logger.info(
                    "开始执行任务「%s」（触发方式=%s，连接=%s [%s://%s]，规则数=%d，执行模式=%s，并发=%d/%d）",
                    job.name,
                    _trigger_label_zh(trigger_type),
                    job.connection_ref,
                    conn_row["protocol"],
                    remote_host,
                    len(selected_rules),
                    _execution_mode_label_zh(job.execution.mode),
                    effective_parallel,
                    max_conn_sessions,
                )

                def _on_session_opened(session: RemoteSession) -> None:
                    self.locks.register_session(job.id, session)
                    if cancel_event.is_set():
                        try:
                            session.force_abort()
                        except Exception:
                            pass

                def _on_session_closed(session: RemoteSession) -> None:
                    self.locks.unregister_session(job.id, session)

                def _on_pin_host_key(key_type: str, key_base64: str, fingerprint: str) -> None:
                    self.db.pin_connection_host_key(
                        job.connection_id,
                        key_type=key_type,
                        key_base64=key_base64,
                        fingerprint=fingerprint,
                    )

                ctx = SharedJobConnectionContext(
                    conn_row,
                    transports=self.transports,
                    proxy_cfg=self.db.get_network_proxy_config(),
                    dialers=self.dialers,
                    timeout_seconds=job.execution.timeout_seconds,
                    socket_read_timeout_seconds=self._socket_read_timeout(),
                    limiter=self.limiter,
                    on_pin_host_key=_on_pin_host_key,
                    cancel_event=cancel_event,
                    on_session_opened=_on_session_opened,
                    on_session_closed=_on_session_closed,
                )
                try:
                    if effective_parallel <= 1:
                        for rule in selected_rules:
                            res = self._execute_single_rule(
                                ctx,
                                job=job,
                                rule=rule,
                                run_id=run_id,
                                remote_host=remote_host,
                                target_root=target_root,
                                uid=uid,
                                gid=gid,
                                progress=progress,
                                cancel_event=cancel_event,
                                is_paused=_is_paused,
                            )
                            rule_summaries.append(res)
                    else:
                        ordered_map: dict[str, RuleExecutionSummary] = {}
                        with ThreadPoolExecutor(max_workers=effective_parallel) as pool:
                            fut_map = {
                                pool.submit(
                                    self._execute_single_rule,
                                    ctx,
                                    job=job,
                                    rule=rule,
                                    run_id=run_id,
                                    remote_host=remote_host,
                                    target_root=target_root,
                                    uid=uid,
                                    gid=gid,
                                    progress=progress,
                                    cancel_event=cancel_event,
                                    is_paused=_is_paused,
                                ): rule
                                for rule in selected_rules
                            }
                            for fut in as_completed(fut_map):
                                r = fut_map[fut]
                                ordered_map[r.id] = fut.result()
                        rule_summaries = [ordered_map[r.id] for r in selected_rules if r.id in ordered_map]
                except TransferCancelledError:
                    cancelled = True
                except HostKeyVerificationError as exc:
                    fatal_error = str(exc)
                    host_key_mismatch = True
                    logger.error("任务「%s」因主机密钥校验失败被阻断：%s", job.name, fatal_error)
                except InsufficientDiskSpaceError as exc:
                    fatal_error = str(exc)
                    low_disk = True
                    logger.error("任务「%s」因磁盘空间不足中止：%s", job.name, fatal_error)
                except Exception as exc:
                    if cancel_event.is_set():
                        cancelled = True
                    else:
                        fatal_error = str(exc)
                        logger.error("任务「%s」因致命错误失败：%s", job.name, fatal_error)
                finally:
                    ctx.close()

                if cancel_event.is_set():
                    cancelled = True

                tot_scanned = sum(s.scanned_files for s in rule_summaries)
                tot_dl = sum(s.downloaded_files for s in rule_summaries)
                tot_bytes = sum(s.downloaded_bytes for s in rule_summaries)
                tot_skipped = sum(s.skipped_files for s in rule_summaries)
                tot_failed = sum(s.failed_files for s in rule_summaries)
                tot_pruned = sum(len(s.pruned_dirs) for s in rule_summaries)
                all_errors = [e for s in rule_summaries for e in s.errors]
                if fatal_error:
                    all_errors.insert(0, fatal_error)

                if _is_paused():
                    final_status = JOB_STATUS_PAUSED
                    err_summary = "Paused by user"
                elif cancelled:
                    final_status = JOB_STATUS_CANCELLED
                    err_summary = "Cancelled by user"
                elif fatal_error:
                    final_status = JOB_STATUS_FAILED
                    err_summary = "; ".join(all_errors[:3]) if all_errors else fatal_error
                elif tot_failed > 0 and tot_dl == 0 and len(all_errors) >= len(selected_rules):
                    final_status = JOB_STATUS_FAILED
                    err_summary = "; ".join(all_errors[:3]) if all_errors else None
                elif tot_failed > 0:
                    final_status = JOB_STATUS_PARTIAL
                    err_summary = "; ".join(all_errors[:3]) if all_errors else None
                else:
                    final_status = JOB_STATUS_SUCCESS
                    err_summary = None

                elapsed = round(time.monotonic() - run_started, 3)
                summary_payload = {
                    "tcp_connections_opened": ctx.tcp_connections_opened,
                    "sessions_opened": ctx.sessions_opened,
                    "effective_parallel_rules": effective_parallel,
                    "duration_seconds": elapsed,
                    "rules": [s.to_dict() for s in rule_summaries],
                }

                self.db.finish_job_run(
                    run_id,
                    job_id=job.id,
                    status=final_status,
                    scanned_files=tot_scanned,
                    downloaded_files=tot_dl,
                    downloaded_bytes=tot_bytes,
                    skipped_files=tot_skipped,
                    failed_files=tot_failed,
                    pruned_dirs=tot_pruned,
                    error_message=err_summary,
                    summary=summary_payload,
                )
                progress.finish(final_status)

                logger.info(
                    "任务「%s」结束 [%s]：下载=%d（%d B），跳过=%d，失败=%d，清理目录=%d"
                    "（共享连接共建立 %d 个 TCP 连接、%d 个会话）",
                    job.name,
                    _job_status_label_zh(final_status),
                    tot_dl,
                    tot_bytes,
                    tot_skipped,
                    tot_failed,
                    tot_pruned,
                    ctx.tcp_connections_opened,
                    ctx.sessions_opened,
                )

                if host_key_mismatch:
                    self._emit_event(
                        NotificationEvent(
                            event_type=NotificationEventType.HOST_KEY_MISMATCH,
                            severity="critical",
                            title="SSH host key mismatch blocked",
                            message=(
                                f"Job '{job.name}' connection {conn_row['host']}:{conn_row['port']} "
                                f"presented an unexpected host key; credentials were not sent. {fatal_error or ''}"
                            ),
                            job_id=job.id,
                            job_name=job.name,
                            data={"host": conn_row["host"], "port": conn_row["port"]},
                        )
                    )
                if low_disk:
                    self._emit_event(
                        NotificationEvent(
                            event_type=NotificationEventType.LOW_DISK,
                            severity="critical",
                            title="Low disk space",
                            message=(
                                f"Job '{job.name}' aborted because free disk space dropped below the configured reserve. "
                                f"{fatal_error or ''}"
                            ),
                            job_id=job.id,
                            job_name=job.name,
                            data={"download_dir": str(target_root)},
                        )
                    )

                if tot_dl > 0:
                    filenames: list[str] = []
                    for s in rule_summaries:
                        filenames.extend(s.downloaded_filenames)
                    rules_hit = sum(1 for s in rule_summaries if s.downloaded_files > 0)
                    preview_names = filenames[:10]
                    suffix = " ..." if len(filenames) > 10 else ""
                    msg = (
                        f"Job: {job.name}\n"
                        f"Rules hit: {rules_hit}\n"
                        f"New files: {tot_dl}\n"
                        f"Total bytes: {tot_bytes}\n"
                        f"Duration: {elapsed}s\n"
                        f"Files: {', '.join(preview_names)}{suffix}"
                    )
                    self._emit_event(
                        NotificationEvent(
                            event_type=NotificationEventType.NEW_FILES_SYNCED,
                            severity="info",
                            title="New files synced",
                            message=msg,
                            job_id=job.id,
                            job_name=job.name,
                            data={
                                "job_name": job.name,
                                "rules_hit": rules_hit,
                                "new_files": tot_dl,
                                "total_bytes": tot_bytes,
                                "filenames": preview_names,
                                "duration_seconds": elapsed,
                            },
                        )
                    )

                if final_status == JOB_STATUS_FAILED:
                    self._emit_event(
                        NotificationEvent(
                            event_type=NotificationEventType.JOB_FAILED,
                            severity="error",
                            title="Job failed",
                            message=f"Job '{job.name}' failed: {err_summary or 'unknown error'}",
                            job_id=job.id,
                            job_name=job.name,
                            fingerprint=hashlib.sha256(
                                (err_summary or "unknown error").encode("utf-8", errors="replace")
                            ).hexdigest(),
                            data={"error": err_summary, "run_id": run_id},
                        )
                    )
                elif final_status == JOB_STATUS_SUCCESS:
                    self._emit_event(
                        NotificationEvent(
                            event_type=NotificationEventType.JOB_RECOVERED,
                            severity="info",
                            title="Job recovered",
                            message=f"Job '{job.name}' succeeded after a previous failure.",
                            job_id=job.id,
                            job_name=job.name,
                        )
                    )

                return {
                    "run_id": run_id,
                    "job_id": job.id,
                    "job_name": job.name,
                    "status": final_status,
                    "scanned_files": tot_scanned,
                    "downloaded_files": tot_dl,
                    "downloaded_bytes": tot_bytes,
                    "skipped_files": tot_skipped,
                    "failed_files": tot_failed,
                    "pruned_dirs": tot_pruned,
                    "tcp_connections_opened": ctx.tcp_connections_opened,
                    "sessions_opened": ctx.sessions_opened,
                    "error_message": err_summary,
                    "rules": summary_payload["rules"],
                }
        except TransferCancelledError:
            paused_stop = bool(handle is not None and handle.pause_requested)
            stop_status = JOB_STATUS_PAUSED if paused_stop else JOB_STATUS_CANCELLED
            stop_message = "Paused by user" if paused_stop else "Cancelled by user"
            self.db.finish_job_run(
                run_id or "",
                job_id=job.id,
                status=stop_status,
                scanned_files=0,
                downloaded_files=0,
                downloaded_bytes=0,
                skipped_files=0,
                failed_files=0,
                pruned_dirs=0,
                error_message=stop_message,
                summary={"paused": True} if paused_stop else {"cancelled": True},
            )
            logger.info(
                "任务「%s」结束 [%s]：任务在开始前已%s",
                job.name,
                _job_status_label_zh(stop_status),
                "暂停" if paused_stop else "取消",
            )
            return {
                "run_id": run_id,
                "job_id": job.id,
                "job_name": job.name,
                "status": stop_status,
                "downloaded_files": 0,
                "error_message": stop_message,
            }
        except InsufficientDiskSpaceError as exc:
            logger.error("任务「%s」因磁盘空间不足中止：%s", job.name, exc)
            self._emit_event(
                NotificationEvent(
                    event_type=NotificationEventType.LOW_DISK,
                    severity="critical",
                    title="Low disk space",
                    message=f"Job '{job.name}' aborted due to insufficient disk space: {exc}",
                    job_id=job.id,
                    job_name=job.name,
                )
            )
            if run_id:
                self.db.finish_job_run(
                    run_id,
                    job_id=job.id,
                    status="failed",
                    scanned_files=0,
                    downloaded_files=0,
                    downloaded_bytes=0,
                    skipped_files=0,
                    failed_files=0,
                    pruned_dirs=0,
                    error_message=str(exc),
                    summary={"error": str(exc)},
                )
            self._emit_event(
                NotificationEvent(
                    event_type=NotificationEventType.JOB_FAILED,
                    severity="error",
                    title="Job failed",
                    message=f"Job '{job.name}' failed: {exc}",
                    job_id=job.id,
                    job_name=job.name,
                    fingerprint=hashlib.sha256(str(exc).encode("utf-8")).hexdigest(),
                    data={"error": str(exc), "run_id": run_id},
                )
            )
            return {
                "run_id": run_id,
                "job_id": job.id,
                "job_name": job.name,
                "status": "failed",
                "downloaded_files": 0,
                "error_message": str(exc),
            }
        except Exception as exc:
            logger.exception("任务「%s」在完成前异常中止：%s", job.name, exc)
            if run_id:
                try:
                    self.db.finish_job_run(
                        run_id,
                        job_id=job.id,
                        status="failed",
                        scanned_files=0,
                        downloaded_files=0,
                        downloaded_bytes=0,
                        skipped_files=0,
                        failed_files=0,
                        pruned_dirs=0,
                        error_message=str(exc),
                        summary={"error": str(exc)},
                    )
                except Exception:
                    logger.exception("保存任务「%s」的失败状态时出错", job.name)
            raise
        finally:
            self.locks.clear_job_transfers(job.id)
            self.locks.release(job.id)

    def trigger_async_run(
        self,
        job_ref: str,
        *,
        trigger_type: str = "manual_job",
        only_rule_id: str | None = None,
    ) -> dict[str, str]:
        job = self.db.get_job(job_ref, self.settings.download_dir)
        if not job:
            raise KeyError(f"Job '{job_ref}' not found")
        if job.last_status == JOB_STATUS_PAUSED and trigger_type != "resume":
            if trigger_type in ("schedule", "startup"):
                with log_context_scope(job_id=job.id, job_name=job.name):
                    logger.info(
                        "任务「%s」已暂停，跳过%s触发，恢复后再执行",
                        job.name,
                        _trigger_label_zh(trigger_type),
                    )
                return {"status": "skipped_paused", "job_id": job.id, "job_name": job.name}
            raise JobPausedError(f"Job '{job.name}' is paused; resume it first")
        self._effective_target_root(job)

        rule_obj: DirectoryRuleResponse | None = None
        if only_rule_id:
            matched = [r for r in job.directory_rules if r.id == only_rule_id or r.name == only_rule_id]
            if not matched:
                raise KeyError(f"DirectoryRule '{only_rule_id}' not found in job '{job.name}'")
            rule_obj = matched[0]

        if not self.locks.try_acquire(
            job_id=job.id,
            job_name=job.name,
            run_id="pending",
            trigger_type=trigger_type,
            rule_id=rule_obj.id if rule_obj else None,
        ):
            raise JobAlreadyRunningError(f"Job '{job.name}' is already running")

        run_id: str | None = None
        try:
            run_id = self.db.create_job_run(
                job_id=job.id,
                job_name=job.name,
                trigger_type=trigger_type,
                rule_id=rule_obj.id if rule_obj else None,
                rule_name=rule_obj.name if rule_obj else None,
            )
            self.locks.set_run_id(job.id, run_id)
            thread = threading.Thread(
                target=self.execute_job,
                kwargs={
                    "job_ref": job.id,
                    "trigger_type": trigger_type,
                    "only_rule_id": rule_obj.id if rule_obj else None,
                    "preallocated_run_id": run_id,
                },
                name=f"ff-run-{job.name}",
                daemon=True,
            )
            thread.start()
        except Exception as exc:
            if run_id is not None:
                try:
                    self.db.finish_job_run(
                        run_id,
                        job_id=job.id,
                        status="failed",
                        scanned_files=0,
                        downloaded_files=0,
                        downloaded_bytes=0,
                        skipped_files=0,
                        failed_files=0,
                        pruned_dirs=0,
                        error_message=f"Failed to start job worker: {exc}",
                        summary={"start_error": str(exc)},
                    )
                except Exception:
                    logger.exception("保存任务「%s」的启动失败状态时出错", job.name)
            self.locks.release(job.id)
            raise

        return {
            "run_id": run_id,
            "job_id": job.id,
            "job_name": job.name,
            "rule_id": rule_obj.id if rule_obj else "",
            "status": "running",
        }
