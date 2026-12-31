"""Pydantic v2 domain models and API payloads for FileFlow Puller."""

from __future__ import annotations

import posixpath
import re
from typing import Any, Literal
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from .contracts import MASKED_SECRET

_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?b?)?\s*$", re.IGNORECASE)
_SIZE_MULTIPLIERS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
}


def parse_byte_size(val: int | str | None) -> int | None:
    if val is None:
        return None
    if isinstance(val, int):
        if val < 0:
            raise ValueError("File size cannot be negative")
        return val
    s = str(val).strip()
    if not s:
        return None
    m = _SIZE_RE.match(s)
    if not m:
        raise ValueError(f"Invalid size specification: {val!r}")
    num = float(m.group(1))
    unit = (m.group(2) or "").lower()
    return int(num * _SIZE_MULTIPLIERS[unit])


ProtocolType = str
AuthType = Literal["password", "private_key"]
ConnectionProxyPolicy = str
ProxyProtocolType = str
RouteRuleType = Literal["ip_cidr", "domain_suffix", "domain_glob", "domain_keyword", "exact"]
RouteActionType = Literal["DIRECT", "PROXY"]
TimeFilterMode = Literal["none", "since", "before", "range", "last"]
ExecutionMode = Literal["serial", "parallel"]
SkipReason = Literal[
    "WillDownload",
    "Outdated",
    "Excluded",
    "NotIncluded",
    "SizeFiltered",
    "AlreadyDownloaded",
    "DigestExists",
]


class NetworkRoutingRule(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = ""
    enabled: bool = True
    type: RouteRuleType = "domain_suffix"
    pattern: str = Field(..., min_length=1, max_length=255)
    action: RouteActionType = "PROXY"
    remark: str = ""

    @model_validator(mode="after")
    def _clean(self) -> "NetworkRoutingRule":
        self.pattern = self.pattern.strip()
        self.remark = self.remark.strip()
        return self


class NetworkProxyConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    protocol: ProxyProtocolType = "socks5h"
    host: str = ""
    port: int = Field(default=7890, ge=1, le=65535)
    username: str | None = None
    password: str | None = None
    default_policy: RouteActionType = "PROXY"
    rules: list[NetworkRoutingRule] = Field(default_factory=list)

    @model_validator(mode="after")
    def _clean(self) -> "NetworkProxyConfig":
        self.host = self.host.strip()
        if self.username is not None:
            self.username = self.username.strip() or None
        if self.enabled and not self.host:
            raise ValueError("启用旁路由代理时必须填写旁路由 IP 或主机地址")
        return self


class NetworkProxyConfigResponse(BaseModel):
    enabled: bool
    protocol: ProxyProtocolType
    host: str
    port: int
    username: str | None = None
    has_password: bool = False
    password_masked: str | None = None
    default_policy: RouteActionType
    rules: list[NetworkRoutingRule]


class ConnectionPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., min_length=1, max_length=100)
    protocol: ProtocolType = Field(..., min_length=1, max_length=64)
    host: str = Field(..., min_length=1, max_length=255)
    port: int | None = None
    username: str = Field(..., min_length=1, max_length=128)
    proxy_policy: ConnectionProxyPolicy = "auto"
    timeout_seconds: int = Field(default=30, ge=3, le=600)
    max_concurrent_sessions: int = Field(default=2, ge=1, le=32)
    options: dict[str, Any] = Field(default_factory=dict)

    # Legacy top-level compatibility inputs, folded into options during validation.
    auth_type: AuthType = "password"
    password: str | None = None
    private_key: str | None = None
    private_key_path: str | None = None
    passphrase: str | None = None
    passive_mode: bool = True
    encoding: str = "utf-8"

    # Optional pre-trusted host key captured during Web UI test-before-save
    host_key_type: str | None = None
    host_key_base64: str | None = None
    host_key_fingerprint: str | None = None

    @model_validator(mode="after")
    def _normalize_connection(self) -> "ConnectionPayload":
        if self.port is not None and not (1 <= self.port <= 65535):
            raise ValueError("Port must be between 1 and 65535")
        self.name = self.name.strip()
        self.host = self.host.strip()
        self.username = self.username.strip()
        self.options = dict(self.options or {})
        for legacy_key in (
            "auth_type",
            "password",
            "private_key",
            "private_key_path",
            "passphrase",
            "passive_mode",
            "encoding",
        ):
            if legacy_key in self.model_fields_set and legacy_key not in self.options:
                legacy_val = getattr(self, legacy_key)
                if legacy_val is not None:
                    self.options[legacy_key] = legacy_val
        return self


class ConnectionResponse(BaseModel):
    id: str
    name: str
    protocol: ProtocolType
    host: str
    port: int
    username: str
    proxy_policy: ConnectionProxyPolicy = "auto"
    host_key_pinned: bool = False
    host_key_type: str | None = None
    host_key_fingerprint: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: int
    max_concurrent_sessions: int
    active_sessions: int = 0
    referenced_jobs_count: int = 0
    created_at: str
    updated_at: str


class TimeFilterConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    mode: TimeFilterMode = "none"
    value: str | None = None
    start: str | None = None
    end: str | None = None

    @model_validator(mode="after")
    def _validate_time_fields(self) -> "TimeFilterConfig":
        if self.mode in ("since", "before", "last"):
            if not self.value or not self.value.strip():
                raise ValueError(f"time_filter.value is required when mode='{self.mode}'")
            self.value = self.value.strip()
        elif self.mode == "range":
            has_start = bool(self.start and self.start.strip())
            has_end = bool(self.end and self.end.strip())
            if not (has_start or has_end):
                raise ValueError("time_filter.start or time_filter.end is required when mode='range'")
            self.start = self.start.strip() if has_start and self.start else None
            self.end = self.end.strip() if has_end and self.end else None
        return self


class DirectoryRulePayload(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str | None = None
    name: str = Field(
        ...,
        min_length=1,
        max_length=120,
        validation_alias=AliasChoices("name", "rule_name"),
    )
    enabled: bool = True
    remote_path: str = Field(..., min_length=1)
    target_subdir: str = ""
    recursive: bool = False
    exclude_dirs: list[str] = Field(default_factory=list)
    time_filter: TimeFilterConfig = Field(default_factory=TimeFilterConfig)
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    min_file_size: int | None = None
    max_file_size: int | None = None
    delete_remote_after_download: bool = False

    @field_validator("min_file_size", "max_file_size", mode="before")
    @classmethod
    def _parse_sizes(cls, v: Any) -> int | None:
        return parse_byte_size(v)

    @model_validator(mode="after")
    def _normalize_paths(self) -> "DirectoryRulePayload":
        self.name = self.name.strip()
        rp = self.remote_path.strip().replace("\\", "/")
        if not rp.startswith("/"):
            rp = "/" + rp
        if len(rp) > 1:
            rp = rp.rstrip("/")
        self.remote_path = rp

        ts = (self.target_subdir or "").strip().replace("\\", "/").strip("/")
        if ts in (".", "..") or "/../" in f"/{ts}/":
            raise ValueError("target_subdir cannot contain parent path traversal '..'")
        self.target_subdir = ts

        self.exclude_dirs = [d.strip().strip("/") for d in self.exclude_dirs if d and d.strip()]
        self.include = [p.strip() for p in self.include if p and p.strip()]
        self.exclude = [p.strip() for p in self.exclude if p and p.strip()]

        if (
            self.min_file_size is not None
            and self.max_file_size is not None
            and self.min_file_size > self.max_file_size
        ):
            raise ValueError("min_file_size cannot exceed max_file_size")
        return self

    def compute_effective_target_subdir(self) -> str:
        if self.target_subdir:
            return self.target_subdir
        base = posixpath.basename(self.remote_path.rstrip("/"))
        return base or "root"


class DirectoryRuleResponse(DirectoryRulePayload):
    id: str
    job_id: str
    sort_order: int
    effective_target_subdir: str
    dedup_records_count: int = 0
    last_run_at: str | None = None
    last_status: str | None = None
    last_downloaded_count: int = 0
    last_error: str | None = None


class JobExecutionConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    mode: ExecutionMode = "serial"
    max_parallel_rules: int = Field(default=1, ge=1, le=16)
    retry_count: int = Field(default=3, ge=0, le=10)
    retry_delay_seconds: float = Field(default=3.0, ge=0.1, le=120.0)
    timeout_seconds: int = Field(default=60, ge=5, le=3600)
    resume_download: bool = True
    uid: int | None = None
    gid: int | None = None

    @model_validator(mode="after")
    def _enforce_serial(self) -> "JobExecutionConfig":
        if self.mode == "serial":
            self.max_parallel_rules = 1
        return self


class JobPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., min_length=1, max_length=120)
    enabled: bool = True
    run_on_startup: bool = False
    schedule: str = Field(..., min_length=5, max_length=100)
    connection_ref: str = Field(..., min_length=1)
    target_root: str | None = None
    execution: JobExecutionConfig = Field(default_factory=JobExecutionConfig)
    directory_rules: list[DirectoryRulePayload] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_rule_names(self) -> "JobPayload":
        self.name = self.name.strip()
        self.schedule = self.schedule.strip()
        self.connection_ref = self.connection_ref.strip()
        if self.target_root is not None:
            self.target_root = self.target_root.strip() or None
        seen: set[str] = set()
        for r in self.directory_rules:
            key = r.name.lower()
            if key in seen:
                raise ValueError(f"Duplicate directory rule name in job: {r.name!r}")
            seen.add(key)
        return self


class JobResponse(BaseModel):
    id: str
    name: str
    enabled: bool
    run_on_startup: bool = False
    schedule: str
    connection_id: str
    connection_ref: str
    connection_protocol: str
    connection_host: str
    target_root: str | None = None
    effective_target_root: str
    execution: JobExecutionConfig
    directory_rules: list[DirectoryRuleResponse]
    is_running: bool = False
    next_run_at: str | None = None
    last_run_at: str | None = None
    last_success_at: str | None = None
    last_failure_at: str | None = None
    last_status: str
    last_error: str | None = None
    total_downloaded: int = 0
    created_at: str
    updated_at: str


class PreviewFileItem(BaseModel):
    remote_path: str
    relative_path: str
    filename: str
    size: int
    mtime_utc: str
    mtime_epoch: int
    local_target_path: str
    action: Literal["download", "skip"]
    reason: SkipReason
    detail: str | None = None


class RulePreviewResult(BaseModel):
    job_name: str
    rule_name: str
    remote_path: str
    effective_target_dir: str
    enumerated_files: int
    pruned_dirs: list[str]
    will_download_count: int
    will_download_bytes: int
    skipped_count: int
    reason_counts: dict[str, int]
    files: list[PreviewFileItem]


class NotifierPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., min_length=1, max_length=100)
    channel_type: str = Field(..., min_length=1, max_length=64)
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)
    proxy_policy: ConnectionProxyPolicy = "auto"


class NotifierResponse(BaseModel):
    id: str
    name: str
    channel_type: str
    enabled: bool
    config: dict[str, Any]
    proxy_policy: ConnectionProxyPolicy
    created_at: str
    updated_at: str


class RouteTestRequest(BaseModel):
    target_host: str = Field(..., min_length=1, max_length=255)
    target_port: int = Field(..., ge=1, le=65535)
    proxy_policy: ConnectionProxyPolicy = "auto"
    probe: bool = True
    timeout_seconds: float = Field(default=5.0, ge=0.2, le=60.0)

    @model_validator(mode="after")
    def _clean(self) -> "RouteTestRequest":
        self.target_host = self.target_host.strip()
        return self
