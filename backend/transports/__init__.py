"""Remote transport extension axis: contracts and registry facade."""

from .base import (
    DiscoveredHostKey,
    GlobalConnectionLimiter,
    HostKeyPinningTransport,
    HostKeyVerificationError,
    MultiplexableTransport,
    RemoteConnectionError,
    RemoteEntry,
    RemoteSession,
    SharedJobConnectionContext,
    SharedTransportHandle,
    TransferCancelledError,
    TransportCapability,
    TransportConnectContext,
    TransportFactory,
    TransportRegistry,
    global_connection_limiter,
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
    "SharedTransportHandle",
    "TransferCancelledError",
    "TransportCapability",
    "TransportConnectContext",
    "TransportFactory",
    "TransportRegistry",
    "global_connection_limiter",
]
