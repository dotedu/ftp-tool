"""Compatibility facade; transport implementations live in backend.transports."""

from __future__ import annotations

from .transports.base import (
    DiscoveredHostKey,
    GlobalConnectionLimiter,
    HostKeyPinningTransport,
    HostKeyVerificationError,
    MultiplexableTransport,
    RemoteConnectionError,
    RemoteEntry,
    RemoteSession,
    SharedJobConnectionContext,
    TransferCancelledError,
    TransportCapability,
    TransportConnectContext,
    TransportFactory,
    TransportRegistry,
    global_connection_limiter,
    test_connection_profile,
)

__all__ = [
    "DiscoveredHostKey",
    "GlobalConnectionLimiter",
    "HostKeyPinningTransport",
    "HostKeyVerificationError",
    "MultiplexableTransport",
    "RemoteConnectionError",
    "RemoteEntry",
    "RemoteSession",
    "SharedJobConnectionContext",
    "TransferCancelledError",
    "TransportCapability",
    "TransportConnectContext",
    "TransportFactory",
    "TransportRegistry",
    "global_connection_limiter",
    "test_connection_profile",
]
