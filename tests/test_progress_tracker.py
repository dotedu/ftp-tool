"""Regression tests for ProgressTracker files_completed/files_total accounting."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import threading

import pytest

from backend.bootstrap import build_registries
from backend.crypto import CredentialCipher
from backend.db import Database
from backend.engine import JobLockRegistry, ProgressTracker, SyncEngine
from backend.models import (
    ConnectionPayload,
    DirectoryRulePayload,
    JobExecutionConfig,
    JobPayload,
)
from backend.settings import Settings


def _make_tracker() -> tuple[JobLockRegistry, ProgressTracker]:
    locks = JobLockRegistry()
    assert locks.try_acquire(
        job_id="job-1",
        job_name="job",
        run_id="run-1",
        trigger_type="manual_job",
    )
    tracker = ProgressTracker(
        locks,
        job_id="job-1",
        job_name="job",
        run_id="run-1",
        trigger_type="manual_job",
    )
    return locks, tracker


def _snapshot(locks: JobLockRegistry) -> dict:
    info = locks.get("job-1")
    assert info is not None
    return info.snapshot


def test_multi_rule_serial_accumulates_files_total_across_rules() -> None:
    locks, tracker = _make_tracker()
    rules = [("rule-a", 3), ("rule-b", 5), ("rule-c", 2)]
    for name, planned in rules:
        tracker.set_rule(name, planned, rule_key=name)
        snap = _snapshot(locks)
        assert 0 <= snap["files_completed"] <= snap["files_total"]
        for _ in range(planned):
            tracker.finish_file(downloaded=True, transferred=10)
            snap = _snapshot(locks)
            assert 0 <= snap["files_completed"] <= snap["files_total"]
    snap = _snapshot(locks)
    assert snap["files_total"] == 10
    assert snap["files_completed"] == 10
    assert snap["downloaded_files"] == 10


def test_multi_rule_parallel_set_rule_never_overwrites_total() -> None:
    locks, tracker = _make_tracker()
    plans = [("rule-a", 4), ("rule-b", 6), ("rule-c", 10)]
    errors: list[str] = []
    barrier = threading.Barrier(len(plans))

    def _run(rule_key: str, planned: int) -> None:
        try:
            barrier.wait(timeout=5)
            tracker.set_rule(rule_key, planned, rule_key=rule_key)
            for _ in range(planned):
                tracker.start_file("f.bin", rule_key, 100, 0)
                tracker.finish_file(downloaded=True, transferred=100)
                snap = _snapshot(locks)
                if not (0 <= snap["files_completed"] <= snap["files_total"]):
                    errors.append(f"invariant broken: {snap}")
        except Exception as exc:  # pragma: no cover - surfaced via assertion below
            errors.append(repr(exc))

    threads = [threading.Thread(target=_run, args=plan) for plan in plans]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors, errors
    snap = _snapshot(locks)
    assert snap["files_total"] == 20
    assert snap["files_completed"] == 20


def test_skipped_failed_and_retry_count_exactly_once_per_planned_file() -> None:
    locks, tracker = _make_tracker()
    tracker.set_rule("rule-a", 4, rule_key="rule-a")

    # skipped (filtered) file
    tracker.finish_file(downloaded=False, transferred=0)
    snap = _snapshot(locks)
    assert (snap["files_completed"], snap["files_total"]) == (1, 4)
    assert snap["downloaded_files"] == 0

    # retried download: start_file called per attempt, finish_file only on final outcome
    for offset in (0, 32, 64):
        tracker.start_file("retry.bin", "rule-a", 100, offset)
    tracker.finish_file(downloaded=True, transferred=100)
    snap = _snapshot(locks)
    assert (snap["files_completed"], snap["files_total"]) == (2, 4)
    assert snap["downloaded_files"] == 1

    # failed file (exhausted retries)
    tracker.start_file("broken.bin", "rule-a", 100, 0)
    tracker.finish_file(downloaded=False, transferred=0)
    snap = _snapshot(locks)
    assert (snap["files_completed"], snap["files_total"]) == (3, 4)

    # dedup hit
    tracker.finish_file(downloaded=False, transferred=0)
    snap = _snapshot(locks)
    assert (snap["files_completed"], snap["files_total"]) == (4, 4)


def test_set_rule_does_not_double_count_same_rule_key() -> None:
    locks, tracker = _make_tracker()
    tracker.set_rule("rule-a", 3, rule_key="rule-1")
    tracker.set_rule("rule-a", 3, rule_key="rule-1")
    snap = _snapshot(locks)
    assert snap["files_total"] == 3


def _make_env(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "download",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "data" / "fileflow.db",
        log_file=tmp_path / "logs" / "agent.log",
    )
    settings.ensure_directories()
    registries = build_registries()
    db = Database(
        settings.db_path,
        cipher=CredentialCipher(settings.master_key),
        notifier_secret_fields=registries.notifiers.secret_fields_map(),
    )
    engine = SyncEngine(
        db,
        settings,
        transports=registries.transports,
        dialers=registries.dialers,
    )
    return settings, db, engine


@pytest.mark.parametrize("mode,max_parallel", [("serial", 1), ("parallel", 2)])
def test_multi_rule_run_progress_counts_never_exceed_total(
    ftp_server, tmp_path: Path, monkeypatch, mode: str, max_parallel: int
) -> None:
    mtime = int(datetime(2026, 9, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    for name in ("a.puf", "b.puf", "c.txt"):
        ftp_server.write_remote_file(f"r1/{name}", b"R1_" * 32, mtime=mtime)
    for name in ("d.puf", "e.puf", "f.txt"):
        ftp_server.write_remote_file(f"r2/{name}", b"R2_" * 32, mtime=mtime)

    settings, db, engine = _make_env(tmp_path)
    db.create_connection(
        ConnectionPayload(
            name="progress-ftp",
            protocol="ftp",
            host=ftp_server.host,
            port=ftp_server.port,
            username=ftp_server.username,
            password=ftp_server.password,
            max_concurrent_sessions=2,
            passive_mode=True,
            timeout_seconds=10,
        )
    )
    job = db.create_job(
        JobPayload(
            name="progress-job",
            enabled=True,
            schedule="*/30 * * * *",
            connection_ref="progress-ftp",
            execution=JobExecutionConfig(
                mode=mode, max_parallel_rules=max_parallel, retry_count=0, retry_delay_seconds=0.1
            ),
            directory_rules=[
                DirectoryRulePayload(
                    name="rule-one",
                    remote_path="/r1",
                    target_subdir="r1",
                    include=["*.puf"],
                ),
                DirectoryRulePayload(
                    name="rule-two",
                    remote_path="/r2",
                    target_subdir="r2",
                    include=["*.puf"],
                ),
            ],
        ),
        settings.download_dir,
    )

    snapshots: list[dict] = []
    orig_update = engine.locks.update_snapshot

    def _capture(job_id: str, snapshot: dict) -> None:
        snapshots.append(dict(snapshot))
        orig_update(job_id, snapshot)

    monkeypatch.setattr(engine.locks, "update_snapshot", _capture)

    res = engine.execute_job(job.id, trigger_type="manual_job")
    assert res["status"] == "success"
    assert res["downloaded_files"] == 4
    assert res["skipped_files"] == 2
    assert snapshots, "expected progress snapshots"
    for snap in snapshots:
        assert 0 <= snap["files_completed"] <= snap["files_total"], snap
    final = snapshots[-1]
    assert final["files_completed"] == 6
    assert final["files_total"] == 6
