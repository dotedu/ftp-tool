"""Narrow remote transport contracts, optional capability protocols, registry, limiter, and shared job context."""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
import logging
import threading
import time
from typing import Any, BinaryIO, Callable, Iterator, Mapping, Protocol, runtime_checkable

from ..contracts import AdapterRegistry, RegistryError
from ..dialers.base import DialerRegistry, ProxyConnectionError
from ..dialers.router import RouteDecision, decide_route, open_routed_socket
from ..models import ConnectionProxyPolicy, NetworkProxyConfig

logger = logging.getLogger("fileflow.transport")


class RemoteConnectionError(RuntimeError):
    """Base error for remote transport and protocol failures."""


class HostKeyVerificationError(RemoteConnectionError):
    """Raised when the presented host key mismatches the pinned TOFU key."""


class TransferCancelledError(RuntimeError):
    """Raised when an active transfer is cancelled by user request."""


@dataclass
class RemoteEntry:
    name: str
    full_path: str
    is_dir: bool
    size: int
    mtime: int  # UTC epoch seconds


@dataclass
class DiscoveredHostKey:
    key_type: str
    key_base64: str
    fingerprint: str
    newly_pinned: bool


@dataclass(frozen=True)
class TransportCapability:
    protocol_id: str
    display_name: str
    contract_version: str
    default_port: int
    supports_host_key_pinning: bool
    supports_channel_multiplex: bool
    supports_resume_offset: bool
    supports_private_key: bool
    secret_fields: tuple[str, ...]
    config_schema: dict[str, Any]

    @property
    def adapter_id(self) -> str:
        return self.protocol_id


@dataclass
class TransportConnectContext:
    conn_row: dict[str, Any]
    proxy_cfg: NetworkProxyConfig
    dialers: DialerRegistry
    timeout_seconds: float
    socket_read_timeout_seconds: float
    options: dict[str, Any] = field(default_factory=dict)
    host_key_verifier: Callable[[dict[str, Any], str, str, str], DiscoveredHostKey] | None = None
    cancel_event: threading.Event | None = None


def transport_option(ctx: TransportConnectContext, key: str, default: Any = None) -> Any:
    if key in ctx.options:
        return ctx.options[key]
    if key in ctx.conn_row:
        return ctx.conn_row[key]
    return default


class RemoteSession(ABC):
    """Narrow session contract; concrete protocols implement only these operations."""

    @abstractmethod
    def list_dir(self, remote_dir: str) -> list[RemoteEntry]:
        raise NotImplementedError

    @abstractmethod
    def stat_file(self, remote_path: str) -> RemoteEntry:
        raise NotImplementedError

    @abstractmethod
    def open_reader(
        self,
        remote_path: str,
        offset: int = 0,
        file_size: int | None = None,
    ) -> Any:
        """Return a context manager yielding a binary stream positioned at `offset`.

        `file_size`, when provided, is the total remote file size; transports may
        use it to size read-ahead without an extra round-trip.
        """
        raise NotImplementedError

    @abstractmethod
    def delete_file(self, remote_path: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def force_abort(self) -> None:
        """Thread-safe hard close of underlying sockets to unblock reads immediately."""
        raise NotImplementedError

    @abstractmethod
    def close(self) -> None:
        raise NotImplementedError

    def pwd(self) -> str:
        return "/"

    def is_healthy(self) -> bool:
        return True


class SharedTransportHandle(ABC):
    """A multiplexed underlying connection that can open multiple sessions."""

    route_decision: RouteDecision | None = None

    @abstractmethod
    def open_session(self, ctx: TransportConnectContext) -> RemoteSession:
        raise NotImplementedError

    @abstractmethod
    def close(self) -> None:
        raise NotImplementedError

    @property
    @abstractmethod
    def is_active(self) -> bool:
        raise NotImplementedError


class TransportFactory(ABC):
    capability: TransportCapability

    @abstractmethod
    def create_session(self, ctx: TransportConnectContext) -> RemoteSession:
        raise NotImplementedError


@runtime_checkable
class MultiplexableTransport(Protocol):
    def open_shared_handle(self, ctx: TransportConnectContext) -> SharedTransportHandle:
        ...


@runtime_checkable
class HostKeyPinningTransport(Protocol):
    def verify_host_key(
        self,
        conn_row: Mapping[str, Any],
        presented_key_type: str,
        presented_key_base64: str,
        presented_fingerprint: str,
    ) -> DiscoveredHostKey:
        ...


class TransportRegistry(AdapterRegistry[TransportCapability, TransportFactory]):
    def __init__(self) -> None:
        super().__init__(
            key_of=lambda factory: factory.capability.protocol_id,
            capability_of=lambda factory: factory.capability,
            kind="transport",
        )

    def protocol_ids(self) -> list[str]:
        return self.ids()


class GlobalConnectionLimiter:
    """Process-wide per-connection session limiter shared by jobs, rule runs, and previews."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._active_counts: dict[str, int] = {}
        self._cond = threading.Condition(self._guard)

    @contextmanager
    def acquire_session(
        self,
        connection_id: str,
        max_sessions: int,
        timeout: float = 300.0,
    ) -> Iterator[None]:
        cap = max(1, int(max_sessions))
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._active_counts.get(connection_id, 0) >= cap:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RemoteConnectionError(
                        f"Timed out waiting for a session slot on connection {connection_id} (limit={cap})"
                    )
                self._cond.wait(timeout=remaining)
            self._active_counts[connection_id] = self._active_counts.get(connection_id, 0) + 1
        try:
            yield
        finally:
            with self._cond:
                cur = self._active_counts.get(connection_id, 1) - 1
                if cur <= 0:
                    self._active_counts.pop(connection_id, None)
                else:
                    self._active_counts[connection_id] = cur
                self._cond.notify_all()

    def active_count(self, connection_id: str) -> int:
        with self._guard:
            return self._active_counts.get(connection_id, 0)

    def all_active_counts(self) -> dict[str, int]:
        with self._guard:
            return dict(self._active_counts)


global_connection_limiter = GlobalConnectionLimiter()


class SharedJobConnectionContext:
    """
    Job-scoped shared connection context.
    All capability decisions inspect only declared capability flags and optional capability protocols.
    """

    def __init__(
        self,
        conn_row: dict[str, Any],
        *,
        transports: TransportRegistry,
        proxy_cfg: NetworkProxyConfig,
        dialers: DialerRegistry,
        timeout_seconds: int | None = None,
        socket_read_timeout_seconds: float = 15.0,
        limiter: GlobalConnectionLimiter = global_connection_limiter,
        on_pin_host_key: Callable[[str, str, str], None] | None = None,
        cancel_event: threading.Event | None = None,
        on_session_opened: Callable[[RemoteSession], None] | None = None,
        on_session_closed: Callable[[RemoteSession], None] | None = None,
    ) -> None:
        self.conn_row = conn_row
        self.connection_id = str(conn_row["id"])
        self.factory = transports.get(str(conn_row["protocol"]))
        self.capability = self.factory.capability
        self.max_sessions = max(1, int(conn_row.get("max_concurrent_sessions") or 2))
        self.timeout = float(timeout_seconds or conn_row.get("timeout_seconds") or 30)
        self.socket_read_timeout = float(socket_read_timeout_seconds)
        self.proxy_cfg = proxy_cfg
        self.dialers = dialers
        self._limiter = limiter
        self.on_pin_host_key = on_pin_host_key
        self._cancel_event = cancel_event
        self._on_session_opened = on_session_opened
        self._on_session_closed = on_session_closed

        self._can_multiplex = bool(self.capability.supports_channel_multiplex) and isinstance(
            self.factory, MultiplexableTransport
        )
        self._can_pin_host_key = bool(self.capability.supports_host_key_pinning) and isinstance(
            self.factory, HostKeyPinningTransport
        )

        self._lock = threading.RLock()
        self._shared_handle: SharedTransportHandle | None = None
        self._idle_sessions: list[RemoteSession] = []
        self._all_sessions: list[RemoteSession] = []
        self.discovered_host_key: DiscoveredHostKey | None = None
        self.route_decision: RouteDecision | None = None
        self.tcp_connections_opened = 0
        self.sessions_opened = 0

    def _verify_host_key(
        self,
        conn_row: dict[str, Any],
        key_type: str,
        key_base64: str,
        fingerprint: str,
    ) -> DiscoveredHostKey:
        if not self._can_pin_host_key:
            raise RemoteConnectionError("Transport does not declare host key pinning capability")
        verifier = self.factory
        discovered = verifier.verify_host_key(  # type: ignore[attr-defined]
            conn_row, key_type, key_base64, fingerprint
        )
        self.discovered_host_key = discovered
        if discovered.newly_pinned:
            conn_row["host_key_type"] = discovered.key_type
            conn_row["host_key_base64"] = discovered.key_base64
            conn_row["host_key_fingerprint"] = discovered.fingerprint
            logger.info(
                "TOFU learned SSH host key for %s:%s -> %s (%s)",
                conn_row.get("host"),
                conn_row.get("port"),
                discovered.key_type,
                discovered.fingerprint,
            )
            if self.on_pin_host_key is not None:
                self.on_pin_host_key(
                    discovered.key_type, discovered.key_base64, discovered.fingerprint
                )
        return discovered

    def _build_connect_ctx(self) -> TransportConnectContext:
        return TransportConnectContext(
            conn_row=self.conn_row,
            proxy_cfg=self.proxy_cfg,
            dialers=self.dialers,
            timeout_seconds=self.timeout,
            socket_read_timeout_seconds=self.socket_read_timeout,
            options=dict(self.conn_row.get("options") or {}),
            host_key_verifier=self._verify_host_key if self._can_pin_host_key else None,
            cancel_event=self._cancel_event,
        )

    def _ensure_shared_handle(self) -> SharedTransportHandle:
        with self._lock:
            if self._shared_handle is not None and self._shared_handle.is_active:
                return self._shared_handle
            if self._shared_handle is not None:
                try:
                    self._shared_handle.close()
                except Exception:
                    pass
            ctx = self._build_connect_ctx()
            handle = self.factory.open_shared_handle(ctx)  # type: ignore[attr-defined]
            self._shared_handle = handle
            self.route_decision = handle.route_decision or self.route_decision
            self.tcp_connections_opened += 1
            return handle

    def _register_session(self, session: RemoteSession) -> None:
        with self._lock:
            self._all_sessions.append(session)
            self.sessions_opened += 1
        if self._on_session_opened is not None:
            try:
                self._on_session_opened(session)
            except Exception:
                logger.warning("session open observer failed", exc_info=True)

    def _unregister_session(self, session: RemoteSession) -> None:
        with self._lock:
            if session in self._all_sessions:
                self._all_sessions.remove(session)
            if session in self._idle_sessions:
                self._idle_sessions.remove(session)
        if self._on_session_closed is not None:
            try:
                self._on_session_closed(session)
            except Exception:
                logger.warning("session close observer failed", exc_info=True)

    def _discard_session(self, session: RemoteSession) -> None:
        try:
            session.close()
        except Exception:
            pass
        self._unregister_session(session)

    def _create_new_session(self) -> RemoteSession:
        if self._can_multiplex:
            handle = self._ensure_shared_handle()
            session = handle.open_session(self._build_connect_ctx())
            self._register_session(session)
            return session

        ctx = self._build_connect_ctx()
        session = self.factory.create_session(ctx)
        with self._lock:
            self.tcp_connections_opened += 1
        self._register_session(session)
        return session

    @contextmanager
    def checkout_session(self) -> Iterator[RemoteSession]:
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise TransferCancelledError("Job cancelled before opening session")

        with self._limiter.acquire_session(
            self.connection_id,
            self.max_sessions,
            timeout=max(60.0, float(self.timeout) * 4),
        ):
            session: RemoteSession | None = None
            while True:
                with self._lock:
                    candidate = self._idle_sessions.pop() if self._idle_sessions else None
                if candidate is None:
                    break
                if candidate.is_healthy():
                    session = candidate
                    break
                self._discard_session(candidate)

            if session is None:
                session = self._create_new_session()

            if self._cancel_event is not None and self._cancel_event.is_set():
                self._discard_session(session)
                raise TransferCancelledError("Job cancelled")

            try:
                yield session
            except Exception as exc:
                self._discard_session(session)
                if self._cancel_event is not None and self._cancel_event.is_set():
                    raise TransferCancelledError("Job cancelled") from exc
                raise
            else:
                healthy = False
                try:
                    healthy = session.is_healthy()
                except Exception:
                    healthy = False
                if healthy:
                    with self._lock:
                        self._idle_sessions.append(session)
                else:
                    self._discard_session(session)

    def invalidate_connection(self) -> None:
        """Drop broken shared transport/sessions so the next checkout reconnects cleanly."""
        with self._lock:
            sessions = list(self._all_sessions)
            idle = list(self._idle_sessions)
            self._idle_sessions.clear()
            handle = self._shared_handle
            self._shared_handle = None
        for sess in idle:
            try:
                sess.close()
            except Exception:
                pass
        for sess in sessions:
            if sess not in idle:
                try:
                    sess.close()
                except Exception:
                    pass
            self._unregister_session(sess)
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            self._idle_sessions.clear()
            sessions = list(self._all_sessions)
            self._all_sessions.clear()
            handle = self._shared_handle
            self._shared_handle = None
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
            self._unregister_session(sess)
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass


def test_connection_profile(
    conn_row: dict[str, Any],
    *,
    transports: TransportRegistry,
    dialers: DialerRegistry,
    proxy_cfg: NetworkProxyConfig | None = None,
    on_pin_host_key: Callable[[str, str, str], None] | None = None,
) -> dict[str, Any]:
    """Verify route, host key (TOFU verify), authentication, and initial working directory."""
    started = time.perf_counter()
    eff_proxy = proxy_cfg or NetworkProxyConfig()
    planned_route = decide_route(
        conn_row["host"],
        eff_proxy,
        conn_row.get("proxy_policy") or "auto",
    )
    ctx = SharedJobConnectionContext(
        conn_row,
        transports=transports,
        proxy_cfg=eff_proxy,
        dialers=dialers,
        on_pin_host_key=on_pin_host_key,
    )
    try:
        with ctx.checkout_session() as sess:
            cwd = sess.pwd()
            sample = sess.list_dir(cwd)
            latency_ms = round((time.perf_counter() - started) * 1000, 1)
            hk = ctx.discovered_host_key
            rd = ctx.route_decision or planned_route
            route_desc = (
                f"via proxy {rd.proxy_summary} ({rd.matched_rule})"
                if rd.action == "PROXY"
                else f"direct ({rd.matched_rule})"
            )
            return {
                "ok": True,
                "protocol": conn_row["protocol"],
                "host": f"{conn_row['host']}:{conn_row['port']}",
                "working_directory": cwd,
                "entries_in_root": len(sample),
                "route_action": rd.action,
                "route_detail": route_desc,
                "host_key": f"{hk.key_type} {hk.fingerprint}" if hk else None,
                "host_key_type": hk.key_type if hk else None,
                "host_key_base64": hk.key_base64 if hk else None,
                "host_key_fingerprint": hk.fingerprint if hk else None,
                "host_key_newly_pinned": hk.newly_pinned if hk else False,
                "latency_ms": latency_ms,
                "message": f"connected ({latency_ms} ms) - {route_desc} - cwd {cwd}",
            }
    finally:
        ctx.close()
