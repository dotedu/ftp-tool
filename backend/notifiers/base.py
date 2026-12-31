"""Narrow notifier plugin contract, structured capability declaration, and registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ..contracts import AdapterRegistry, NotificationEventType, RegistryError


class NotifierConfigError(ValueError):
    """Raised when a notifier config is missing required fields."""


class NotifierDeliveryError(RuntimeError):
    """Raised when an outbound notification HTTP request fails after retries."""


@dataclass
class NotificationEvent:
    event_type: str | NotificationEventType
    severity: str
    title: str
    message: str
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    job_id: str | None = None
    job_name: str | None = None
    rule_id: str | None = None
    rule_name: str | None = None
    fingerprint: str | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "severity": self.severity,
            "title": self.title,
            "message": self.message,
            "timestamp": self.timestamp,
            "job_id": self.job_id,
            "job_name": self.job_name,
            "rule_id": self.rule_id,
            "rule_name": self.rule_name,
            "fingerprint": self.fingerprint,
            "data": self.data,
        }


@dataclass(frozen=True)
class NotifierCapability:
    channel_type: str
    display_name: str
    contract_version: str
    supports_signing: bool
    supports_severity_level: bool
    secret_fields: tuple[str, ...]
    config_schema: dict[str, Any]

    @property
    def adapter_id(self) -> str:
        return self.channel_type


class NotifierPlugin(ABC):
    capability: NotifierCapability

    @abstractmethod
    def send(self, event: NotificationEvent, config: dict[str, Any], *, http: Any) -> None:
        raise NotImplementedError


class NotifierRegistry(AdapterRegistry[NotifierCapability, NotifierPlugin]):
    def __init__(self) -> None:
        super().__init__(
            key_of=lambda plugin: plugin.capability.channel_type,
            capability_of=lambda plugin: plugin.capability,
            kind="notifier",
        )

    def channel_types(self) -> list[str]:
        return self.ids()

    def secret_fields_map(self) -> dict[str, tuple[str, ...]]:
        return {cap.adapter_id: tuple(cap.secret_fields) for cap in self.capabilities()}


def render_event_text(event: NotificationEvent) -> str:
    return f"### {event.title}\n{event.message}"


def require_config_str(config: dict[str, Any], key: str) -> str:
    val = config.get(key)
    if val is None or not str(val).strip():
        raise NotifierConfigError(f"Missing required notifier config field: {key}")
    return str(val).strip()
