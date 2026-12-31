"""End-to-end SFTP tests: TOFU, pre-auth mismatch block, shared session, pruning, resume, cancellation, dedup preload."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
import time

import paramiko
import pytest

from backend.bootstrap import build_registries
from backend.crypto import CredentialCipher
from backend.db import Database
from backend.engine import JobAlreadyRunningError, SyncEngine
from backend.models import (
    ConnectionPayload,
    DirectoryRulePayload,
    JobExecutionConfig,
    JobPayload,
    TimeFilterConfig,
)
from backend.notifiers.base import NotificationEvent
from backend.settings import Settings
from backend.transports.base import test_connection_profile as run_connection_profile


class CaptureNotifier:
    def __init__(self) -> None:
        self.events: list[NotificationEvent] = []

    def emit(self, event: NotificationEvent) -> None:
        self.events.append(event)


def _make_env(tmp_path: Path, *, capture: CaptureNotifier | None = None):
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
        notifier=capture,
    )
    return settings, db, engine, registries


def _create_sftp_connection(db: Database, sftp_server, name: str = "sftp-conn") -> str:
    row = db.create_connection(
        ConnectionPayload(
            name=name,
            protocol="sftp",
            host=sftp_server.host,
            port=sftp_server.port,
            username=sftp_server.username,
            auth_type="password",
            password=sftp_server.password,
            max_concurrent_sessions=2,
            timeout_seconds=10,
        )
    )
    return row["id"]


def test_tofu_lock_mismatch_blocks_before_password_and_reset(sftp_server, tmp_path: Path) -> None:
    sftp_server.write_remote_file("firmware/cp4/cp4.puf", b"CP4_FW")
    capture = CaptureNotifier()
    settings, db, engine, registries = _make_env(tmp_path, capture=capture)
    conn_id = _create_sftp_connection(db, sftp_server)
    job = db.create_job(
        JobPayload(
            name="tofu-job",
            enabled=True,
            schedule="*/30 * * * *",
            connection_ref="sftp-conn",
            execution=JobExecutionConfig(mode="serial", retry_count=0, retry_delay_seconds=0.1),
            directory_rules=[
                DirectoryRulePayload(name="cp4", remote_path="/firmware/cp4", target_subdir="cp4")
            ],
        ),
        settings.download_dir,
    )

    # First run performs TOFU: discovers and pins host key
    res1 = engine.execute_job(job.id, trigger_type="manual_job")
    assert res1["status"] == "success"
    assert res1["downloaded_files"] == 1
    conn_row = db.get_connection_row(conn_id)
    assert conn_row["host_key_base64"] == sftp_server.host_key.get_base64()
    assert conn_row["host_key_fingerprint"].startswith("SHA256:")
    assert sftp_server.password_auth_attempts == 1

    # Verify test_connection_profile also works with pinned key
    profile = run_connection_profile(
        conn_row,
        transports=registries.transports,
        dialers=registries.dialers,
        proxy_cfg=db.get_network_proxy_config(),
    )
    assert profile["ok"] is True
    assert profile["host_key_newly_pinned"] is False

    # Tamper server host key; password must NOT be sent, mismatch event must fire
    sftp_server.host_key = paramiko.RSAKey.generate(2048)
    sftp_server.reset_counters()
    capture.events.clear()
    res2 = engine.execute_job(job.id, trigger_type="manual_job")
    assert res2["status"] == "failed"
    assert "HOST KEY VERIFICATION FAILED" in (res2["error_message"] or "")
    assert sftp_server.password_auth_attempts == 0
    assert sftp_server.publickey_auth_attempts == 0
    assert any(e.event_type == "security.host_key_mismatch" for e in capture.events)
    assert not engine.locks.is_running(job.id)

    # Reset host key then reconnect pins the new key
    db.reset_connection_host_key(conn_id)
    assert db.get_connection_row(conn_id)["host_key_base64"] is None
    res3 = engine.execute_job(job.id, trigger_type="manual_job")
    assert res3["status"] == "success"
    assert db.get_connection_row(conn_id)["host_key_base64"] == sftp_server.host_key.get_base64()


def test_multi_rule_shared_connection_pruning_dedup_preload_and_reset(
    sftp_server, tmp_path: Path
) -> None:
    ts_old = datetime(2025, 3, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()
    ts_jul = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    ts_aug = datetime(2026, 8, 1, 8, 0, 0, tzinfo=timezone.utc).timestamp()

    sftp_server.write_remote_file("firmware/cp4/cp4_2.8001.puf", b"CP4_MAIN_FW_DATA", mtime=ts_jul)
    sftp_server.write_remote_file("firmware/cp4/sub/cp4_sub_2.8002.puf", b"CP4_SUB_FW_DATA", mtime=ts_aug)
    sftp_server.write_remote_file("firmware/cp4/cp4_1.000_old.puf", b"OLD_FW", mtime=ts_old)
    sftp_server.write_remote_file("firmware/cp4/cp4_beta_test.puf", b"BETA_FW", mtime=ts_jul)
    sftp_server.write_remote_file("firmware/cp4/release_notes.txt", b"NOTES", mtime=ts_jul)
    sftp_server.write_remote_file("firmware/cp4/archive/cp4_archived.puf", b"PRUNED", mtime=ts_aug)
    sftp_server.write_remote_file("firmware/rmc4/rmc4_2.8001.puf", b"RMC4_FW_DATA", mtime=ts_jul)
    sftp_server.write_remote_file("firmware/rmc4/archive/rmc4_archived.puf", b"PRUNED2", mtime=ts_jul)

    settings, db, engine, _ = _make_env(tmp_path)
    _create_sftp_connection(db, sftp_server, name="crestron-sftp")
    job = db.create_job(
        JobPayload(
            name="crestron-firmware",
            enabled=True,
            schedule="*/30 * * * *",
            connection_ref="crestron-sftp",
            execution=JobExecutionConfig(mode="serial", max_parallel_rules=1),
            directory_rules=[
                DirectoryRulePayload(
                    name="cp4-latest",
                    remote_path="/firmware/cp4",
                    target_subdir="cp4",
                    recursive=True,
                    exclude_dirs=["archive"],
                    time_filter=TimeFilterConfig(mode="since", value="2026-06-01T00:00:00Z"),
                    include=["*.puf"],
                    exclude=["*beta*"],
                ),
                DirectoryRulePayload(
                    name="rmc4-latest",
                    remote_path="/firmware/rmc4",
                    target_subdir="",
                    recursive=True,
                    exclude_dirs=["archive"],
                    time_filter=TimeFilterConfig(
                        mode="range", start="2026-01-01T00:00:00Z", end="2026-12-31T23:59:59Z"
                    ),
                    include=["*.puf"],
                ),
            ],
        ),
        settings.download_dir,
    )

    # Prove rule-level O(1) preload: exactly one load per rule, zero per-file dedup DB calls
    load_calls = {"n": 0}
    orig_load = db.load_rule_dedup

    def _counting_load(**kwargs):
        load_calls["n"] += 1
        return orig_load(**kwargs)

    def _forbidden(*args, **kwargs):
        raise AssertionError("per-file dedup SQLite query must not be called during execution")

    db.load_rule_dedup = _counting_load  # type: ignore[method-assign]
    db.check_metadata_downloaded = _forbidden  # type: ignore[method-assign]
    db.check_digest_exists = _forbidden  # type: ignore[method-assign]

    sftp_server.reset_counters()
    result = engine.execute_job(job.id, trigger_type="manual_job")
    assert result["status"] == "success"
    assert result["downloaded_files"] == 3
    assert result["pruned_dirs"] == 2
    assert load_calls["n"] == 2
    assert result["tcp_connections_opened"] == 1
    assert result["sessions_opened"] == 1
    assert sftp_server.tcp_accept_count == 1
    assert sftp_server.sftp_session_count == 1
    assert "/firmware/cp4/archive" not in sftp_server.listed_dirs
    assert "/firmware/rmc4/archive" not in sftp_server.listed_dirs

    cp4_main = settings.download_dir / "cp4" / "cp4_2.8001.puf"
    cp4_sub = settings.download_dir / "cp4" / "sub" / "cp4_sub_2.8002.puf"
    rmc4_main = settings.download_dir / "rmc4" / "rmc4_2.8001.puf"
    assert cp4_main.read_bytes() == b"CP4_MAIN_FW_DATA"
    assert cp4_sub.read_bytes() == b"CP4_SUB_FW_DATA"
    assert rmc4_main.read_bytes() == b"RMC4_FW_DATA"
    assert not list(settings.download_dir.rglob("*.part*"))

    cp4_reasons = result["rules"][0]["reason_counts"]
    assert cp4_reasons["Outdated"] == 1
    assert cp4_reasons["Excluded"] == 1
    assert cp4_reasons["NotIncluded"] == 1

    res_second = engine.execute_job(job.id, trigger_type="manual_job")
    assert res_second["downloaded_files"] == 0
    assert res_second["rules"][0]["reason_counts"]["AlreadyDownloaded"] == 2
    assert res_second["rules"][1]["reason_counts"]["AlreadyDownloaded"] == 1
    assert load_calls["n"] == 4

    # Touch mtime without content change -> DigestExists from in-memory snapshot
    new_mtime = ts_aug + 3600
    os.utime(sftp_server.root_dir / "firmware/cp4/cp4_2.8001.puf", (new_mtime, new_mtime))
    res_digest = engine.execute_job(job.id, trigger_type="manual_job")
    assert res_digest["downloaded_files"] == 0
    assert res_digest["rules"][0]["reason_counts"]["DigestExists"] == 1

    # Reset dedup for only rule 2
    rmc4_rule_id = job.directory_rules[1].id
    assert db.reset_rule_dedup(job.id, rmc4_rule_id) == 1
    res_after_reset = engine.execute_job(job.id, trigger_type="manual_job")
    assert res_after_reset["rules"][0]["downloaded_files"] == 0
    assert res_after_reset["rules"][1]["downloaded_files"] == 1


def test_timeout_reconnect_resumes_part(sftp_server, tmp_path: Path) -> None:
    payload_bytes = bytes((i * 37) % 251 for i in range(128 * 1024))
    mtime = int(datetime(2026, 9, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    sftp_server.write_remote_file("firmware/mc4/mc4_fw.puf", payload_bytes, mtime=mtime)
    sftp_server.configure_stall("firmware/mc4/mc4_fw.puf", offset_gt=65536, seconds=1.2)

    settings, db, engine, _ = _make_env(tmp_path)
    db.set_setting("socket_read_timeout_seconds", "0.25")
    _create_sftp_connection(db, sftp_server, name="mc4-sftp")
    job = db.create_job(
        JobPayload(
            name="mc4-job",
            enabled=True,
            schedule="0 * * * *",
            connection_ref="mc4-sftp",
            execution=JobExecutionConfig(
                mode="serial", retry_count=3, retry_delay_seconds=0.1, timeout_seconds=10
            ),
            directory_rules=[
                DirectoryRulePayload(name="mc4-rule", remote_path="/firmware/mc4", target_subdir="mc4")
            ],
        ),
        settings.download_dir,
    )

    sftp_server.reset_counters()
    res = engine.execute_job(job.id, trigger_type="manual_job")
    assert res["status"] == "success"
    assert res["downloaded_files"] == 1
    dest = settings.download_dir / "mc4" / "mc4_fw.puf"
    assert dest.read_bytes() == payload_bytes
    assert not list(settings.download_dir.rglob("*.part*"))
    assert sftp_server.tcp_accept_count >= 2
    offsets = [off for (path, off) in sftp_server.read_offsets if path.endswith("mc4_fw.puf")]
    assert any(off > 0 for off in offsets), f"expected resumed read offset, got {offsets[:10]}"
    assert res["downloaded_bytes"] < len(payload_bytes)


def test_cancel_aborts_session_keeps_part_and_releases_lock_after_handle_closed(
    sftp_server, tmp_path: Path, monkeypatch
) -> None:
    payload_bytes = b"CANCEL_ME_" * (128 * 1024)  # 1.25 MB
    mtime = int(datetime(2026, 9, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    sftp_server.write_remote_file("firmware/big/big_fw.puf", payload_bytes, mtime=mtime)
    sftp_server.configure_chunk_delay(0.06)

    capture = CaptureNotifier()
    settings, db, engine, _ = _make_env(tmp_path, capture=capture)
    db.set_setting("socket_read_timeout_seconds", "5")
    _create_sftp_connection(db, sftp_server, name="big-sftp", )
    job = db.create_job(
        JobPayload(
            name="big-job",
            enabled=True,
            schedule="0 * * * *",
            connection_ref="big-sftp",
            execution=JobExecutionConfig(mode="serial", retry_count=0, retry_delay_seconds=0.1),
            directory_rules=[
                DirectoryRulePayload(name="big-rule", remote_path="/firmware/big", target_subdir="big")
            ],
        ),
        settings.download_dir,
    )

    started = engine.trigger_async_run(job.id, trigger_type="manual_job")
    assert started["status"] == "running"
    part_path = settings.download_dir / "big" / "big_fw.puf.part"
    meta_path = settings.download_dir / "big" / "big_fw.puf.part.meta"
    deadline = time.time() + 8
    while time.time() < deadline:
        if part_path.exists() and part_path.stat().st_size > 0:
            break
        time.sleep(0.02)
    assert part_path.exists() and part_path.stat().st_size > 0
    assert meta_path.exists()

    # Active run snapshot exposes progress fields
    active = engine.locks.list_active()
    assert active and active[0]["job_id"] == job.id
    assert active[0]["current_file"] == "big_fw.puf"
    assert active[0]["file_total_bytes"] == len(payload_bytes)
    assert active[0]["percent"] > 0

    release_gate = threading.Event()
    original_release = engine.locks.release

    def _gated_release(job_id: str) -> None:
        release_gate.wait(timeout=3)
        original_release(job_id)

    monkeypatch.setattr(engine.locks, "release", _gated_release)
    try:
        cancel_res = engine.cancel_job(job.id)
        assert cancel_res is not None and cancel_res["status"] == "cancelling"
        # API thread must NOT release lock early
        assert engine.locks.is_running(job.id)
        # Concurrent trigger is rejected while cancelling
        with pytest.raises(JobAlreadyRunningError):
            engine.trigger_async_run(job.id, trigger_type="manual_job")
    finally:
        release_gate.set()

    deadline = time.time() + 10
    while time.time() < deadline and engine.locks.is_running(job.id):
        time.sleep(0.02)
    assert not engine.locks.is_running(job.id), "lock must be released after worker exits"

    runs = db.list_job_runs(job_id=job.id, limit=5)
    cancelled_runs = [r for r in runs if r["status"] == "cancelled"]
    assert cancelled_runs, f"expected cancelled run, got {[r['status'] for r in runs]}"
    assert db.get_job(job.id, settings.download_dir).last_status == "cancelled"
    assert part_path.exists() and meta_path.exists()
    assert not (settings.download_dir / "big" / "big_fw.puf").exists()
    assert not any(e.event_type == "job.failed" for e in capture.events)

    # .part file handle is fully closed: rename works on Windows too
    probe = part_path.with_name("big_fw.puf.part.probe")
    part_path.rename(probe)
    probe.rename(part_path)

    # Subsequent run after cancel resumes from kept .part and completes
    sftp_server.configure_chunk_delay(0.0)
    res = engine.execute_job(job.id, trigger_type="manual_job")
    assert res["status"] == "success"
    assert res["downloaded_files"] == 1
    assert (settings.download_dir / "big" / "big_fw.puf").read_bytes() == payload_bytes


def test_non_reentrant_lock_and_pre_seeded_resume(sftp_server, tmp_path: Path) -> None:
    payload_bytes = b"0123456789ABCDEF" * 2048
    mtime = int(datetime(2026, 9, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    sftp_server.write_remote_file("firmware/mc4/mc4_fw.puf", payload_bytes, mtime=mtime)

    settings, db, engine, _ = _make_env(tmp_path)
    _create_sftp_connection(db, sftp_server, name="mc4-sftp")
    job = db.create_job(
        JobPayload(
            name="mc4-job",
            enabled=True,
            schedule="0 * * * *",
            connection_ref="mc4-sftp",
            directory_rules=[
                DirectoryRulePayload(name="mc4-rule", remote_path="/firmware/mc4", target_subdir="mc4")
            ],
        ),
        settings.download_dir,
    )

    dest_dir = settings.download_dir / "mc4"
    dest_dir.mkdir(parents=True, exist_ok=True)
    part_file = dest_dir / "mc4_fw.puf.part"
    meta_file = dest_dir / "mc4_fw.puf.part.meta"
    part_file.write_bytes(payload_bytes[:10240])
    meta_file.write_text(json.dumps({"size": len(payload_bytes), "mtime": mtime}), encoding="utf-8")

    res = engine.execute_job(job.id, trigger_type="manual_job")
    assert res["status"] == "success"
    assert res["downloaded_files"] == 1
    assert res["downloaded_bytes"] == len(payload_bytes) - 10240
    assert (dest_dir / "mc4_fw.puf").read_bytes() == payload_bytes
    assert not part_file.exists()
    assert not meta_file.exists()

    assert engine.locks.try_acquire(
        job_id=job.id, job_name=job.name, run_id="active-lock-test", trigger_type="schedule"
    )
    try:
        sched_res = engine.execute_job(job.id, trigger_type="schedule")
        assert sched_res["status"] == "skipped_locked"
        with pytest.raises(JobAlreadyRunningError):
            engine.execute_job(job.id, trigger_type="manual_job")
    finally:
        engine.locks.release(job.id)
