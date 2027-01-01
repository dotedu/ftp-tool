"""Unit tests for time parsing (UTC normalization), relative durations, glob/regex, path safety, pipeline, and redaction."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from backend.filters import (
    RuleDedupSnapshot,
    check_time_window,
    evaluate_file_pipeline,
    matches_any_pattern,
    parse_relative_duration,
    parse_time_to_utc,
    resolve_safe_local_destination,
    should_prune_directory,
    skip_reason_label_zh,
)
from backend.logging_setup import secret_registry
from backend.models import DirectoryRuleResponse, TimeFilterConfig, parse_byte_size


SHANGHAI = ZoneInfo("Asia/Shanghai")


def test_parse_time_formats_and_utc_conversion() -> None:
    dt_rfc_z = parse_time_to_utc("2026-06-01T00:00:00Z", SHANGHAI)
    dt_rfc_offset = parse_time_to_utc("2026-06-01T08:00:00+08:00", SHANGHAI)
    dt_local_space = parse_time_to_utc("2026-06-01 08:00:00", SHANGHAI)
    dt_date_only_start = parse_time_to_utc("2026-06-01", SHANGHAI, is_upper_bound=False)
    dt_date_only_end = parse_time_to_utc("2026-06-01", SHANGHAI, is_upper_bound=True)

    expected = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert dt_rfc_z == expected
    assert dt_rfc_offset == expected
    assert dt_local_space == expected
    assert dt_date_only_start == datetime(2026, 5, 31, 16, 0, 0, tzinfo=timezone.utc)
    assert dt_date_only_end == datetime(2026, 6, 1, 15, 59, 59, tzinfo=timezone.utc)

    with pytest.raises(ValueError):
        parse_time_to_utc("not-a-date", SHANGHAI)


def test_relative_duration_and_time_filter_modes() -> None:
    assert parse_relative_duration("30d").total_seconds() == 30 * 86400
    assert parse_relative_duration("12h").total_seconds() == 12 * 3600
    assert parse_relative_duration("1d12h").total_seconds() == 36 * 3600

    with pytest.raises(ValueError):
        parse_relative_duration("invalid_time")

    ref_now = datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)
    recent_epoch = int(datetime(2026, 6, 20, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    old_epoch = int(datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())

    tf_last = TimeFilterConfig(mode="last", value="30d")
    assert check_time_window(recent_epoch, tf_last, default_tz=SHANGHAI, reference_now_utc=ref_now)[0] is True
    assert check_time_window(old_epoch, tf_last, default_tz=SHANGHAI, reference_now_utc=ref_now)[0] is False

    tf_range = TimeFilterConfig(mode="range", start="2026-06-01T00:00:00Z", end="2026-06-30T23:59:59Z")
    assert check_time_window(recent_epoch, tf_range, default_tz=SHANGHAI)[0] is True
    assert check_time_window(old_epoch, tf_range, default_tz=SHANGHAI)[0] is False

    tf_before = TimeFilterConfig(mode="before", value="2026-06-01")
    assert check_time_window(old_epoch, tf_before, default_tz=SHANGHAI)[0] is True
    assert check_time_window(recent_epoch, tf_before, default_tz=SHANGHAI)[0] is False


def test_glob_regex_and_directory_pruning() -> None:
    assert matches_any_pattern("cp4_2.8001.puf", "sub/cp4_2.8001.puf", ["*.puf"]) is True
    assert matches_any_pattern("readme.txt", "sub/readme.txt", ["*.puf"]) is False
    assert matches_any_pattern("cp4_2.8001.puf", "release/cp4_2.8001.puf", ["release/*.puf"]) is True
    assert matches_any_pattern("cp4_2.8001.puf", "beta/cp4_2.8001.puf", ["re:^cp4_\\d+.*\\.puf$"]) is True
    assert matches_any_pattern("CP4_BETA.puf", "CP4_BETA.puf", ["/beta/i"]) is True

    assert should_prune_directory("archive", "archive", ["archive"]) is True
    assert should_prune_directory("archive", "v2/archive", ["archive"]) is True
    assert should_prune_directory("temp_2025", "temp_2025", ["temp*"]) is True
    assert should_prune_directory("latest", "latest", ["archive"]) is False


def test_size_parsing_and_safe_path_resolution(tmp_path: Path) -> None:
    assert parse_byte_size(512) == 512
    assert parse_byte_size("10KB") == 10 * 1024
    assert parse_byte_size("2MB") == 2 * 1024 * 1024

    dest = resolve_safe_local_destination(tmp_path, "cp4", "v2/fw.puf")
    assert dest == (tmp_path / "cp4" / "v2" / "fw.puf").resolve()

    with pytest.raises(ValueError):
        resolve_safe_local_destination(tmp_path, "cp4", "../../etc/passwd")


def _rule(**overrides) -> DirectoryRuleResponse:
    data = dict(
        id="r1",
        job_id="j1",
        sort_order=0,
        effective_target_subdir="cp4",
        name="rule",
        remote_path="/firmware/cp4",
        target_subdir="cp4",
    )
    data.update(overrides)
    return DirectoryRuleResponse(**data)


def test_six_stage_pipeline_with_snapshot_dedup(tmp_path: Path) -> None:
    now = datetime(2026, 7, 1, tzinfo=timezone.utc)
    mtime = int(datetime(2026, 6, 20, tzinfo=timezone.utc).timestamp())
    local = tmp_path / "cp4" / "fw.puf"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(b"PAYLOAD")
    rule = _rule(
        include=["*.puf"],
        exclude=["*beta*"],
        time_filter=TimeFilterConfig(mode="since", value="2026-06-01T00:00:00Z"),
        min_file_size=1,
        max_file_size=1024,
    )
    dedup = RuleDedupSnapshot()
    kwargs = dict(
        job_id="j1",
        rule=rule,
        remote_host="host:22",
        remote_full_path="/firmware/cp4/fw.puf",
        rel_path="fw.puf",
        filename="fw.puf",
        size=7,
        mtime_epoch=mtime,
        local_dest=local,
        dedup=dedup,
        default_tz=SHANGHAI,
        reference_now_utc=now,
    )
    assert evaluate_file_pipeline(**kwargs).reason == "WillDownload"

    not_included = evaluate_file_pipeline(**{**kwargs, "filename": "x.txt", "rel_path": "x.txt", "remote_full_path": "/x.txt"})
    assert not_included.reason == "NotIncluded"
    assert not_included.detail == "未匹配包含规则 ['*.puf']"
    excluded = evaluate_file_pipeline(**{**kwargs, "filename": "fw_beta.puf", "rel_path": "fw_beta.puf", "remote_full_path": "/fw_beta.puf"})
    assert excluded.reason == "Excluded"
    assert excluded.detail == "命中排除规则 ['*beta*']"
    outdated = evaluate_file_pipeline(**{**kwargs, "mtime_epoch": int(datetime(2026, 5, 1, tzinfo=timezone.utc).timestamp())})
    assert outdated.reason == "Outdated"
    assert outdated.detail == "文件时间 2026-05-01T00:00:00+00:00 早于截止时间 2026-06-01T00:00:00+00:00"
    size_filtered = evaluate_file_pipeline(**{**kwargs, "size": 2048})
    assert size_filtered.reason == "SizeFiltered"
    assert size_filtered.detail == "文件大小 2048 B 大于最大文件大小限制 1024 B"
    assert skip_reason_label_zh("Outdated") == "时间过早"
    assert skip_reason_label_zh("Excluded") == "规则排除"
    assert skip_reason_label_zh("NotIncluded") == "未匹配包含规则"
    assert skip_reason_label_zh("SizeFiltered") == "大小不符"
    assert skip_reason_label_zh("AlreadyDownloaded") == "已下载去重"
    assert skip_reason_label_zh("DigestExists") == "摘要重复"

    import hashlib

    digest = hashlib.sha256(b"PAYLOAD").hexdigest()
    dedup.add(remote_dir="/firmware/cp4", filename="fw.puf", size=7, mtime=mtime, digest=digest)
    assert evaluate_file_pipeline(**kwargs).reason == "AlreadyDownloaded"
    # Touched mtime but same local digest -> DigestExists
    assert evaluate_file_pipeline(**{**kwargs, "mtime_epoch": mtime + 3600}).reason == "DigestExists"
    # Different size does not match digest snapshot
    assert evaluate_file_pipeline(**{**kwargs, "size": 8, "mtime_epoch": mtime + 3600}).reason == "WillDownload"


def test_secret_redaction_never_leaks_credentials() -> None:
    secret_registry.register("MyTopSecretPass123!")
    msg = (
        "Connecting with password=MyTopSecretPass123! and FTP cmd PASS MyTopSecretPass123!\n"
        "-----BEGIN OPENSSH PRIVATE KEY-----\nabcdef1234567890SECRETKEYLINE\n-----END OPENSSH PRIVATE KEY-----"
    )
    redacted = secret_registry.redact(msg)
    assert "MyTopSecretPass123!" not in redacted
    assert "SECRETKEYLINE" not in redacted
    assert "[REDACTED]" in redacted
    assert "[REDACTED PRIVATE KEY]" in redacted
