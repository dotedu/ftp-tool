"""Narrow outbound dialer contract, structured capability declaration, and shared adapter registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import socket
from typing import Any

from ..contracts import AdapterRegistry, RegistryError
from ..models import NetworkProxyConfig


class ProxyConnectionError(RuntimeError):
    """Raised when dialer handshake, authentication, or upstream connection fails."""


@dataclass(frozen=True)
class DialerCapability:
    scheme: str
    display_name: str
    contract_version: str
    supports_remote_dns: bool
    supports_auth: bool
    secret_fields: tuple[str, ...]
    config_schema: dict[str, Any]
    is_proxy: bool = False
    default_port: int | None = None

    @property
    def adapter_id(self) -> str:
        return self.scheme


class ProxyDialer(ABC):
    """Changes along the outbound dialing axis only (direct vs SOCKS vs HTTP CONNECT)."""

    capability: DialerCapability

    @abstractmethod
    def open_socket(
        self,
        target_host: str,
        target_port: int,
        proxy_cfg: NetworkProxyConfig,
        timeout: float,
    ) -> socket.socket:
        """Return a connected TCP socket to (target_host, target_port)."""


class DialerRegistry(AdapterRegistry[DialerCapability, ProxyDialer]):
    """Scheme-keyed registry with shared generic registry behavior and direct-dialer resolution."""

    def __init__(self) -> None:
        super().__init__(
            key_of=lambda dialer: dialer.capability.scheme,
            capability_of=lambda dialer: dialer.capability,
            kind="dialer",
        )

    def get_direct(self) -> ProxyDialer:
        direct_caps = [cap for cap in self.capabilities() if not cap.is_proxy]
        if len(direct_caps) != 1:
            raise RegistryError(
                f"Expected exactly one non-proxy direct dialer, found {len(direct_caps)}"
            )
        return self.get(direct_caps[0].adapter_id)

    def schemes(self) -> list[str]:
        return self.ids()


__all__ = [
    "DialerCapability",
    "DialerRegistry",
    "ProxyConnectionError",
    "ProxyDialer",
    "RegistryError",
]
