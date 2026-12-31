"""Explicit FTPS (AUTH TLS + PROT P) transport with routed data sockets and TLS session reuse."""

from __future__ import annotations

import ftplib
import logging
import socket
import ssl
from typing import Any

from .base import (
    RemoteConnectionError,
    RemoteSession,
    TransportCapability,
    TransportConnectContext,
    TransportFactory,
    transport_option,
)
from .ftp import FtpSession, RoutedFTPMixin

logger = logging.getLogger("fileflow.transport.ftps")


class RoutedFTP_TLS(RoutedFTPMixin, ftplib.FTP_TLS):
    def __init__(
        self,
        *,
        encoding: str = "utf-8",
        dialers: Any,
        proxy_cfg: Any,
        conn_policy: str = "auto",
        read_timeout: float = 15.0,
        context: ssl.SSLContext | None = None,
    ) -> None:
        self._ff_dialers = dialers
        self._ff_proxy_cfg = proxy_cfg
        self._ff_conn_policy = conn_policy
        self._ff_read_timeout = read_timeout
        super().__init__(encoding=encoding, context=context)

    def ntransfercmd(self, cmd: str, rest: int | None = None):
        conn, size = RoutedFTPMixin.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn.settimeout(self._ff_read_timeout)
            control_session = getattr(self.sock, "session", None)
            conn = self.context.wrap_socket(
                conn,
                server_hostname=self.host if ssl.HAS_SNI else None,
                session=control_session,
            )
        return conn, size


class FtpsTransportFactory(TransportFactory):
    capability = TransportCapability(
        protocol_id="ftps",
        display_name="FTPS",
        contract_version="1.0",
        default_port=21,
        supports_host_key_pinning=False,
        supports_channel_multiplex=False,
        supports_resume_offset=True,
        supports_private_key=False,
        secret_fields=("password",),
        config_schema={
            "type": "object",
            "properties": {
                "password": {"type": "string", "title": "密码", "secret": True},
                "passive_mode": {"type": "boolean", "title": "被动模式", "default": True},
                "encoding": {"type": "string", "title": "路径编码", "default": "utf-8"},
            },
            "required": [],
        },
    )

    def create_session(self, ctx: TransportConnectContext) -> RemoteSession:
        conn = ctx.conn_row
        host = str(conn["host"])
        port = int(conn["port"])
        username = str(conn["username"])
        password = transport_option(ctx, "password") or ""
        passive = bool(transport_option(ctx, "passive_mode", True))
        encoding = transport_option(ctx, "encoding") or "utf-8"
        timeout = float(ctx.timeout_seconds)
        policy = conn.get("proxy_policy") or "auto"

        ssl_context = ssl.create_default_context()
        ftp = RoutedFTP_TLS(
            encoding=encoding,
            dialers=ctx.dialers,
            proxy_cfg=ctx.proxy_cfg,
            conn_policy=policy,
            read_timeout=float(ctx.socket_read_timeout_seconds),
            context=ssl_context,
        )
        try:
            ftp.connect(host=host, port=port, timeout=timeout)
            ftp.auth()
            ftp.login(user=username, passwd=password)
            ftp.prot_p()
        except Exception as exc:
            try:
                ftp.close()
            except Exception:
                pass
            if isinstance(exc, RemoteConnectionError):
                raise
            raise RemoteConnectionError(
                f"FTPS connection failed for {host}:{port}: {exc}"
            ) from exc

        effective_passive = True if (
            ftp._ff_route_decision and ftp._ff_route_decision.action == "PROXY"
        ) else passive
        ftp.set_pasv(effective_passive)
        try:
            if ftp.sock is not None:
                ftp.sock.settimeout(float(ctx.socket_read_timeout_seconds))
        except Exception:
            pass
        return FtpSession(ftp, protocol="ftps", read_timeout=float(ctx.socket_read_timeout_seconds))
