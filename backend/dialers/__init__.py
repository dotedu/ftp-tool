"""Outbound dialer extension axis: contracts and registry facade."""

from .base import (
    DialerCapability,
    DialerRegistry,
    ProxyConnectionError,
    ProxyDialer,
    RegistryError,
)

__all__ = [
    "DialerCapability",
    "DialerRegistry",
    "ProxyConnectionError",
    "ProxyDialer",
    "RegistryError",
]
