"""SOCKS5 / SOCKS5h dialers with remote domain resolution support (ATYP 0x03)."""

from __future__ import annotations

import ipaddress
import socket
import struct

from ..models import NetworkProxyConfig
from .base import DialerCapability, ProxyConnectionError, ProxyDialer


_SOCKS5_ERRORS = {
    0x01: "general SOCKS server failure",
    0x02: "connection not allowed by proxy ruleset",
    0x03: "network unreachable from side-router",
    0x04: "target host unreachable from side-router",
    0x05: "connection refused by target server",
    0x06: "TTL expired",
    0x07: "COMMAND not supported",
    0x08: "address type not supported",
}


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ProxyConnectionError("Proxy closed connection unexpectedly during handshake")
        buf.extend(chunk)
    return bytes(buf)


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.strip().strip("[]"))
    except ValueError:
        return None


def _dial_socks5(
    proxy_cfg: NetworkProxyConfig,
    target_host: str,
    target_port: int,
    timeout: float,
    *,
    remote_dns: bool,
) -> socket.socket:
    try:
        sock = socket.create_connection((proxy_cfg.host, int(proxy_cfg.port)), timeout=timeout)
        sock.settimeout(timeout)
    except OSError as exc:
        raise ProxyConnectionError(
            f"Cannot connect to SOCKS5 proxy {proxy_cfg.host}:{proxy_cfg.port}: {exc}"
        ) from exc

    try:
        if proxy_cfg.username:
            sock.sendall(b"\x05\x02\x00\x02")
        else:
            sock.sendall(b"\x05\x01\x00")

        ver, method = _recv_exact(sock, 2)
        if ver != 0x05:
            raise ProxyConnectionError(f"Invalid SOCKS5 greeting version {ver}")
        if method == 0xFF:
            raise ProxyConnectionError("SOCKS5 proxy rejected authentication methods")

        if method == 0x02:
            user_b = (proxy_cfg.username or "").encode("utf-8")
            pass_b = (proxy_cfg.password or "").encode("utf-8")
            if len(user_b) > 255 or len(pass_b) > 255:
                raise ProxyConnectionError("SOCKS5 credentials exceed 255 bytes")
            sock.sendall(b"\x01" + bytes([len(user_b)]) + user_b + bytes([len(pass_b)]) + pass_b)
            _auth_ver, auth_status = _recv_exact(sock, 2)
            if auth_status != 0x00:
                raise ProxyConnectionError("SOCKS5 username/password authentication failed")
        elif method != 0x00:
            raise ProxyConnectionError(f"Unsupported SOCKS5 auth method: {method}")

        ip_obj = _parse_ip_literal(target_host)
        if ip_obj is None and not remote_dns:
            infos = socket.getaddrinfo(
                target_host, target_port, family=socket.AF_INET, type=socket.SOCK_STREAM
            )
            if not infos:
                infos = socket.getaddrinfo(target_host, target_port, type=socket.SOCK_STREAM)
            if not infos:
                raise ProxyConnectionError(f"Local DNS resolution failed for {target_host}")
            ip_obj = _parse_ip_literal(infos[0][4][0])

        req = bytearray(b"\x05\x01\x00")
        if isinstance(ip_obj, ipaddress.IPv4Address):
            req.append(0x01)
            req.extend(ip_obj.packed)
        elif isinstance(ip_obj, ipaddress.IPv6Address):
            req.append(0x04)
            req.extend(ip_obj.packed)
        else:
            host_bytes = target_host.strip().encode("idna")
            if len(host_bytes) > 255:
                raise ProxyConnectionError(f"Target hostname too long for SOCKS5: {target_host}")
            req.append(0x03)
            req.append(len(host_bytes))
            req.extend(host_bytes)
        req.extend(struct.pack("!H", int(target_port)))
        sock.sendall(bytes(req))

        r_ver, rep, _rsv, atyp = _recv_exact(sock, 4)
        if r_ver != 0x05:
            raise ProxyConnectionError(f"Invalid SOCKS5 reply version: {r_ver}")
        if rep != 0x00:
            reason = _SOCKS5_ERRORS.get(rep, f"code 0x{rep:02x}")
            raise ProxyConnectionError(
                f"SOCKS5 connect to {target_host}:{target_port} failed: {reason}"
            )

        if atyp == 0x01:
            _recv_exact(sock, 4 + 2)
        elif atyp == 0x04:
            _recv_exact(sock, 16 + 2)
        elif atyp == 0x03:
            dlen = _recv_exact(sock, 1)[0]
            _recv_exact(sock, dlen + 2)
        else:
            raise ProxyConnectionError(f"Unknown SOCKS5 bound address type: {atyp}")
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


class Socks5hDialer(ProxyDialer):
    """SOCKS5 with remote DNS resolution (ATYP=0x03 sends the domain to the proxy)."""

    capability = DialerCapability(
        scheme="socks5h",
        display_name="SOCKS5h",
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
        default_port=1080,
    )

    def open_socket(
        self,
        target_host: str,
        target_port: int,
        proxy_cfg: NetworkProxyConfig,
        timeout: float,
    ) -> socket.socket:
        return _dial_socks5(proxy_cfg, target_host, target_port, timeout, remote_dns=True)


class Socks5Dialer(ProxyDialer):
    """SOCKS5 with local DNS resolution performed before sending the CONNECT request."""

    capability = DialerCapability(
        scheme="socks5",
        display_name="SOCKS5",
        contract_version="1.0",
        supports_remote_dns=False,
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
        default_port=1080,
    )

    def open_socket(
        self,
        target_host: str,
        target_port: int,
        proxy_cfg: NetworkProxyConfig,
        timeout: float,
    ) -> socket.socket:
        return _dial_socks5(proxy_cfg, target_host, target_port, timeout, remote_dns=False)
