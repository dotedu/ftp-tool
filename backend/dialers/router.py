"""Routing rule engine: decides DIRECT vs PROXY and dials via the DialerRegistry (no concrete type branching)."""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import ipaddress
import logging
import socket
import time
from typing import Callable, Literal

from ..contracts import ProxyPolicyType
from ..models import ConnectionProxyPolicy, NetworkProxyConfig, NetworkRoutingRule
from .base import DialerRegistry, ProxyConnectionError

logger = logging.getLogger("fileflow.proxy")


@dataclass(frozen=True)
class RouteDecision:
    action: Literal["DIRECT", "PROXY"]
    matched_rule: str
    proxy_summary: str | None = None


def default_lan_routing_rules() -> list[NetworkRoutingRule]:
    """Built-in defaults keeping loopback and private LAN targets DIRECT."""
    return [
        NetworkRoutingRule(
            id="builtin-loopback",
            enabled=True,
            type="ip_cidr",
            pattern="127.0.0.0/8",
            action="DIRECT",
            remark="Loopback direct",
        ),
        NetworkRoutingRule(
            id="builtin-lan-192",
            enabled=True,
            type="ip_cidr",
            pattern="192.168.0.0/16",
            action="DIRECT",
            remark="LAN 192.168.0.0/16 direct",
        ),
        NetworkRoutingRule(
            id="builtin-lan-10",
            enabled=True,
            type="ip_cidr",
            pattern="10.0.0.0/8",
            action="DIRECT",
            remark="LAN 10.0.0.0/8 direct",
        ),
        NetworkRoutingRule(
            id="builtin-lan-172",
            enabled=True,
            type="ip_cidr",
            pattern="172.16.0.0/12",
            action="DIRECT",
            remark="LAN 172.16.0.0/12 direct",
        ),
        NetworkRoutingRule(
            id="builtin-mdns",
            enabled=True,
            type="domain_suffix",
            pattern="local",
            action="DIRECT",
            remark="mDNS .local direct",
        ),
    ]


def parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    clean = host.strip().strip("[]")
    try:
        return ipaddress.ip_address(clean)
    except ValueError:
        return None


def _match_ip_cidr(host: str, pattern: str) -> bool:
    ip_obj = parse_ip_literal(host)
    if ip_obj is None:
        return False
    try:
        return ip_obj in ipaddress.ip_network(pattern, strict=False)
    except ValueError:
        return False


def _match_exact(host: str, pattern: str) -> bool:
    return host == pattern


def _match_domain_suffix(host: str, pattern: str) -> bool:
    suffix = pattern.lstrip(".")
    return host == suffix or host.endswith("." + suffix)


def _match_domain_keyword(host: str, pattern: str) -> bool:
    return pattern in host


def _match_domain_glob(host: str, pattern: str) -> bool:
    return fnmatch.fnmatchcase(host, pattern)


@dataclass(frozen=True)
class RouteMatcherSpec:
    type_id: str
    label: str
    matcher: Callable[[str, str], bool]


ROUTE_MATCHERS: dict[str, RouteMatcherSpec] = {
    spec.type_id: spec
    for spec in (
        RouteMatcherSpec(type_id="ip_cidr", label="CIDR 网段", matcher=_match_ip_cidr),
        RouteMatcherSpec(type_id="domain_suffix", label="域名后缀", matcher=_match_domain_suffix),
        RouteMatcherSpec(type_id="domain_glob", label="域名通配", matcher=_match_domain_glob),
        RouteMatcherSpec(type_id="domain_keyword", label="域名关键字", matcher=_match_domain_keyword),
        RouteMatcherSpec(type_id="exact", label="精确匹配", matcher=_match_exact),
    )
}


def route_rule_types() -> list[dict[str, str]]:
    return [{"value": spec.type_id, "label": spec.label} for spec in ROUTE_MATCHERS.values()]


def _rule_matches_host(host: str, rule: NetworkRoutingRule) -> bool:
    h = host.strip().strip("[]").lower()
    pat = rule.pattern.strip().lower()
    if not h or not pat:
        return False
    spec = ROUTE_MATCHERS.get(rule.type)
    if spec is None:
        return False
    return bool(spec.matcher(h, pat))


def decide_route(
    target_host: str,
    proxy_cfg: NetworkProxyConfig,
    conn_policy: ConnectionProxyPolicy = "auto",
) -> RouteDecision:
    proxy_label = (
        f"{proxy_cfg.protocol}://{proxy_cfg.host}:{proxy_cfg.port}"
        if proxy_cfg.host and proxy_cfg.port
        else None
    )

    if conn_policy == ProxyPolicyType.DIRECT:
        return RouteDecision(action="DIRECT", matched_rule="connection policy: force DIRECT")

    if conn_policy == "proxy":
        if not proxy_cfg.host or not proxy_cfg.port:
            raise ProxyConnectionError(
                "Connection policy forces PROXY but no proxy host/port is configured"
            )
        return RouteDecision(
            action="PROXY",
            matched_rule="connection policy: force PROXY",
            proxy_summary=proxy_label,
        )

    if not proxy_cfg.enabled:
        return RouteDecision(action="DIRECT", matched_rule="global proxy disabled -> DIRECT")

    if not proxy_cfg.host or not proxy_cfg.port:
        raise ProxyConnectionError("Global proxy routing is enabled but proxy host/port is empty")

    for idx, rule in enumerate(proxy_cfg.rules):
        if not rule.enabled:
            continue
        if _rule_matches_host(target_host, rule):
            desc = f"rule #{idx + 1} [{rule.type}: {rule.pattern}] -> {rule.action}"
            if rule.remark:
                desc += f" ({rule.remark})"
            return RouteDecision(
                action=rule.action,
                matched_rule=desc,
                proxy_summary=proxy_label if rule.action == "PROXY" else None,
            )

    fallback = proxy_cfg.default_policy
    return RouteDecision(
        action=fallback,
        matched_rule=f"no rule matched -> default policy ({fallback})",
        proxy_summary=proxy_label if fallback == "PROXY" else None,
    )


def open_routed_socket(
    target_host: str,
    target_port: int,
    *,
    timeout: float,
    proxy_cfg: NetworkProxyConfig,
    conn_policy: ConnectionProxyPolicy = "auto",
    registry: DialerRegistry,
) -> tuple[socket.socket, RouteDecision]:
    decision = decide_route(target_host, proxy_cfg, conn_policy)
    dialer = (
        registry.get_direct()
        if decision.action == "DIRECT"
        else registry.get(proxy_cfg.protocol)
    )
    sock = dialer.open_socket(target_host, int(target_port), proxy_cfg, timeout)
    logger.debug(
        "Dialed %s -> %s:%d via adapter=%s (%s)",
        decision.action,
        target_host,
        target_port,
        dialer.capability.adapter_id,
        decision.matched_rule,
    )
    return sock, decision


def probe_routed_target(
    target_host: str,
    target_port: int,
    *,
    proxy_cfg: NetworkProxyConfig,
    registry: DialerRegistry,
    conn_policy: ConnectionProxyPolicy = "auto",
    timeout: float = 10.0,
) -> dict[str, object]:
    decision = decide_route(target_host, proxy_cfg, conn_policy)
    started = time.perf_counter()
    sock, _ = open_routed_socket(
        target_host,
        target_port,
        timeout=timeout,
        proxy_cfg=proxy_cfg,
        conn_policy=conn_policy,
        registry=registry,
    )
    try:
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
    finally:
        try:
            sock.close()
        except Exception:
            pass

    return {
        "ok": True,
        "target": f"{target_host}:{target_port}",
        "action": decision.action,
        "matched_rule": decision.matched_rule,
        "proxy_summary": decision.proxy_summary,
        "latency_ms": latency_ms,
        "message": (
            f"connected ({latency_ms} ms) via proxy {decision.proxy_summary}"
            if decision.action == "PROXY"
            else f"connected ({latency_ms} ms) DIRECT"
        ),
    }
