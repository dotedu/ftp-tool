"""Regression tests for download root policy, single startup log, transfer snapshots, and pause/resume."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import runpy
import sqlite3
import time
import warnings

from fastapi.testclient import TestClient
import pytest
import uvicorn

from backend.bootstrap import build_registries
from backend.crypto import CredentialCipher
from backend.db import Database
from backend.engine import JobPausedError, SyncEngine
from backend.logging_setup import setup_logging
from backend.main import create_app
from backend.models import (
    ConnectionPayload,
    DirectoryRulePayload,
    JobExecutionConfig,
    JobPayload,
    TimeFilterConfig,
)
from backend.notifiers.base import NotificationEvent
from backend.settings import Settings, get_settings, set_settings


class CaptureNotifier:
    def __init__(self) -> None:
        self.events: list[NotificationEvent] = []

    def emit(self, event: NotificationEvent) -> None:
        self.events.append(event)


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    kwargs = {
        "data_dir": tmp_path / "data",
        "download_dir": tmp_path / "download",
        "log_dir": tmp_path / "logs",
        "db_path": tmp_path / "data" / "fileflow.db",
        "log_file": tmp_path / "logs" / "agent.log",
        "tz_name": "UTC",
        "auth_enabled": False,
    }
    kwargs.update(overrides)
    settings = Settings(**kwargs)
    settings.ensure_directories()
    return settings


def _make_env(tmp_path: Path, *, notifier: CaptureNotifier | None = None, **overrides):
    settings = _make_settings(tmp_path, **overrides)
    registries = build_registries()
    db = Database(
        settings.db_path,
        cipher=CredentialCipher(settings.master_key),
        notifier_secret_fields=registries.notifiers.secret_fields_map(),
        settings=settings,
    )
    engine = SyncEngine(
        db,
        settings,
        transports=registries.transports,
        dialers=registries.dialers,
        notifier=notifier,
    )
    return settings, db, engine


def _create_server_connection(db: Database, server, name: str, *, protocol: str = "sftp") -> str:
    row = db.create_connection(
        ConnectionPayload(
            name=name,
            protocol=protocol,
            host=server.host,
            port=server.port,
            username=server.username,
            auth_type="password",
            password=server.password,
            max_concurrent_sessions=2,
            passive_mode=True,
            timeout_seconds=10,
        )
    )
    return row["id"]


# ---------------- Path policy ----------------


def test_download_root_resolution_relative_absolute_and_traversal(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    policy = settings.download_path_policy()

    assert policy.resolve_target_root(None) == settings.download_dir.resolve()
    assert policy.resolve_target_root("") == settings.download_dir.resolve()
    assert policy.resolve_target_root("快思聪/firmware") == (
        settings.download_dir / "快思聪" / "firmware"
    ).resolve()
    with pytest.raises(ValueError):
        policy.resolve_target_root("../outside")
    with pytest.raises(ValueError):
        policy.resolve_target_root("a/../../outside")

    outside = (tmp_path / "outside_abs").resolve()
    # Host mode keeps the legacy absolute target_root capability.
    assert policy.resolve_target_root(str(outside)) == outside


def test_container_rejects_absolute_target_root_outside_allowed_roots(tmp_path: Path) -> None:
    custom = (tmp_path / "custom_root").resolve()
    settings = _make_settings(
        tmp_path, is_container=True, allowed_download_roots=(custom,)
    )
    policy = settings.download_path_policy()

    assert policy.allowed_download_roots == (settings.download_dir.resolve(), custom)
    assert policy.resolve_target_root(str(settings.download_dir / "sub")) == (
        settings.download_dir / "sub"
    ).resolve()
    assert policy.resolve_target_root(str(custom / "fw")) == (custom / "fw").resolve()
    assert policy.resolve_target_root("快思聪/firmware") == (
        settings.download_dir / "快思聪" / "firmware"
    ).resolve()

    outside = (tmp_path / "outside_abs").resolve()
    with pytest.raises(ValueError) as excinfo:
        policy.resolve_target_root(str(outside))
    message = str(excinfo.value)
    assert "container mode" in message
    assert "relative path" in message and "/download" in message


def test_settings_from_env_merges_allowed_download_roots(tmp_path: Path, monkeypatch) -> None:
    download_dir = tmp_path / "download"
    root_a = tmp_path / "root_a"
    download_dir.mkdir()
    root_a.mkdir()
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DOWNLOAD_DIR", str(download_dir))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("ALLOWED_DOWNLOAD_ROOTS", f"{root_a}, {download_dir}, {root_a}")
    monkeypatch.setenv("FILEFLOW_CONTAINER", "1")

    env_settings = Settings.from_env()
    assert env_settings.is_container is True
    assert env_settings.download_dir == download_dir.resolve()
    assert env_settings.allowed_download_roots == (download_dir.resolve(), root_a.resolve())
    assert env_settings.resolve_target_root("nested/dir") == (
        download_dir.resolve() / "nested" / "dir"
    ).resolve()


def test_target_subdir_multilevel_relative_and_absolute_rejection() -> None:
    ok = DirectoryRulePayload(
        name="rmc4", remote_path="/firmware", target_subdir="快思聪/firmware/rmc4/"
    )
    assert ok.target_subdir == "快思聪/firmware/rmc4"
    assert ok.compute_effective_target_subdir() == "快思聪/firmware/rmc4"

    for bad in ("/abs/dir", "C:\\abs\\dir", "../escape", "a/../b", "a/.."):
        with pytest.raises(ValueError):
            DirectoryRulePayload(name="bad", remote_path="/firmware", target_subdir=bad)


def test_db_save_and_api_reject_container_absolute_target_root(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, is_container=True)
    db = Database(
        settings.db_path,
        cipher=CredentialCipher(None),
        settings=settings,
        notifier_secret_fields=build_registries().notifiers.secret_fields_map(),
    )
    conn = db.create_connection(
        ConnectionPayload(
            name="conn", protocol="ftp", host="127.0.0.1", port=1, username="u", password="p"
        )
    )
    payload = JobPayload(
        name="outside-job",
        schedule="0 * * * *",
        connection_ref=conn["id"],
        target_root=str((tmp_path / "outside_abs").resolve()),
        directory_rules=[DirectoryRulePayload(name="r", remote_path="/fw", target_subdir="fw")],
    )
    with pytest.raises(ValueError) as excinfo:
        db.create_job(payload, settings.download_dir)
    assert "container mode" in str(excinfo.value)

    app = create_app(settings)
    with TestClient(app) as client:
        api_conn = client.post(
            "/api/connections",
            json={
                "name": "api-conn",
                "protocol": "ftp",
                "host": "127.0.0.1",
                "port": 1,
                "username": "u",
                "password": "p",
            },
        ).json()
        bad_job = client.post(
            "/api/jobs",
            json={
                "name": "api-bad",
                "schedule": "0 * * * *",
                "connection_ref": api_conn["id"],
                "target_root": str((tmp_path / "outside_abs").resolve()),
                "directory_rules": [{"name": "r", "remote_path": "/fw", "target_subdir": "fw"}],
            },
        )
        assert bad_job.status_code == 400
        assert "container mode" in bad_job.json()["detail"]

        good_job = client.post(
            "/api/jobs",
            json={
                "name": "api-good",
                "schedule": "0 * * * *",
                "connection_ref": api_conn["id"],
                "target_root": "快思聪/firmware",
                "directory_rules": [
                    {"name": "r", "remote_path": "/fw", "target_subdir": "快思聪/firmware/rmc4"}
                ],
            },
        )
        assert good_job.status_code == 201, good_job.text
        assert good_job.json()["effective_target_root"] == str(
            settings.download_dir.resolve() / "快思聪" / "firmware"
        )


def test_legacy_illegal_target_root_stays_readable_but_run_returns_400(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, is_container=True)
    app = create_app(settings)
    with TestClient(app) as client:
        conn = client.post(
            "/api/connections",
            json={
                "name": "legacy-conn",
                "protocol": "ftp",
                "host": "127.0.0.1",
                "port": 1,
                "username": "u",
                "password": "p",
            },
        ).json()
        created = client.post(
            "/api/jobs",
            json={
                "name": "legacy-job",
                "schedule": "0 * * * *",
                "connection_ref": conn["id"],
                "directory_rules": [{"name": "r", "remote_path": "/fw", "target_subdir": "fw"}],
            },
        )
        assert created.status_code == 201
        job_id = created.json()["id"]
        outside = str((tmp_path / "legacy_outside").resolve())
        raw = sqlite3.connect(str(settings.db_path))
        try:
            raw.execute("UPDATE jobs SET target_root = ? WHERE id = ?", (outside, job_id))
            raw.commit()
        finally:
            raw.close()

        listed = client.get("/api/jobs")
        assert listed.status_code == 200
        fetched = client.get(f"/api/jobs/{job_id}")
        assert fetched.status_code == 200
        assert fetched.json()["target_root"] == outside

        run = client.post(f"/api/jobs/{job_id}/run")
        assert run.status_code == 400
        assert "container mode" in run.json()["detail"]


# ---------------- Duplicate startup log ----------------


def _clear_root_handlers() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


def test_setup_logging_is_idempotent_and_prints_startup_once(tmp_path: Path, capsys) -> None:
    log_file = tmp_path / "logs" / "agent.log"
    try:
        for _ in range(3):
            setup_logging(log_file=log_file, level_name="info")
        logging.getLogger("fileflow.main").info("FileFlow Puller started (test)")
        output = capsys.readouterr().out
        assert output.count("FileFlow Puller started") == 1
        assert len(logging.getLogger().handlers) == 3
    finally:
        _clear_root_handlers()


def test_module_entrypoint_passes_app_object_and_logs_start_once(tmp_path: Path, capsys, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    previous = get_settings()
    set_settings(settings)
    captured: list[object] = []

    def _fake_run(app_obj, **kwargs):
        captured.append(app_obj)
        with TestClient(app_obj):
            pass

    monkeypatch.setattr(uvicorn, "run", _fake_run)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            runpy.run_module("backend.main", run_name="__main__")
        assert len(captured) == 1, "module entrypoint must pass the app object instead of re-importing itself"
        assert not isinstance(captured[0], str)
        output = capsys.readouterr().out
        assert output.count("FileFlow Puller started") == 1
    finally:
        set_settings(previous)
        _clear_root_handlers()


# ---------------- Transfers snapshot & pause/resume ----------------


def test_parallel_rules_expose_real_queued_downloading_and_total_speed(
    ftp_server, tmp_path: Path, monkeypatch
) -> None:
    import backend.transports.ftp as ftp_module

    original_read = ftp_module._FtpReader.read

    def _slow_read(self, n: int) -> bytes:
        data = original_read(self, n)
        if data:
            time.sleep(0.05)
        return data

    monkeypatch.setattr(ftp_module._FtpReader, "read", _slow_read)
    mtime = int(datetime(2026, 9, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    payload = b"XFER_" * (64 * 1024)  # 320 KB
    for rel in ("r1/a.puf", "r1/b.puf", "r2/c.puf", "r2/d.puf"):
        ftp_server.write_remote_file(rel, payload, mtime=mtime)
    ftp_server.write_remote_file("r1/skip.txt", b"txt", mtime=mtime)
    ftp_server.write_remote_file("r2/skip.txt", b"txt", mtime=mtime)
    ftp_server.write_remote_file("r1/old.puf", b"old", mtime=mtime - 400 * 86400)
    ftp_server.write_remote_file("r1/pre.puf", b"pre", mtime=mtime)

    settings, db, engine = _make_env(tmp_path)
    conn_id = _create_server_connection(db, ftp_server, "xfer-ftp", protocol="ftp")
    job = db.create_job(
        JobPayload(
            name="xfer-job",
            enabled=True,
            schedule="0 * * * *",
            connection_ref=conn_id,
            execution=JobExecutionConfig(
                mode="parallel", max_parallel_rules=2, retry_count=0, retry_delay_seconds=0.1
            ),
            directory_rules=[
                DirectoryRulePayload(
                    name="rule-one",
                    remote_path="/r1",
                    target_subdir="r1",
                    include=["*.puf"],
                    time_filter=TimeFilterConfig(mode="since", value="2026-01-01"),
                ),
                DirectoryRulePayload(
                    name="rule-two",
                    remote_path="/r2",
                    target_subdir="r2",
                    include=["*.puf"],
                    time_filter=TimeFilterConfig(mode="since", value="2026-01-01"),
                ),
            ],
        ),
        settings.download_dir,
    )
    # Record r1/pre.puf as already downloaded so the filter pipeline excludes it from queued.
    rule_one_id = next(r.id for r in job.directory_rules if r.name == "rule-one")
    db.record_download(
        job_id=job.id,
        rule_id=rule_one_id,
        remote_host=f"{ftp_server.host}:{ftp_server.port}",
        remote_dir="/r1",
        filename="pre.puf",
        mtime=mtime,
        size=3,
        digest="0" * 64,
        local_path=str(settings.download_dir / "r1" / "pre.puf"),
    )

    started = engine.trigger_async_run(job.id, trigger_type="manual_job")
    assert started["status"] == "running"

    deadline = time.time() + 10
    snapshot = None
    while time.time() < deadline:
        snap = engine.transfers_snapshot()
        summary = snap["summary"]
        if (
            summary["active_files"] == 2
            and snap["queued_total"] == 2
            and summary["total_speed_bps"] > 0
        ):
            snapshot = snap
            break
        time.sleep(0.02)
    assert snapshot is not None, f"expected 2 active + 2 queued, last={engine.transfers_snapshot()}"

    downloading = snapshot["downloading"]
    assert len(downloading) == 2
    required_keys = {
        "job_id",
        "job_name",
        "rule_id",
        "rule_name",
        "filename",
        "remote_path",
        "local_path",
        "downloaded_bytes",
        "total_bytes",
        "percent",
        "speed_bps",
        "eta_seconds",
        "started_at",
    }
    for item in downloading:
        assert required_keys <= set(item.keys())
        assert item["job_id"] == job.id
        assert item["total_bytes"] == len(payload)

    queued = snapshot["queued"]
    assert len(queued) == snapshot["queued_total"] == 2
    assert {item["filename"] for item in queued} <= {"a.puf", "b.puf", "c.puf", "d.puf"}
    assert all(item["total_bytes"] == len(payload) for item in queued)
    assert not any(item["filename"] in {"skip.txt", "old.puf", "pre.puf"} for item in queued)
    assert not any(item["filename"] in {"skip.txt", "old.puf", "pre.puf"} for item in downloading)
    assert snapshot["summary"]["active_jobs"] == 1
    assert snapshot["summary"]["total_speed_bps"] == round(
        sum(item["speed_bps"] for item in downloading), 2
    )

    # Active runs stay backward compatible and report aggregate speed across active streams.
    active = engine.locks.list_active()
    assert active and active[0]["job_id"] == job.id
    assert active[0]["speed_bps"] == active[0]["total_speed_bps"]

    deadline = time.time() + 15
    while time.time() < deadline and engine.locks.is_running(job.id):
        time.sleep(0.05)
    assert not engine.locks.is_running(job.id)
    assert db.get_job(job.id, settings.download_dir).last_status == "success"
    final_snap = engine.transfers_snapshot()
    assert final_snap["summary"]["active_files"] == 0
    assert final_snap["queued_total"] == 0
    recent_names = {item["filename"] for item in final_snap["recent"]}
    assert {"a.puf", "b.puf", "c.puf", "d.puf"} <= recent_names
    assert all(item["status"] == "completed" for item in final_snap["recent"] if item["filename"] in {"a.puf", "b.puf", "c.puf", "d.puf"})


def test_pause_resume_keeps_part_protects_orphan_cleanup_and_skips_failure_alert(
    sftp_server, tmp_path: Path
) -> None:
    payload = b"PAUSE_ME_" * (128 * 1024)  # 1.125 MB
    mtime = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())
    sftp_server.write_remote_file("firmware/big/big.puf", payload, mtime=mtime)
    sftp_server.configure_chunk_delay(0.06)

    capture = CaptureNotifier()
    settings, db, engine = _make_env(tmp_path, notifier=capture)
    db.set_setting("part_retention_days", "7")
    conn_id = _create_server_connection(db, sftp_server, "pause-sftp")
    job = db.create_job(
        JobPayload(
            name="pause-job",
            enabled=True,
            schedule="0 * * * *",
            connection_ref=conn_id,
            execution=JobExecutionConfig(mode="serial", retry_count=0, retry_delay_seconds=0.1),
            directory_rules=[
                DirectoryRulePayload(name="big", remote_path="/firmware/big", target_subdir="big")
            ],
        ),
        settings.download_dir,
    )

    started = engine.trigger_async_run(job.id, trigger_type="manual_job")
    assert started["status"] == "running"
    part_path = settings.download_dir / "big" / "big.puf.part"
    meta_path = settings.download_dir / "big" / "big.puf.part.meta"
    deadline = time.time() + 8
    while time.time() < deadline:
        if part_path.exists() and part_path.stat().st_size > 0:
            break
        time.sleep(0.02)
    assert part_path.exists() and meta_path.exists()

    pause_res = engine.pause_job(job.id)
    assert pause_res is not None and pause_res["status"] == "pausing"
    deadline = time.time() + 10
    while time.time() < deadline and engine.locks.is_running(job.id):
        time.sleep(0.02)
    assert not engine.locks.is_running(job.id)

    assert db.get_job(job.id, settings.download_dir).last_status == "paused"
    runs = db.list_job_runs(job_id=job.id, limit=5)
    assert any(r["status"] == "paused" for r in runs)
    assert not any(r["status"] == "cancelled" for r in runs)
    assert not any(e.event_type == "job.failed" for e in capture.events)
    assert part_path.exists() and meta_path.exists()
    assert not (settings.download_dir / "big" / "big.puf").exists()
    # Paused jobs are not force-recovered into failed on restart.
    assert db.recover_interrupted_runs() == (0, 0)
    assert db.get_job(job.id, settings.download_dir).last_status == "paused"

    # A paused job cannot be triggered by schedule/manual runs without resume.
    with pytest.raises(JobPausedError):
        engine.trigger_async_run(job.id, trigger_type="manual_job")

    # 7-day orphan cleanup must skip paused job target directories but still clean other stale .part files.
    old_ts = time.time() - 10 * 86400
    os.utime(part_path, (old_ts, old_ts))
    os.utime(meta_path, (old_ts, old_ts))
    paused_extra = settings.download_dir / "big" / "stale.puf.part"
    paused_extra.write_bytes(b"stale")
    os.utime(paused_extra, (old_ts, old_ts))
    outside_dir = settings.download_dir / "other"
    outside_dir.mkdir(parents=True, exist_ok=True)
    outside_part = outside_dir / "orphan.puf.part"
    outside_part.write_bytes(b"orphan")
    os.utime(outside_part, (old_ts, old_ts))
    removed = engine.cleanup_orphan_parts()
    assert removed == 1
    assert part_path.exists() and meta_path.exists()
    assert paused_extra.exists()
    assert not outside_part.exists()
    os.remove(paused_extra)

    # Resume keeps trigger_type=resume, resumes from .part, skips already-finished files.
    sftp_server.configure_chunk_delay(0.0)
    resumed = engine.resume_job(job.id)
    assert resumed["status"] == "running"
    deadline = time.time() + 15
    while time.time() < deadline and engine.locks.is_running(job.id):
        time.sleep(0.05)
    assert not engine.locks.is_running(job.id)
    job_after = db.get_job(job.id, settings.download_dir)
    assert job_after.last_status == "success"
    assert (settings.download_dir / "big" / "big.puf").read_bytes() == payload
    runs = db.list_job_runs(job_id=job.id, limit=5)
    assert any(r["trigger_type"] == "resume" for r in runs)
    assert not any(e.event_type == "job.failed" for e in capture.events)


def test_many_skipped_files_stay_out_of_recent_without_evicting_completed_or_failed(
    ftp_server, tmp_path: Path
) -> None:
    mtime = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())
    skip_total = 130  # > TRANSFER_RECENT_LIMIT (100)
    ftp_server.write_remote_file("many/done.puf", b"DONE_PAYLOAD", mtime=mtime)
    for idx in range(skip_total):
        ftp_server.write_remote_file(f"many/skip_{idx:03d}.txt", b"txt", mtime=mtime)

    settings = _make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        db = app.state.db
        conn_id = _create_server_connection(db, ftp_server, "skip-ftp", protocol="ftp")
        job = db.create_job(
            JobPayload(
                name="skip-recent-job",
                enabled=True,
                schedule="0 * * * *",
                connection_ref=conn_id,
                execution=JobExecutionConfig(
                    mode="serial", retry_count=0, retry_delay_seconds=0.1
                ),
                directory_rules=[
                    DirectoryRulePayload(
                        name="many",
                        remote_path="/many",
                        target_subdir="many",
                        include=["*.puf"],
                        time_filter=TimeFilterConfig(mode="since", value="2026-01-01"),
                    )
                ],
            ),
            settings.download_dir,
        )
        app.state.engine.locks.add_recent(
            {
                "job_id": "prior-job",
                "job_name": "prior",
                "rule_id": "prior-rule",
                "rule_name": "prior-rule-name",
                "filename": "prior_failed.puf",
                "remote_path": "/prior/prior_failed.puf",
                "local_path": str(settings.download_dir / "prior_failed.puf"),
                "status": "failed",
                "downloaded_bytes": 0,
                "total_bytes": 2048,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "error": "simulated failure",
            }
        )

        assert client.post(f"/api/jobs/{job.id}/run").status_code == 200
        deadline = time.time() + 20
        recent: list[dict] = []
        while time.time() < deadline:
            listed = client.get("/api/jobs").json()
            if not next(j for j in listed if j["id"] == job.id)["is_running"]:
                recent = client.get("/api/transfers").json()["recent"]
                break
            time.sleep(0.05)

        recent_names = {item["filename"] for item in recent}
        assert "prior_failed.puf" in recent_names
        assert "done.puf" in recent_names
        assert all(item["status"] != "skipped" for item in recent)
        assert not any(name.startswith("skip_") for name in recent_names)
        assert next(i for i in recent if i["filename"] == "prior_failed.puf")["status"] == "failed"

        runs = db.list_job_runs(job_id=job.id, limit=5)
        assert runs and runs[0]["skipped_files"] == skip_total
        log_text = settings.log_file.read_text(encoding="utf-8")
        skipped_logs = [
            line for line in log_text.splitlines() if "跳过 " in line and "skip_" in line
        ]
        assert len(skipped_logs) == skip_total
        assert "跳过 " in skipped_logs[0] and "[未匹配包含规则]：未匹配包含规则" in skipped_logs[0]
        assert f"跳过={skip_total}" in log_text
        assert "开始执行任务「skip-recent-job」（触发方式=手动" in log_text
        assert "任务「skip-recent-job」结束 [成功]：" in log_text


# ---------------- GET /api/transfers contract + auth ----------------


def test_transfers_endpoint_auth_and_contract(tmp_path: Path) -> None:
    settings = _make_settings(
        tmp_path,
        auth_enabled=True,
        auth_username="admin",
        auth_password="TransfersPass!42",
        is_container=True,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/api/transfers").status_code == 401
        login = client.post(
            "/api/auth/login", json={"username": "admin", "password": "TransfersPass!42"}
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['token']}"}

        resp = client.get("/api/transfers", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert {"summary", "downloading", "queued", "queued_total", "paused", "recent"} <= set(body.keys())
        assert set(body["summary"].keys()) == {
            "active_files",
            "queued_files",
            "paused_jobs",
            "active_jobs",
            "total_speed_bps",
        }
        assert body["summary"]["active_files"] == 0
        assert body["summary"]["queued_files"] == 0
        assert body["summary"]["paused_jobs"] == 0
        assert body["summary"]["active_jobs"] == 0
        assert body["summary"]["total_speed_bps"] == 0
        assert body["downloading"] == []
        assert body["queued"] == []
        assert body["queued_total"] == 0
        assert body["paused"] == []
        assert body["recent"] == []

        ov = client.get("/api/overview", headers=headers).json()
        assert ov["download_dir"] == str(settings.download_dir)
        assert ov["is_container"] is True
        assert ov["allowed_download_roots"] == [str(p) for p in settings.allowed_download_roots]

        # pause/resume unknown job → 404; pause idle job → 409
        assert client.post("/api/jobs/missing/pause", headers=headers).status_code == 404
        assert client.post("/api/jobs/missing/resume", headers=headers).status_code == 404
        conn = client.post(
            "/api/connections",
            headers=headers,
            json={
                "name": "api-conn",
                "protocol": "ftp",
                "host": "127.0.0.1",
                "port": 1,
                "username": "u",
                "password": "p",
            },
        ).json()
        job = client.post(
            "/api/jobs",
            headers=headers,
            json={
                "name": "idle-job",
                "schedule": "0 * * * *",
                "connection_ref": conn["id"],
                "directory_rules": [{"name": "r", "remote_path": "/fw", "target_subdir": "fw"}],
            },
        ).json()
        assert client.post(f"/api/jobs/{job['id']}/pause", headers=headers).status_code == 409
