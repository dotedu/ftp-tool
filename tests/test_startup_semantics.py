"""Regression tests for restart recovery, TZ fallback warning, and run_on_startup scheduling."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient

from backend.bootstrap import build_registries
from backend.db import (
    INTERRUPTED_BY_RESTART_MESSAGE,
    SCHEMA_SQL,
    Database,
    utc_now_iso,
)
from backend.engine import JobAlreadyRunningError
from backend.main import create_app
from backend.models import (
    ConnectionPayload,
    DirectoryRulePayload,
    JobExecutionConfig,
    JobPayload,
)
from backend.scheduler import JobSchedulerManager
from backend.settings import Settings, get_timezone


def _make_settings(tmp_path: Path) -> Settings:
    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "download",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "data" / "fileflow.db",
        log_file=tmp_path / "logs" / "agent.log",
        tz_name="UTC",
        auth_enabled=False,
    )
    settings.ensure_directories()
    return settings


def _make_db(settings: Settings) -> Database:
    registries = build_registries()
    return Database(
        settings.db_path,
        notifier_secret_fields=registries.notifiers.secret_fields_map(),
    )


def _create_connection(db: Database, name: str = "conn") -> str:
    row = db.create_connection(
        ConnectionPayload(
            name=name,
            protocol="ftp",
            host="192.168.10.40",
            port=21,
            username="sync",
            password="secret",
            auth_type="password",
        )
    )
    return row["id"]


def _create_job(
    db: Database,
    settings: Settings,
    *,
    name: str,
    enabled: bool = True,
    run_on_startup: bool = False,
) -> str:
    conn_id = _create_connection(db, name=f"{name}-conn")
    job = db.create_job(
        JobPayload(
            name=name,
            enabled=enabled,
            run_on_startup=run_on_startup,
            schedule="*/30 * * * *",
            connection_ref=conn_id,
            execution=JobExecutionConfig(mode="serial", retry_count=0, retry_delay_seconds=0.1),
            directory_rules=[DirectoryRulePayload(name="rule", remote_path="/data")],
        ),
        settings.download_dir,
    )
    return job.id


def test_legacy_database_migrates_run_on_startup_column_idempotently(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    legacy_schema = SCHEMA_SQL.replace("    run_on_startup INTEGER NOT NULL DEFAULT 0,\n", "")
    assert "run_on_startup" not in legacy_schema

    raw = sqlite3.connect(settings.db_path)
    try:
        raw.executescript(legacy_schema)
        now = utc_now_iso()
        raw.execute(
            "INSERT INTO connections (id, name, protocol, host, port, username, created_at, updated_at)"
            " VALUES ('legacy-conn', 'legacy', 'ftp', '192.168.10.41', 21, 'sync', ?, ?)",
            (now, now),
        )
        raw.execute(
            "INSERT INTO jobs (id, name, enabled, schedule, connection_id, execution_json, created_at, updated_at)"
            " VALUES ('legacy-job', 'legacy-job', 1, '*/30 * * * *', 'legacy-conn', ?, ?, ?)",
            (JobExecutionConfig().model_dump_json(), now, now),
        )
        raw.commit()
    finally:
        raw.close()

    db = _make_db(settings)
    with db.read_conn() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    assert "run_on_startup" in columns

    jobs = db.list_jobs(settings.download_dir)
    assert [j.name for j in jobs] == ["legacy-job"]
    assert jobs[0].run_on_startup is False
    with db.read_conn() as conn:
        stored = conn.execute(
            "SELECT run_on_startup FROM jobs WHERE id = 'legacy-job'"
        ).fetchone()
    assert int(stored["run_on_startup"]) == 0

    # Re-opening an already migrated database must stay idempotent.
    db_again = _make_db(settings)
    assert db_again.list_jobs(settings.download_dir)[0].run_on_startup is False


def test_startup_recovery_closes_stale_running_state(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = _make_db(settings)
    job_id = _create_job(db, settings, name="stale-job")
    run_id = db.create_job_run(job_id=job_id, job_name="stale-job", trigger_type="schedule")
    assert db.get_job(job_id, settings.download_dir).last_status == "running"

    recovered_runs, recovered_jobs = db.recover_interrupted_runs()
    assert (recovered_runs, recovered_jobs) == (1, 1)

    run = next(r for r in db.list_job_runs(job_id=job_id) if r["id"] == run_id)
    assert run["status"] == "failed"
    assert run["finished_at"]
    assert run["error_message"] == INTERRUPTED_BY_RESTART_MESSAGE

    job = db.get_job(job_id, settings.download_dir)
    assert job.last_status == "failed"
    assert job.last_error == INTERRUPTED_BY_RESTART_MESSAGE

    # Normal trigger bookkeeping keeps working after recovery.
    new_run_id = db.create_job_run(job_id=job_id, job_name="stale-job", trigger_type="schedule")
    assert new_run_id != run_id
    assert db.get_job(job_id, settings.download_dir).last_status == "running"


def test_app_lifespan_recovers_stale_running_state_before_scheduler(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = _make_db(settings)
    job_id = _create_job(db, settings, name="crashed-job")
    db.create_job_run(job_id=job_id, job_name="crashed-job", trigger_type="schedule")

    app = create_app(settings)
    with TestClient(app) as client:
        resp = client.get(f"/api/jobs/{job_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["last_status"] == "failed"
        assert INTERRUPTED_BY_RESTART_MESSAGE in body["last_error"]
        runs = app.state.db.list_job_runs(job_id=job_id)
        assert runs[0]["status"] == "failed"
        assert INTERRUPTED_BY_RESTART_MESSAGE in runs[0]["error_message"]


def test_invalid_tz_warns_with_original_value_and_utc_fallback(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="fileflow.settings"):
        tz = get_timezone("INVALID/ZONE")

    assert tz.key == "UTC"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("INVALID/ZONE" in msg and "UTC" in msg for msg in warnings)


class _RecordingEngine:
    def __init__(self, busy_job_ids: set[str] | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.busy_job_ids = busy_job_ids or set()

    def cleanup_orphan_parts(self) -> int:
        return 0

    def trigger_async_run(
        self,
        job_id: str,
        *,
        trigger_type: str = "manual_job",
        only_rule_id: str | None = None,
    ) -> dict[str, str]:
        if job_id in self.busy_job_ids:
            raise JobAlreadyRunningError(f"Job '{job_id}' is already running")
        self.calls.append((job_id, trigger_type))
        return {"status": "running"}


def test_startup_jobs_trigger_once_on_start_and_never_on_reload(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = _make_db(settings)
    startup_id = _create_job(db, settings, name="startup-on", enabled=True, run_on_startup=True)
    disabled_id = _create_job(db, settings, name="startup-disabled", enabled=False, run_on_startup=True)
    plain_id = _create_job(db, settings, name="no-startup", enabled=True, run_on_startup=False)
    busy_id = _create_job(db, settings, name="startup-busy", enabled=True, run_on_startup=True)
    engine = _RecordingEngine(busy_job_ids={busy_id})
    manager = JobSchedulerManager(db=db, engine=engine, settings=settings)

    async def _drive() -> None:
        manager.start()
        try:
            assert engine.calls == [(startup_id, "startup")]
            manager.reload_all_jobs()
            manager.reload_all_jobs()
            manager.trigger_startup_jobs()
            assert engine.calls == [(startup_id, "startup")]
        finally:
            manager.shutdown()

    asyncio.run(_drive())
    assert disabled_id not in {job_id for job_id, _ in engine.calls}
    assert plain_id not in {job_id for job_id, _ in engine.calls}
    assert busy_id not in {job_id for job_id, _ in engine.calls}
