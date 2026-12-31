"""Direct dialer: plain TCP connection without any tunnel."""

from __future__ import annotations

import socket

from ..models import NetworkProxyConfig
from .base import DialerCapability, ProxyConnectionError, ProxyDialer


class DirectDialer(ProxyDialer):
    capability = DialerCapability(
        scheme="direct",
        display_name="直连",
        contract_version="1.0",
        supports_remote_dns=False,
        supports_auth=False,
        secret_fields=(),
        config_schema={"type": "object", "properties": {}, "required": []},
        is_proxy=False,
        default_port=None,
    )

    def open_socket(
        self,
        target_host: str,
        target_port: int,
        proxy_cfg: NetworkProxyConfig,
        timeout: float,
    ) -> socket.socket:
        try:
            sock = socket.create_connection((target_host, int(target_port)), timeout=timeout)
            sock.settimeout(timeout)
            return sock
        except OSError as exc:
            raise ProxyConnectionError(
                f"Direct connection to {target_host}:{target_port} failed: {exc}"
            ) from exc
