"""Routed HTTP delivery for notifier plugins using httpx + httpcore with DialerRegistry sockets."""

from __future__ import annotations

import json
import logging
import select
import socket
import ssl
import time
from typing import Any, Iterable

import httpcore
import httpx

from ..dialers.base import DialerRegistry
from ..dialers.router import open_routed_socket
from ..models import ConnectionProxyPolicy, NetworkProxyConfig
from .base import NotifierDeliveryError

logger = logging.getLogger("fileflow.notifier.http")


class _RoutedNetworkStream(httpcore.NetworkStream):
    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        try:
            self._sock.settimeout(timeout)
            return self._sock.recv(max_bytes)
        except socket.timeout as exc:
            raise httpcore.ReadTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore.ReadError(str(exc)) from exc

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not buffer:
            return
        try:
            self._sock.settimeout(timeout)
            while buffer:
                n = self._sock.send(buffer)
                buffer = buffer[n:]
        except socket.timeout as exc:
            raise httpcore.WriteTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore.WriteError(str(exc)) from exc

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        try:
            self._sock.settimeout(timeout)
            wrapped = ssl_context.wrap_socket(
                self._sock, server_hostname=server_hostname, do_handshake_on_connect=True
            )
            return _RoutedNetworkStream(wrapped)
        except OSError as exc:
            raise httpcore.ConnectError(str(exc)) from exc

    def get_extra_info(self, info: str) -> Any:
        if info == "socket":
            return self._sock
        if info == "is_readable":
            try:
                return bool(select.select([self._sock], [], [], 0)[0])
            except Exception:
                return False
        if info in ("client_addr", "server_addr"):
            try:
                return self._sock.getsockname() if info == "client_addr" else self._sock.getpeername()
            except Exception:
                return None
        return None


class _RoutedNetworkBackend(httpcore.NetworkBackend):
    def __init__(
        self,
        *,
        dialers: DialerRegistry,
        proxy_cfg: NetworkProxyConfig,
        proxy_policy: ConnectionProxyPolicy,
        timeout: float,
    ) -> None:
        self._dialers = dialers
        self._proxy_cfg = proxy_cfg
        self._proxy_policy = proxy_policy
        self._timeout = timeout

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        try:
            sock, _decision = open_routed_socket(
                host,
                int(port),
                timeout=float(timeout or self._timeout),
                proxy_cfg=self._proxy_cfg,
                conn_policy=self._proxy_policy,
                registry=self._dialers,
            )
            return _RoutedNetworkStream(sock)
        except Exception as exc:
            raise httpcore.ConnectError(str(exc)) from exc


class _PoolByteStream(httpx.SyncByteStream):
    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def __iter__(self) -> Iterable[bytes]:
        yield from self._stream

    def close(self) -> None:
        try:
            self._stream.close()
        except Exception:
            pass


class _RoutedHttpxTransport(httpx.BaseTransport):
    def __init__(self, backend: httpcore.NetworkBackend) -> None:
        self._pool = httpcore.ConnectionPool(
            network_backend=backend,
            ssl_context=ssl.create_default_context(),
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        resp = self._pool.handle_request(req)
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_PoolByteStream(resp.stream),
            extensions=resp.extensions,
        )

    def close(self) -> None:
        try:
            self._pool.close()
        except Exception:
            pass


class NotifierHttpClient:
    """HTTP POST client with routed dialing, 10s timeout, and at most 2 retries."""

    def __init__(
        self,
        *,
        dialers: DialerRegistry,
        proxy_cfg: NetworkProxyConfig,
        proxy_policy: ConnectionProxyPolicy = "auto",
        timeout: float = 10.0,
        max_retries: int = 2,
    ) -> None:
        self._dialers = dialers
        self._proxy_cfg = proxy_cfg
        self._proxy_policy = proxy_policy
        self._timeout = float(timeout)
        self._max_retries = int(max_retries)

    def post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        hdrs = {"Content-Type": "application/json; charset=utf-8"}
        if headers:
            hdrs.update(headers)
        return self.post_raw(url, raw, headers=hdrs)

    def post_raw(
        self,
        url: str,
        raw_body: bytes,
        *,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            backend = _RoutedNetworkBackend(
                dialers=self._dialers,
                proxy_cfg=self._proxy_cfg,
                proxy_policy=self._proxy_policy,
                timeout=self._timeout,
            )
            transport = _RoutedHttpxTransport(backend)
            try:
                with httpx.Client(transport=transport, timeout=self._timeout) as client:
                    resp = client.post(url, content=raw_body, headers=headers or {})
                    if resp.status_code >= 400:
                        raise NotifierDeliveryError(
                            f"Notifier endpoint returned HTTP {resp.status_code}: {resp.text[:200]}"
                        )
                    return resp
            except NotifierDeliveryError as exc:
                last_exc = exc
            except Exception as exc:
                last_exc = exc
            finally:
                try:
                    transport.close()
                except Exception:
                    pass
            if attempt < self._max_retries:
                time.sleep(0.05 * (attempt + 1))
        raise NotifierDeliveryError(
            f"Notifier HTTP POST to {url} failed after {self._max_retries + 1} attempts: {last_exc}"
        )
