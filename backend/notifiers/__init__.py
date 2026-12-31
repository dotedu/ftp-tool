"""Notifier extension axis: contracts and registry facade."""

from .base import (
    NotificationEvent,
    NotifierCapability,
    NotifierConfigError,
    NotifierDeliveryError,
    NotifierPlugin,
    NotifierRegistry,
    RegistryError,
)

__all__ = [
    "NotificationEvent",
    "NotifierCapability",
    "NotifierConfigError",
    "NotifierDeliveryError",
    "NotifierPlugin",
    "NotifierRegistry",
    "RegistryError",
]
