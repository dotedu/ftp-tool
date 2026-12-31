"""Integration tests: FTP proxy tunneling, FTPS TLS reuse, encryption, disk/cleanup, dispatcher, and full REST APIs."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
import pytest

from backend.bootstrap import build_registries
from backend.crypto import CredentialCipher, CryptoError
from backend.db import Database
from backend.engine import SyncEngine
from backend.main import create_app
from backend.models import (
    ConnectionPayload,
    DirectoryRulePayload,
    JobExecutionConfig,
    JobPayload,
    NetworkProxyConfig,
    NotifierPayload,
)
from backend.notifiers.base import NotificationEvent
from backend.notifiers.dispatcher import NotificationDispatcher
from backend.settings import Settings


def _base_settings(tmp_path: Path, **overrides: Any) -> Settings:
    kwargs: dict[str, Any] = dict(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "download",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "data" / "fileflow.db",
        log_file=tmp_path / "logs" / "agent.log",
    )
    kwargs.update(overrides)
    s = Settings(**kwargs)
    s.ensure_directories()
    return s


def _make_engine(settings: Settings, *, notifier: Any = None, master_key: str | None = None):
    registries = build_registries()
    db = Database(
        settings.db_path,
        cipher=CredentialCipher(master_key if master_key is not None else settings.master_key),
        notifier_secret_fields=registries.notifiers.secret_fields_map(),
    )
    engine = SyncEngine(
        db,
        settings,
        transports=registries.transports,
        dialers=registries.dialers,
        notifier=notifier,
    )
    return db, engine, registries


def _ftp_conn_payload(
    name: str,
    server,
    *,
    host: str | None = None,
    protocol: str = "ftp",
    proxy_policy: str = "auto",
    encoding: str = "utf-8",
) -> ConnectionPayload:
    return ConnectionPayload(
        name=name,
        protocol=protocol,
        host=host or server.host,
        port=server.port,
        username=server.username,
        password=server.password,
        proxy_policy=proxy_policy,
        encoding=encoding,
        passive_mode=True,
        timeout_seconds=10,
    )


class CaptureNotifier:
    def __init__(self) -> None:
        self.events: list[NotificationEvent] = []

    def emit(self, event: NotificationEvent) -> None:
        self.events.append(event)


# ---------------- FTP / FTPS / Proxy integration ----------------


def test_ftp_socks5h_proxy_pasv_fallback_and_chinese_space_paths(
    ftp_server, socks5_proxy_factory, tmp_path: Path
) -> None:
    mtime = datetime(2026, 8, 10, 9, 30, 0, tzinfo=timezone.utc).timestamp()
    ftp_server.write_remote_file("快思聪 固件/cp4_cn_release.puf", b"FTP_CHINESE_PATH_PAYLOAD", mtime=mtime)
    ftp_server.write_remote_file("快思聪 固件/archive/old.puf", b"FTP_ARCHIVED", mtime=mtime)

    socks = socks5_proxy_factory(host_map={"nas.internal.test": "127.0.0.1"})
    settings = _base_settings(tmp_path)
    db, engine, _ = _make_engine(settings)
    db.save_network_proxy_config(
        NetworkProxyConfig(
            enabled=True,
            protocol="socks5h",
            host=socks.host,
            port=socks.port,
            default_policy="PROXY",
        )
    )
    # Connection host is an unresolvable domain; SOCKS5h proxy resolves it remotely.
    # PASV returns private 127.0.0.1, so data dial must fall back to control host domain.
    db.create_connection(
        _ftp_conn_payload("local-ftp", ftp_server, host="nas.internal.test", proxy_policy="proxy")
    )
    job = db.create_job(
        JobPayload(
            name="ftp-cn-proxy",
            enabled=True,
            schedule="0 */2 * * *",
            connection_ref="local-ftp",
            directory_rules=[
                DirectoryRulePayload(
                    name="cn-dir",
                    remote_path="/快思聪 固件",
                    target_subdir="快思聪 子目录",
                    recursive=True,
                    exclude_dirs=["archive"],
                    include=["*.puf"],
                )
            ],
        ),
        settings.download_dir,
    )
    res = engine.execute_job(job.id, trigger_type="manual_job")
    assert res["status"] == "success"
    assert res["downloaded_files"] == 1
    out = settings.download_dir / "快思聪 子目录" / "cp4_cn_release.puf"
    assert out.read_bytes() == b"FTP_CHINESE_PATH_PAYLOAD"
    assert not (settings.download_dir / "快思聪 子目录" / "archive" / "old.puf").exists()
    # Control + passive data connections both tunneled with remote domain names
    assert socks.seen_hosts.count("nas.internal.test") >= 2


def test_ftp_http_connect_proxy_preserves_banner_and_chinese_paths(
    ftp_server, http_proxy_factory, tmp_path: Path
) -> None:
    mtime = datetime(2026, 8, 10, 9, 30, 0, tzinfo=timezone.utc).timestamp()
    ftp_server.write_remote_file("快思聪 固件/文件 一.puf", b"HTTP_CONNECT_FTP", mtime=mtime)
    http_proxy = http_proxy_factory(
        host_map={"ftp.example.test": "127.0.0.1"}, require_auth=("u1", "p1")
    )
    settings = _base_settings(tmp_path)
    db, engine, _ = _make_engine(settings)
    db.save_network_proxy_config(
        NetworkProxyConfig(
            enabled=True,
            protocol="http",
            host=http_proxy.host,
            port=http_proxy.port,
            username="u1",
            password="p1",
            default_policy="PROXY",
        )
    )
    db.create_connection(
        _ftp_conn_payload("ftp-http", ftp_server, host="ftp.example.test", proxy_policy="proxy")
    )
    job = db.create_job(
        JobPayload(
            name="ftp-http-job",
            enabled=True,
            schedule="0 * * * *",
            connection_ref="ftp-http",
            directory_rules=[
                DirectoryRulePayload(
                    name="cn-dir",
                    remote_path="/快思聪 固件",
                    target_subdir="中文 目录",
                    include=["*.puf"],
                )
            ],
        ),
        settings.download_dir,
    )
    res = engine.execute_job(job.id, trigger_type="manual_job")
    assert res["status"] == "success", res
    assert (settings.download_dir / "中文 目录" / "文件 一.puf").read_bytes() == b"HTTP_CONNECT_FTP"
    assert any(a.startswith("ftp.example.test:") for a in http_proxy.seen_authorities)


def test_ftp_rest_resume_from_preseeded_part(ftp_server, tmp_path: Path) -> None:
    payload = b"FTP_RESUME_PAYLOAD_" * 512
    mtime = int(datetime(2026, 8, 10, 9, 30, 0, tzinfo=timezone.utc).timestamp())
    ftp_server.write_remote_file("resume/fw.puf", payload, mtime=mtime)
    settings = _base_settings(tmp_path)
    db, engine, _ = _make_engine(settings)
    db.create_connection(_ftp_conn_payload("ftp-resume", ftp_server))
    job = db.create_job(
        JobPayload(
            name="ftp-resume-job",
            enabled=True,
            schedule="0 * * * *",
            connection_ref="ftp-resume",
            directory_rules=[
                DirectoryRulePayload(name="resume", remote_path="/resume", target_subdir="resume")
            ],
        ),
        settings.download_dir,
    )
    dest_dir = settings.download_dir / "resume"
    dest_dir.mkdir(parents=True, exist_ok=True)
    part = dest_dir / "fw.puf.part"
    meta = dest_dir / "fw.puf.part.meta"
    prefix = 8192
    part.write_bytes(payload[:prefix])
    meta.write_text(json.dumps({"size": len(payload), "mtime": mtime}), encoding="utf-8")
    res = engine.execute_job(job.id, trigger_type="manual_job")
    assert res["status"] == "success", res
    assert res["downloaded_files"] == 1
    assert res["downloaded_bytes"] == len(payload) - prefix
    assert (dest_dir / "fw.puf").read_bytes() == payload
    assert not part.exists() and not meta.exists()


def test_ftp_pasv_private_ip_fallback_with_domain_control_host(tmp_path: Path) -> None:
    from conftest import LocalFTPServer

    server = LocalFTPServer(tmp_path / "ftp_root", masquerade_address="10.9.9.9")
    try:
        server.write_remote_file("fw/a.puf", b"PASV_FALLBACK")
        settings = _base_settings(tmp_path)
        db, engine, _ = _make_engine(settings)
        db.create_connection(_ftp_conn_payload("ftp-domain", server, host="localhost"))
        job = db.create_job(
            JobPayload(
                name="pasv-fallback",
                enabled=True,
                schedule="0 * * * *",
                connection_ref="ftp-domain",
                directory_rules=[
                    DirectoryRulePayload(name="fw", remote_path="/fw", target_subdir="fw")
                ],
            ),
            settings.download_dir,
        )
        res = engine.execute_job(job.id, trigger_type="manual_job")
        assert res["status"] == "success", res
        assert (settings.download_dir / "fw" / "a.puf").read_bytes() == b"PASV_FALLBACK"
    finally:
        server.stop()


def test_ftps_tls_session_reuse_and_chinese_paths(ftps_server, tmp_path: Path, monkeypatch) -> None:
    mtime = datetime(2026, 8, 10, 9, 30, 0, tzinfo=timezone.utc).timestamp()
    ftps_server.write_remote_file("加密 目录/固件 一.puf", b"FTPS_TLS_REUSE_PAYLOAD", mtime=mtime)
    monkeypatch.setenv("SSL_CERT_FILE", str(ftps_server.cert_path))
    settings = _base_settings(tmp_path)
    db, engine, _ = _make_engine(settings)
    db.create_connection(
        _ftp_conn_payload("local-ftps", ftps_server, protocol="ftps")
    )
    job = db.create_job(
        JobPayload(
            name="ftps-cn",
            enabled=True,
            schedule="0 * * * *",
            connection_ref="local-ftps",
            directory_rules=[
                DirectoryRulePayload(
                    name="enc",
                    remote_path="/加密 目录",
                    target_subdir="加密 副本",
                    include=["*.puf"],
                )
            ],
        ),
        settings.download_dir,
    )
    res = engine.execute_job(job.id, trigger_type="manual_job")
    assert res["status"] == "success", res
    assert (settings.download_dir / "加密 副本" / "固件 一.puf").read_bytes() == b"FTPS_TLS_REUSE_PAYLOAD"
    assert ftps_server.data_session_reused is True


# ---------------- Encryption ----------------


def test_master_key_encryption_migration_direct_sqlite_and_fail_fast(tmp_path: Path) -> None:
    settings = _base_settings(tmp_path)
    registries = build_registries()
    secret_fields_map = registries.notifiers.secret_fields_map()
    conn_password = "ConnPlainPassword#1"
    proxy_password = "ProxyPlainPassword#2"
    webhook_secret = "WebhookPlainSecret#3"
    bearer = "NotifierBearer#4"

    plain_db = Database(settings.db_path, cipher=CredentialCipher(None), notifier_secret_fields=secret_fields_map)
    plain_db.create_connection(
        ConnectionPayload(
            name="sftp-enc",
            protocol="sftp",
            host="127.0.0.1",
            port=2222,
            username="u",
            password=conn_password,
            private_key="-----BEGIN PRIVATE KEY-----\nKEYMATERIAL1234567890\n-----END PRIVATE KEY-----",
            passphrase="KeyPass#5",
        )
    )
    plain_db.save_network_proxy_config(
        NetworkProxyConfig(enabled=True, protocol="http", host="127.0.0.1", port=8080, username="pu", password=proxy_password)
    )
    plain_db.create_notifier(
        NotifierPayload(
            name="generic-enc",
            channel_type="generic_webhook",
            enabled=True,
            config={"url": "http://127.0.0.1/hook", "bearer_token": bearer, "hmac_secret": webhook_secret},
        ),
        secret_fields_map["generic_webhook"],
    )
    plain_db.create_notifier(
        NotifierPayload(
            name="wecom-enc",
            channel_type="wecom_webhook",
            enabled=True,
            config={"webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=SECRETKEY"},
        ),
        secret_fields_map["wecom_webhook"],
    )

    # Pre-check plaintext exists in options_json before migration
    raw = sqlite3.connect(str(settings.db_path))
    try:
        raw_options = json.loads(
            raw.execute("SELECT options_json FROM connections WHERE name='sftp-enc'").fetchone()[0]
        )
        assert raw_options["password"] == conn_password
        assert raw_options["passphrase"] == "KeyPass#5"
        assert "KEYMATERIAL1234567890" in raw_options["private_key"]
    finally:
        raw.close()

    master_key = "correct-master-key-passphrase"
    cipher = CredentialCipher(master_key)
    enc_db = Database(settings.db_path, cipher=cipher, notifier_secret_fields=secret_fields_map)
    raw = sqlite3.connect(str(settings.db_path))
    try:
        options_json = raw.execute(
            "SELECT options_json FROM connections WHERE name='sftp-enc'"
        ).fetchone()[0]
        migrated = json.loads(options_json)
        assert migrated["password"].startswith("enc:v1:")
        assert conn_password not in options_json
        assert migrated["private_key"].startswith("enc:v1:")
        assert "KEYMATERIAL1234567890" not in options_json
        assert migrated["passphrase"].startswith("enc:v1:")
        legacy_cols = raw.execute(
            "SELECT password, private_key, passphrase FROM connections WHERE name='sftp-enc'"
        ).fetchone()
        assert legacy_cols == (None, None, None)
        proxy_raw = raw.execute(
            "SELECT value FROM app_settings WHERE key='network_proxy_config'"
        ).fetchone()[0]
        assert "enc:v1:" in proxy_raw and proxy_password not in proxy_raw
        notif_rows = dict(raw.execute("SELECT name, config_json FROM notifiers").fetchall())
        assert "enc:v1:" in notif_rows["generic-enc"]
        assert bearer not in notif_rows["generic-enc"] and webhook_secret not in notif_rows["generic-enc"]
        assert "enc:v1:" in notif_rows["wecom-enc"] and "SECRETKEY" not in notif_rows["wecom-enc"]
    finally:
        raw.close()

    # Decryption roundtrip
    row = enc_db.get_connection_row("sftp-enc")
    assert row["options"]["password"] == conn_password
    assert row["options"]["passphrase"] == "KeyPass#5"
    assert "KEYMATERIAL1234567890" in row["options"]["private_key"]
    proxy_cfg = enc_db.get_network_proxy_config()
    assert proxy_cfg.password == proxy_password
    generic_row = enc_db.get_notifier_row_raw("generic-enc")
    assert generic_row is not None
    cfg = enc_db.decrypt_notifier_config(generic_row, secret_fields_map["generic_webhook"])
    assert cfg["bearer_token"] == bearer and cfg["hmac_secret"] == webhook_secret

    # New writes are encrypted at rest as well
    enc_db.create_connection(
        ConnectionPayload(name="new-enc", protocol="ftp", host="127.0.0.1", port=21, username="u", password="NewConnPass#6")
    )
    raw = sqlite3.connect(str(settings.db_path))
    try:
        new_options_json = raw.execute(
            "SELECT options_json FROM connections WHERE name='new-enc'"
        ).fetchone()[0]
        new_pw = json.loads(new_options_json)["password"]
        assert new_pw.startswith("enc:v1:") and "NewConnPass#6" not in new_options_json
    finally:
        raw.close()

    # Wrong key or missing key must fail fast at startup
    with pytest.raises(CryptoError):
        Database(settings.db_path, cipher=CredentialCipher("wrong-master-key"), notifier_secret_fields=secret_fields_map)
    with pytest.raises(CryptoError):
        Database(settings.db_path, cipher=CredentialCipher(None), notifier_secret_fields=secret_fields_map)


# ---------------- Disk watermark & orphan .part cleanup ----------------


def test_disk_watermark_blocks_download_and_emits_low_disk(ftp_server, tmp_path: Path, monkeypatch) -> None:
    ftp_server.write_remote_file("fw/a.puf", b"DISK_WATERMARK_TEST")
    capture = CaptureNotifier()
    settings = _base_settings(tmp_path)
    settings.min_free_disk_mb = 512
    db, engine, _ = _make_engine(settings, notifier=capture)
    db.create_connection(_ftp_conn_payload("ftp-disk", ftp_server))
    job = db.create_job(
        JobPayload(
            name="disk-job",
            enabled=True,
            schedule="0 * * * *",
            connection_ref="ftp-disk",
            directory_rules=[
                DirectoryRulePayload(name="fw", remote_path="/fw", target_subdir="fw")
            ],
        ),
        settings.download_dir,
    )
    calls = {"n": 0}

    def fake_disk_usage(_path):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(total=10**12, used=0, free=10**12)
        return SimpleNamespace(total=10**12, used=10**12 - 1024, free=1024)

    monkeypatch.setattr(shutil, "disk_usage", fake_disk_usage)
    res = engine.execute_job(job.id, trigger_type="manual_job")
    assert res["status"] == "failed"
    assert "Insufficient disk space" in (res["error_message"] or "")
    assert not (settings.download_dir / "fw" / "a.puf").exists()
    assert any(e.event_type == "storage.low_disk" for e in capture.events)
    assert any(e.event_type == "job.failed" for e in capture.events)
    assert not engine.locks.is_running(job.id)


def test_orphan_part_cleanup_respects_retention_and_active_dirs(tmp_path: Path) -> None:
    settings = _base_settings(tmp_path)
    db, engine, _ = _make_engine(settings)
    db.set_setting("part_retention_days", "7")
    root = settings.download_dir
    active_dir = root / "active_job"
    old_dir = root / "old_job"
    active_dir.mkdir(parents=True, exist_ok=True)
    old_dir.mkdir(parents=True, exist_ok=True)
    old_ts = time.time() - 10 * 86400
    recent_ts = time.time() - 60

    old_part = old_dir / "a.puf.part"
    old_meta = old_dir / "a.puf.part.meta"
    old_part.write_bytes(b"old")
    old_meta.write_text("{}", encoding="utf-8")
    orphan_meta = old_dir / "gone.puf.part.meta"
    orphan_meta.write_text("{}", encoding="utf-8")
    recent_part = old_dir / "recent.puf.part"
    recent_part.write_bytes(b"new")
    active_part = active_dir / "live.puf.part"
    active_part.write_bytes(b"live")
    for p in (old_part, old_meta, orphan_meta, active_part):
        os.utime(p, (old_ts, old_ts))
    os.utime(recent_part, (recent_ts, recent_ts))

    removed = engine.cleanup_orphan_parts(active_dirs={active_dir})
    assert removed == 2  # old .part (with its .meta) + orphan .part.meta
    assert not old_part.exists()
    assert not old_meta.exists()
    assert not orphan_meta.exists()
    assert recent_part.exists()
    assert active_part.exists()


# ---------------- Notification dispatcher ----------------


def test_dispatcher_new_files_single_summary_aggregation(ftp_server, tmp_path: Path, http_stub) -> None:
    mtime = datetime(2026, 8, 10, 9, 30, 0, tzinfo=timezone.utc).timestamp()
    expected_bytes = 0
    for i in range(12):
        content = f"FILE-{i:02d}-".encode() * 5
        expected_bytes += len(content)
        ftp_server.write_remote_file(f"batch/f{i:02d}.puf", content, mtime=mtime)

    settings = _base_settings(tmp_path)
    registries = build_registries()
    db = Database(
        settings.db_path,
        cipher=CredentialCipher(None),
        notifier_secret_fields=registries.notifiers.secret_fields_map(),
    )
    dispatcher = NotificationDispatcher(
        db=db,
        registry=registries.notifiers,
        dialers=registries.dialers,
        settings=settings,
        cooldown_default_minutes=360,
    )
    dispatcher.start()
    try:
        db.create_notifier(
            NotifierPayload(
                name="hook",
                channel_type="generic_webhook",
                enabled=True,
                config={"url": http_stub.url("/hook"), "hmac_secret": "secret-xyz"},
            ),
            registries.notifiers.secret_fields_map()["generic_webhook"],
        )
        db.create_connection(_ftp_conn_payload("ftp-batch", ftp_server))
        job = db.create_job(
            JobPayload(
                name="batch-job",
                enabled=True,
                schedule="0 * * * *",
                connection_ref="ftp-batch",
                directory_rules=[
                    DirectoryRulePayload(name="batch", remote_path="/batch", target_subdir="batch")
                ],
            ),
            settings.download_dir,
        )
        engine = SyncEngine(
            db,
            settings,
            transports=registries.transports,
            dialers=registries.dialers,
            notifier=dispatcher,
        )
        res = engine.execute_job(job.id, trigger_type="manual_job")
        assert res["status"] == "success"
        assert res["downloaded_files"] == 12
        assert dispatcher.flush(timeout=5.0)
        # Single aggregated notification for the whole run, never per-file
        assert len(http_stub.requests) == 1
        body = json.loads(http_stub.requests[0]["body"])
        assert body["event_type"] == "job.new_files_synced"
        data = body["data"]
        assert data["job_name"] == "batch-job"
        assert data["rules_hit"] == 1
        assert data["new_files"] == 12
        assert data["total_bytes"] == expected_bytes
        assert len(data["filenames"]) == 10
        assert "duration_seconds" in data
        assert "batch-job" in body["message"]
        assert "New files: 12" in body["message"]
    finally:
        dispatcher.stop()


def test_dispatcher_cooldown_recovery_high_priority_and_failure_isolation(
    tmp_path: Path, http_stub
) -> None:
    settings = _base_settings(tmp_path)
    registries = build_registries()
    db = Database(
        settings.db_path,
        cipher=CredentialCipher(None),
        notifier_secret_fields=registries.notifiers.secret_fields_map(),
    )
    dispatcher = NotificationDispatcher(
        db=db,
        registry=registries.notifiers,
        dialers=registries.dialers,
        settings=settings,
        cooldown_default_minutes=360,
    )
    dispatcher.start()
    try:
        db.create_notifier(
            NotifierPayload(
                name="hook",
                channel_type="generic_webhook",
                enabled=True,
                config={"url": http_stub.url("/hook")},
            ),
            registries.notifiers.secret_fields_map()["generic_webhook"],
        )
        assert dispatcher._cooldown_minutes() == 360

        def _count() -> int:
            assert dispatcher.flush(timeout=5.0)
            return len(http_stub.requests)

        # Normal -> failed immediate send
        ev_fail = NotificationEvent(
            event_type="job.failed",
            severity="error",
            title="Job failed",
            message="Job 'j1' failed: connection refused",
            job_id="job-1",
            job_name="j1",
            fingerprint="fp-1",
        )
        dispatcher.emit(ev_fail)
        assert _count() == 1
        assert json.loads(http_stub.requests[-1]["body"])["event_type"] == "job.failed"

        # Same job, same fingerprint within 6h cooldown -> silently suppressed
        dispatcher.emit(ev_fail)
        assert _count() == 1
        state = db.get_notification_state("job-1", "job.failed")
        assert state is not None and int(state["in_failure"]) == 1
        assert state["last_fingerprint"] == "fp-1"

        # Different fingerprint -> immediate send
        ev_fail2 = NotificationEvent(
            event_type="job.failed",
            severity="error",
            title="Job failed",
            message="Job 'j1' failed: auth denied",
            job_id="job-1",
            job_name="j1",
            fingerprint="fp-2",
        )
        dispatcher.emit(ev_fail2)
        assert _count() == 2

        # Recovery -> 1 notification and clears state
        ev_recover = NotificationEvent(
            event_type="job.recovered",
            severity="info",
            title="Job recovered",
            message="Job 'j1' succeeded",
            job_id="job-1",
            job_name="j1",
        )
        dispatcher.emit(ev_recover)
        assert _count() == 3
        assert json.loads(http_stub.requests[-1]["body"])["event_type"] == "job.recovered"
        assert db.get_notification_state("job-1", "job.failed") is None
        # Second recovery without failure state is suppressed
        dispatcher.emit(ev_recover)
        assert _count() == 3

        # High priority events always delivered immediately
        dispatcher.emit(
            NotificationEvent(
                event_type="security.host_key_mismatch",
                severity="critical",
                title="SSH host key mismatch blocked",
                message="blocked",
            )
        )
        dispatcher.emit(
            NotificationEvent(
                event_type="storage.low_disk",
                severity="critical",
                title="Low disk space",
                message="low",
            )
        )
        assert _count() == 5

        # Cooldown expiry check: age state beyond cooldown -> same fingerprint sent again
        dispatcher.emit(ev_fail)
        assert _count() == 6
        old_iso = datetime(2020, 1, 1, tzinfo=timezone.utc).isoformat()
        db.upsert_notification_state(
            "job-1", "job.failed", last_fingerprint="fp-1", last_sent_at=old_iso, in_failure=True
        )
        dispatcher.emit(ev_fail)
        assert _count() == 7
    finally:
        dispatcher.stop()

    # Notification delivery failure must not break job status or lock release
    settings2 = _base_settings(tmp_path / "iso")
    registries2 = build_registries()
    db2 = Database(
        settings2.db_path,
        cipher=CredentialCipher(None),
        notifier_secret_fields=registries2.notifiers.secret_fields_map(),
    )
    dispatcher2 = NotificationDispatcher(
        db=db2,
        registry=registries2.notifiers,
        dialers=registries2.dialers,
        settings=settings2,
        cooldown_default_minutes=360,
    )
    dispatcher2.start()
    try:
        db2.create_notifier(
            NotifierPayload(
                name="dead",
                channel_type="generic_webhook",
                enabled=True,
                config={"url": "http://127.0.0.1:1/dead"},
            ),
            registries2.notifiers.secret_fields_map()["generic_webhook"],
        )
        # Fake engine event emission on empty job success
        db2.create_connection(
            ConnectionPayload(name="c", protocol="ftp", host="127.0.0.1", port=1, username="u", password="p")
        )
        job = db2.create_job(
            JobPayload(
                name="empty-job",
                enabled=True,
                schedule="0 * * * *",
                connection_ref="c",
                directory_rules=[],
            ),
            settings2.download_dir,
        )
        engine2 = SyncEngine(
            db2,
            settings2,
            transports=registries2.transports,
            dialers=registries2.dialers,
            notifier=dispatcher2,
        )
        res = engine2.execute_job(job.id, trigger_type="manual_job")
        assert res["status"] == "success"
        assert dispatcher2.flush(timeout=5.0)
        assert not engine2.locks.is_running(job.id)
        assert db2.get_job(job.id, settings2.download_dir).last_status == "success"
    finally:
        dispatcher2.stop()


# ---------------- Full FastAPI REST suite ----------------


def test_full_rest_api_contracts_and_secret_masking(
    tmp_path: Path, sftp_server, ftp_server, ftps_server, http_stub, monkeypatch
) -> None:
    mtime = datetime(2026, 8, 10, 9, 30, 0, tzinfo=timezone.utc).timestamp()
    sftp_server.write_remote_file("firmware/cp4/cp4_2.9000.puf", b"SFTP_CP4_2900", mtime=mtime)
    sftp_server.write_remote_file("firmware/cp4/archive/skip.puf", b"SFTP_SKIP", mtime=mtime)
    ftp_server.write_remote_file("FTP 目录/a.puf", b"FTP_A", mtime=mtime)

    chinese_download_root = tmp_path / "volume2" / "智能公共资源" / "快思聪 固件库"
    settings = _base_settings(
        tmp_path,
        download_dir=chinese_download_root,
        auth_enabled=True,
        auth_username="admin",
        auth_password="TestConsolePassword!42",
    )
    app = create_app(settings)
    headers: dict[str, str] = {}
    with TestClient(app) as client:
        # health + auth
        assert client.get("/api/health").json() == {"status": "ok"}
        assert client.get("/api/overview").status_code == 401
        st = client.get("/api/auth/status").json()
        assert st["auth_enabled"] is True and st["authenticated"] is False
        login = client.post("/api/auth/login", json={"username": "admin", "password": "TestConsolePassword!42"})
        assert login.status_code == 200
        token = login.json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/auth/status", headers=headers).json()["authenticated"] is True

        # capabilities
        caps = client.get("/api/capabilities", headers=headers).json()
        assert {c["scheme"] for c in caps["dialers"]} == {"direct", "socks5", "socks5h", "http"}
        assert {c["protocol_id"] for c in caps["transports"]} == {"sftp", "ftp", "ftps"}
        assert len(caps["notifiers"]) == 6
        for section in ("dialers", "transports", "notifiers"):
            for cap in caps[section]:
                assert "config_schema" in cap
        assert caps["credential_encryption_enabled"] is False

        # overview
        ov = client.get("/api/overview", headers=headers)
        assert ov.status_code == 200
        ovj = ov.json()
        for key in (
            "stats",
            "active_runs",
            "active_sessions",
            "active_sessions_total",
            "server_time",
            "disk_remaining_bytes",
            "credential_encryption_enabled",
            "jobs",
            "recent_runs",
        ):
            assert key in ovj
        assert {"utc", "local", "timezone"} <= set(ovj["server_time"].keys())
        assert ovj["credential_encryption_enabled"] is False
        assert isinstance(ovj["disk_remaining_bytes"], int)

        # connections CRUD + test + reset host key + masked edit preserves secret
        conn_payload = {
            "name": "crestron-sftp",
            "protocol": "sftp",
            "host": sftp_server.host,
            "port": sftp_server.port,
            "username": sftp_server.username,
            "auth_type": "password",
            "password": sftp_server.password,
            "max_concurrent_sessions": 2,
            "timeout_seconds": 10,
        }
        created = client.post("/api/connections", json=conn_payload, headers=headers)
        assert created.status_code == 201, created.text
        conn = created.json()
        assert conn["options"]["password"] == "••••••••"
        assert conn["options"]["auth_type"] == "password"
        assert sftp_server.password not in created.text
        cid = conn["id"]

        listed = client.get("/api/connections", headers=headers)
        assert listed.status_code == 200 and sftp_server.password not in listed.text

        tested = client.post(f"/api/connections/{cid}/test", headers=headers)
        assert tested.status_code == 200 and tested.json()["ok"] is True, tested.text
        assert tested.json()["host_key_base64"] == sftp_server.host_key.get_base64()
        conns = client.get("/api/connections", headers=headers).json()
        row = next(c for c in conns if c["id"] == cid)
        assert row["host_key_pinned"] is True

        reset = client.post(f"/api/connections/{cid}/reset-host-key", headers=headers)
        assert reset.status_code == 200 and reset.json()["host_key_pinned"] is False

        # Adhoc test with existing_id + masked password
        adhoc = client.post(
            "/api/connections/test",
            json={"existing_id": cid, "connection": {**conn_payload, "password": "••••••••", "name": "crestron-sftp"}},
            headers=headers,
        )
        assert adhoc.status_code == 200 and adhoc.json()["ok"] is True, adhoc.text

        # Update with masked password keeps original secret
        upd = client.put(
            f"/api/connections/{cid}",
            json={**conn_payload, "password": "••••••••", "max_concurrent_sessions": 3},
            headers=headers,
        )
        assert upd.status_code == 200, upd.text
        assert upd.json()["max_concurrent_sessions"] == 3
        assert upd.json()["options"]["password"] == "••••••••"
        re_test = client.post(f"/api/connections/{cid}/test", headers=headers)
        assert re_test.json()["ok"] is True

        # FTP connection for jobs
        ftp_conn = client.post(
            "/api/connections",
            json={
                "name": "local-ftp",
                "protocol": "ftp",
                "host": ftp_server.host,
                "port": ftp_server.port,
                "username": ftp_server.username,
                "password": ftp_server.password,
                "passive_mode": True,
                "encoding": "utf-8",
            },
            headers=headers,
        )
        assert ftp_conn.status_code == 201, ftp_conn.text
        ftp_cid = ftp_conn.json()["id"]

        # Proxy config & route tests
        proxy_get = client.get("/api/network/proxy", headers=headers)
        assert proxy_get.status_code == 200
        assert proxy_get.json()["enabled"] is False
        assert any(r["pattern"] == "127.0.0.0/8" for r in proxy_get.json()["rules"])
        proxy_put = client.put(
            "/api/network/proxy",
            json={
                "enabled": True,
                "protocol": "socks5h",
                "host": "127.0.0.1",
                "port": 1080,
                "username": "pu",
                "password": "ProxySecret#1",
                "default_policy": "PROXY",
                "rules": [
                    {"type": "ip_cidr", "pattern": "127.0.0.0/8", "action": "DIRECT", "enabled": True}
                ],
            },
            headers=headers,
        )
        assert proxy_put.status_code == 200, proxy_put.text
        assert proxy_put.json()["password_masked"] == "••••••••"
        assert "ProxySecret#1" not in proxy_put.text
        # Keep original password via masked value
        proxy_put2 = client.put(
            "/api/network/proxy",
            json={**proxy_put.json(), "password": "••••••••"},
            headers=headers,
        )
        assert proxy_put2.status_code == 200 and proxy_put2.json()["has_password"] is True

        rt_direct = client.post(
            "/api/network/route-test",
            json={"target_host": "127.0.0.1", "target_port": ftp_server.port, "proxy_policy": "auto", "probe": True},
            headers=headers,
        )
        assert rt_direct.status_code == 200, rt_direct.text
        rtd = rt_direct.json()
        assert rtd["action"] == "DIRECT" and rtd["ok"] is True and isinstance(rtd["latency_ms"], float)
        rt_proxy = client.post(
            "/api/network/route-test",
            json={"target_host": "example.org", "target_port": 443, "proxy_policy": "auto", "probe": False},
            headers=headers,
        )
        assert rt_proxy.status_code == 200
        assert rt_proxy.json()["action"] == "PROXY" and rt_proxy.json()["latency_ms"] is None

        # Notifiers CRUD + masking + test endpoints
        notifier_create = client.post(
            "/api/notifiers",
            json={
                "name": "hook",
                "channel_type": "wecom_webhook",
                "enabled": True,
                "config": {"webhook_url": http_stub.url("/wecom")},
                "proxy_policy": "direct",
            },
            headers=headers,
        )
        assert notifier_create.status_code == 201, notifier_create.text
        nj = notifier_create.json()
        assert nj["config"]["webhook_url"] == "••••••••"
        assert "webhook_url" in nj["config"]
        nid = nj["id"]
        notifiers = client.get("/api/notifiers", headers=headers)
        assert notifiers.status_code == 200 and "/wecom" not in notifiers.text
        upd_n = client.put(
            f"/api/notifiers/{nid}",
            json={
                "name": "hook",
                "channel_type": "wecom_webhook",
                "enabled": True,
                "config": {"webhook_url": "••••••••"},
                "proxy_policy": "direct",
            },
            headers=headers,
        )
        assert upd_n.status_code == 200 and upd_n.json()["config"]["webhook_url"] == "••••••••"
        before_count = len(http_stub.requests)
        test_n = client.post(f"/api/notifiers/{nid}/test", headers=headers)
        assert test_n.status_code == 200 and test_n.json()["ok"] is True, test_n.text
        assert len(http_stub.requests) == before_count + 1
        assert json.loads(http_stub.requests[-1]["body"])["msgtype"] == "markdown"
        adhoc_n = client.post(
            "/api/notifiers/test",
            json={
                "existing_id": nid,
                "notifier": {
                    "name": "hook",
                    "channel_type": "wecom_webhook",
                    "enabled": True,
                    "config": {"webhook_url": "••••••••"},
                    "proxy_policy": "direct",
                },
            },
            headers=headers,
        )
        assert adhoc_n.status_code == 200 and adhoc_n.json()["ok"] is True, adhoc_n.text

        # Jobs CRUD + previews + run + cancel(not running) + dedup reset + runs/logs/log download
        job_payload = {
            "name": "sftp-sync",
            "enabled": True,
            "schedule": "*/30 * * * *",
            "connection_ref": ftp_cid,
            "directory_rules": [
                {
                    "name": "ftp-cn",
                    "remote_path": "/FTP 目录",
                    "target_subdir": "FTP 子目录",
                    "include": ["*.puf"],
                }
            ],
        }
        created_job = client.post("/api/jobs", json=job_payload, headers=headers)
        assert created_job.status_code == 201, created_job.text
        job = created_job.json()
        jid = job["id"]
        rule_id = job["directory_rules"][0]["id"]
        assert client.get(f"/api/jobs/{jid}", headers=headers).status_code == 200
        assert len(client.get("/api/jobs", headers=headers).json()) == 1

        upd_job = client.put(
            f"/api/jobs/{jid}",
            json={**job_payload, "name": "sftp-sync-updated"},
            headers=headers,
        )
        assert upd_job.status_code == 200 and upd_job.json()["name"] == "sftp-sync-updated"
        toggled = client.post(f"/api/jobs/{jid}/toggle", json={"enabled": False}, headers=headers)
        assert toggled.status_code == 200 and toggled.json()["enabled"] is False
        toggled_on = client.post(f"/api/jobs/{jid}/toggle", json={"enabled": True}, headers=headers)
        assert toggled_on.json()["enabled"] is True

        cron = client.post("/api/jobs/preview-cron", json={"schedule": "*/30 * * * *", "count": 5}, headers=headers)
        assert cron.status_code == 200 and cron.json()["valid"] is True and len(cron.json()["next_runs"]) == 5

        preview_rule = client.post(
            f"/api/jobs/{jid}/rules/{rule_id}/preview", headers=headers
        )
        assert preview_rule.status_code == 200, preview_rule.text
        assert preview_rule.json()["will_download_count"] == 1

        preview_draft = client.post(
            "/api/jobs/preview-rule",
            json={
                "connection_ref": ftp_cid,
                "job_name": "draft",
                "rule": {"name": "draft-rule", "remote_path": "/FTP 目录", "target_subdir": "x"},
            },
            headers=headers,
        )
        assert preview_draft.status_code == 200, preview_draft.text
        assert preview_draft.json()["will_download_count"] == 1
        assert not (chinese_download_root / "x" / "a.puf").exists()

        # Cancel when not running -> 409
        assert client.post(f"/api/jobs/{jid}/cancel", headers=headers).status_code == 409

        run_res = client.post(f"/api/jobs/{jid}/run", headers=headers)
        assert run_res.status_code == 200, run_res.text
        deadline = time.time() + 10
        while time.time() < deadline:
            listed_jobs = client.get("/api/jobs", headers=headers).json()
            if not next(j for j in listed_jobs if j["id"] == jid)["is_running"]:
                break
            time.sleep(0.05)
        assert (chinese_download_root / "FTP 子目录" / "a.puf").read_bytes() == b"FTP_A"

        # single rule run
        rule_run = client.post(f"/api/jobs/{jid}/rules/{rule_id}/run", headers=headers)
        assert rule_run.status_code == 200
        deadline = time.time() + 10
        while time.time() < deadline:
            listed_jobs = client.get("/api/jobs", headers=headers).json()
            if not next(j for j in listed_jobs if j["id"] == jid)["is_running"]:
                break
            time.sleep(0.05)

        runs = client.get("/api/runs", headers=headers)
        assert runs.status_code == 200 and len(runs.json()) >= 2
        logs_res = client.get("/api/logs", headers=headers)
        assert logs_res.status_code == 200
        log_text = logs_res.text
        assert sftp_server.password not in log_text
        assert ftp_server.password not in log_text

        dedup_reset = client.delete(f"/api/jobs/{jid}/rules/{rule_id}/dedup", headers=headers)
        assert dedup_reset.status_code == 200 and dedup_reset.json()["cleared_records"] == 1

        log_dl = client.get("/api/logs/download", headers=headers)
        assert log_dl.status_code == 200
        assert sftp_server.password not in log_dl.text
        assert ftp_server.password not in log_dl.text
        assert "TestConsolePassword!42" not in log_dl.text
        log_file_text = settings.log_file.read_text(encoding="utf-8")
        assert ftp_server.password not in log_file_text
        assert "TestConsolePassword!42" not in log_file_text

        # system settings GET/PUT
        sys_get = client.get("/api/system/settings", headers=headers)
        assert sys_get.status_code == 200
        sj = sys_get.json()
        for key in (
            "log_level",
            "default_uid",
            "default_gid",
            "auth_enabled",
            "min_free_disk_mb",
            "part_retention_days",
            "socket_read_timeout_seconds",
            "notification_cooldown_minutes",
            "credential_encryption_enabled",
            "paths",
        ):
            assert key in sj
        assert set(sj["paths"].keys()) == {"data_dir", "db_path", "download_dir", "log_file"}
        sys_put = client.put(
            "/api/system/settings",
            json={
                "log_level": "debug",
                "default_uid": 1026,
                "default_gid": 100,
                "min_free_disk_mb": 256,
                "part_retention_days": 3,
                "socket_read_timeout_seconds": 7.5,
                "notification_cooldown_minutes": 60,
            },
            headers=headers,
        )
        assert sys_put.status_code == 200, sys_put.text
        sp = sys_put.json()
        assert sp["log_level"] == "debug"
        assert sp["default_uid"] == 1026 and sp["default_gid"] == 100
        assert sp["min_free_disk_mb"] == 256
        assert sp["part_retention_days"] == 3
        assert sp["socket_read_timeout_seconds"] == 7.5
        assert sp["notification_cooldown_minutes"] == 60

        # delete notifier and connection (after job deletion)
        assert client.delete(f"/api/notifiers/{nid}", headers=headers).status_code == 200
        assert client.delete(f"/api/jobs/{jid}", headers=headers).status_code == 200
        assert client.delete(f"/api/connections/{ftp_cid}", headers=headers).status_code == 200
        assert client.delete(f"/api/connections/{cid}", headers=headers).status_code == 200
        assert client.post("/api/auth/logout").status_code == 200


def test_api_cancel_running_job_and_sse_stream(sftp_server, tmp_path: Path) -> None:
    payload = b"API_CANCEL_" * (128 * 1024)
    mtime = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())
    sftp_server.write_remote_file("firmware/big/big.puf", payload, mtime=mtime)
    sftp_server.configure_chunk_delay(0.06)
    settings = _base_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        conn = client.post(
            "/api/connections",
            json={
                "name": "sftp",
                "protocol": "sftp",
                "host": sftp_server.host,
                "port": sftp_server.port,
                "username": sftp_server.username,
                "password": sftp_server.password,
                "timeout_seconds": 10,
            },
        ).json()
        job = client.post(
            "/api/jobs",
            json={
                "name": "big-job",
                "enabled": True,
                "schedule": "0 * * * *",
                "connection_ref": conn["id"],
                "execution": {"mode": "serial", "retry_count": 0, "retry_delay_seconds": 0.1},
                "directory_rules": [
                    {"name": "big", "remote_path": "/firmware/big", "target_subdir": "big"}
                ],
            },
        ).json()
        jid = job["id"]
        part = settings.download_dir / "big" / "big.puf.part"
        run = client.post(f"/api/jobs/{jid}/run")
        assert run.status_code == 200
        deadline = time.time() + 8
        while time.time() < deadline:
            if part.exists() and part.stat().st_size > 0:
                break
            time.sleep(0.02)
        assert part.exists()
        ov = client.get("/api/overview").json()
        assert ov["active_runs"] and ov["active_runs"][0]["job_id"] == jid
        assert ov["active_runs"][0]["current_file"] == "big.puf"
        cancel = client.post(f"/api/jobs/{jid}/cancel")
        assert cancel.status_code == 200 and cancel.json()["status"] == "cancelling"
        deadline = time.time() + 10
        while time.time() < deadline:
            ov2 = client.get("/api/overview").json()
            if not ov2["active_runs"]:
                break
            time.sleep(0.05)
        assert not client.get("/api/overview").json()["active_runs"]
        runs = client.get(f"/api/runs?job_id={jid}").json()
        assert any(r["status"] == "cancelled" for r in runs)

        # SSE stream returns 200 and immediate connected comment
        with client.stream("GET", "/api/logs/stream") as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            lines = resp.iter_lines()
            first = next(lines)
            assert first in (": connected", "")


def test_enabled_master_key_reports_flag_via_api(tmp_path: Path) -> None:
    settings = _base_settings(tmp_path, master_key="api-master-key-123")
    app = create_app(settings)
    with TestClient(app) as client:
        ov = client.get("/api/overview")
        assert ov.status_code == 200
        assert ov.json()["credential_encryption_enabled"] is True
        st = client.get("/api/system/settings").json()
        assert st["credential_encryption_enabled"] is True
        conn = client.post(
            "/api/connections",
            json={
                "name": "enc-conn",
                "protocol": "ftp",
                "host": "127.0.0.1",
                "port": 21,
                "username": "u",
                "password": "EncryptedViaApi#9",
            },
        )
        assert conn.status_code == 201
    raw = sqlite3.connect(str(settings.db_path))
    try:
        options_json = raw.execute(
            "SELECT options_json FROM connections WHERE name='enc-conn'"
        ).fetchone()[0]
        pw = json.loads(options_json)["password"]
        assert pw.startswith("enc:v1:") and "EncryptedViaApi#9" not in options_json
        legacy_pw = raw.execute(
            "SELECT password FROM connections WHERE name='enc-conn'"
        ).fetchone()[0]
        assert legacy_pw is None
    finally:
        raw.close()

