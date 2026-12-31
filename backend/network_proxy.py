"""Compatibility facade for routing rules; implementations live in backend.dialers."""

from __future__ import annotations

from .dialers.base import ProxyConnectionError
from .dialers.router import (
    RouteDecision,
    decide_route,
    default_lan_routing_rules,
    open_routed_socket,
    parse_ip_literal,
    probe_routed_target,
    route_rule_types,
)

__all__ = [
    "ProxyConnectionError",
    "RouteDecision",
    "decide_route",
    "default_lan_routing_rules",
    "open_routed_socket",
    "parse_ip_literal",
    "probe_routed_target",
    "route_rule_types",
]
