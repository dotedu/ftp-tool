"""HTTP CONNECT tunnel dialer with strict delimiter reading that never consumes upstream banner bytes."""

from __future__ import annotations

import base64
import socket

from ..models import NetworkProxyConfig
from .base import DialerCapability, ProxyConnectionError, ProxyDialer


class HttpConnectDialer(ProxyDialer):
    capability = DialerCapability(
        scheme="http",
        display_name="HTTP CONNECT",
        contract_version="1.0",
        supports_remote_dns=True,
        supports_auth=True,
        secret_fields=("password",),
        config_schema={
            "type": "object",
            "properties": {
                "host": {"type": "string", "title": "代理主机"},
                "port": {"type": "integer", "title": "代理端口"},
                "username": {"type": "string", "title": "用户名"},
                "password": {"type": "string", "title": "密码", "secret": True},
            },
            "required": ["host", "port"],
        },
        is_proxy=True,
        default_port=8080,
    )

    def open_socket(
        self,
        target_host: str,
        target_port: int,
        proxy_cfg: NetworkProxyConfig,
        timeout: float,
    ) -> socket.socket:
        try:
            sock = socket.create_connection((proxy_cfg.host, int(proxy_cfg.port)), timeout=timeout)
            sock.settimeout(timeout)
        except OSError as exc:
            raise ProxyConnectionError(
                f"Cannot connect to HTTP CONNECT proxy {proxy_cfg.host}:{proxy_cfg.port}: {exc}"
            ) from exc

        try:
            authority = (
                f"[{target_host}]:{target_port}"
                if ":" in target_host and not target_host.startswith("[")
                else f"{target_host}:{target_port}"
            )
            headers = [
                f"CONNECT {authority} HTTP/1.1",
                f"Host: {authority}",
                "Proxy-Connection: Keep-Alive",
            ]
            if proxy_cfg.username:
                raw_cred = f"{proxy_cfg.username}:{proxy_cfg.password or ''}".encode("utf-8")
                headers.append(f"Proxy-Authorization: Basic {base64.b64encode(raw_cred).decode('ascii')}")
            sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("utf-8"))

            # Read strictly one byte at a time until the header terminator.
            # A buffered read could swallow the first upstream SSH/FTP banner bytes.
            resp_buf = bytearray()
            while not resp_buf.endswith(b"\r\n\r\n"):
                chunk = sock.recv(1)
                if not chunk:
                    raise ProxyConnectionError(
                        "HTTP CONNECT proxy closed connection before tunnel response"
                    )
                resp_buf.extend(chunk)
                if len(resp_buf) > 16384:
                    raise ProxyConnectionError("HTTP CONNECT response header exceeded 16 KB limit")

            header_text = resp_buf.decode("iso-8859-1", errors="replace")
            status_line = header_text.split("\r\n", 1)[0]
            parts = status_line.split(" ", 2)
            status_code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
            if status_code != 200:
                raise ProxyConnectionError(
                    f"HTTP CONNECT to {authority} failed: {status_line}"
                )
            return sock
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise
