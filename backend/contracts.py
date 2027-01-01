"""Shared standardized contracts, generic adapter registry, and SSOT catalogs for all extension axes."""

from __future__ import annotations

from enum import Enum
from typing import Any, Callable, Generic, Protocol, TypeVar, runtime_checkable

MASKED_SECRET = "••••••••"


class RegistryError(RuntimeError):
    """Raised for duplicate or missing registry entries (fail-fast contract)."""


@runtime_checkable
class AdapterCapabilityProtocol(Protocol):
    @property
    def adapter_id(self) -> str: ...

    @property
    def display_name(self) -> str: ...

    @property
    def contract_version(self) -> str: ...

    @property
    def secret_fields(self) -> tuple[str, ...]: ...

    @property
    def config_schema(self) -> dict[str, Any]: ...


TCap = TypeVar("TCap", bound=AdapterCapabilityProtocol)
TAdapter = TypeVar("TAdapter")


class AdapterRegistry(Generic[TCap, TAdapter]):
    """Shared id-keyed registry implementing fail-fast register/get/has/ids/capabilities helpers."""

    def __init__(
        self,
        *,
        key_of: Callable[[TAdapter], str],
        capability_of: Callable[[TAdapter], TCap],
        kind: str = "adapter",
    ) -> None:
        self._key_of = key_of
        self._capability_of = capability_of
        self._kind = kind
        self._adapters: dict[str, TAdapter] = {}

    def register(self, adapter: TAdapter) -> None:
        key = self._key_of(adapter).strip()
        if not key:
            raise RegistryError(f"{self._kind} capability.adapter_id must be non-empty")
        if key in self._adapters:
            raise RegistryError(f"Duplicate {self._kind} registration for id: {key}")
        self._adapters[key] = adapter

    def get(self, adapter_id: str) -> TAdapter:
        try:
            return self._adapters[adapter_id]
        except KeyError as exc:
            raise RegistryError(f"No {self._kind} registered for id: {adapter_id}") from exc

    def has(self, adapter_id: str) -> bool:
        return adapter_id in self._adapters

    def ids(self) -> list[str]:
        return list(self._adapters.keys())

    def capabilities(self) -> list[TCap]:
        return [self._capability_of(adapter) for adapter in self._adapters.values()]

    def secret_fields_for(self, adapter_id: str) -> tuple[str, ...]:
        return tuple(self._capability_of(self.get(adapter_id)).secret_fields)


class JobLifecycleStatus(str, Enum):
    """Single source of truth for Job / run lifecycle status values."""

    IDLE = "idle"
    RUNNING = "running"
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PAUSED = "paused"


JOB_STATUS_IDLE = JobLifecycleStatus.IDLE.value
JOB_STATUS_RUNNING = JobLifecycleStatus.RUNNING.value
JOB_STATUS_SUCCESS = JobLifecycleStatus.SUCCESS.value
JOB_STATUS_PARTIAL = JobLifecycleStatus.PARTIAL.value
JOB_STATUS_FAILED = JobLifecycleStatus.FAILED.value
JOB_STATUS_CANCELLED = JobLifecycleStatus.CANCELLED.value
JOB_STATUS_PAUSED = JobLifecycleStatus.PAUSED.value
JOB_STATUS_CATALOG: tuple[dict[str, str], ...] = tuple(
    {"value": status.value, "label": status.value} for status in JobLifecycleStatus
)


class NotificationEventType(str, Enum):
    NEW_FILES_SYNCED = "job.new_files_synced"
    JOB_FAILED = "job.failed"
    JOB_RECOVERED = "job.recovered"
    HOST_KEY_MISMATCH = "security.host_key_mismatch"
    LOW_DISK = "storage.low_disk"


class ProxyPolicyType(str, Enum):
    AUTO = "auto"
    PROXY = "proxy"
    DIRECT = "direct"


NOTIFICATION_EVENT_CATALOG: tuple[dict[str, str], ...] = (
    {
        "value": NotificationEventType.NEW_FILES_SYNCED.value,
        "label": "新文件汇总",
        "default_severity": "info",
    },
    {
        "value": NotificationEventType.JOB_FAILED.value,
        "label": "任务失败",
        "default_severity": "error",
    },
    {
        "value": NotificationEventType.JOB_RECOVERED.value,
        "label": "故障恢复",
        "default_severity": "info",
    },
    {
        "value": NotificationEventType.HOST_KEY_MISMATCH.value,
        "label": "密钥变更阻断",
        "default_severity": "critical",
    },
    {
        "value": NotificationEventType.LOW_DISK.value,
        "label": "磁盘空间告警",
        "default_severity": "critical",
    },
)

PROXY_POLICY_CATALOG: tuple[dict[str, str], ...] = (
    {"value": "auto", "label": "跟随规则"},
    {"value": "proxy", "label": "强制代理"},
    {"value": "direct", "label": "强制直连"},
)

ROUTE_ACTION_CATALOG: tuple[dict[str, str], ...] = (
    {"value": "DIRECT", "label": "直连"},
    {"value": "PROXY", "label": "代理"},
)

LOG_LEVEL_CATALOG: tuple[dict[str, str], ...] = (
    {"value": "debug", "label": "DEBUG"},
    {"value": "info", "label": "INFO"},
    {"value": "warn", "label": "WARN"},
    {"value": "error", "label": "ERROR"},
)

TIME_FILTER_MODE_CATALOG: tuple[dict[str, str], ...] = (
    {"value": "none", "label": "不过滤"},
    {"value": "since", "label": "之后"},
    {"value": "before", "label": "之前"},
    {"value": "range", "label": "区间"},
    {"value": "last", "label": "最近"},
)


def catalog_as_list(catalog: tuple[dict[str, str], ...]) -> list[dict[str, str]]:
    return [dict(item) for item in catalog]
