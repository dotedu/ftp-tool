"""SFTP transport: TOFU host key pinning before credentials, channel multiplexing, and read-time watchdog."""

from __future__ import annotations

import base64
import hashlib
import io
import logging
from pathlib import Path
import posixpath
import socket
import stat
import threading
from typing import Any, BinaryIO, Mapping

import paramiko
from paramiko.sftp import CMD_READ, int64

from ..dialers.router import RouteDecision, open_routed_socket
from .base import (
    DiscoveredHostKey,
    HostKeyPinningTransport,
    HostKeyVerificationError,
    MultiplexableTransport,
    RemoteConnectionError,
    RemoteEntry,
    RemoteSession,
    SharedTransportHandle,
    TransportCapability,
    TransportConnectContext,
    TransportFactory,
    transport_option,
)

logger = logging.getLogger("fileflow.transport.sftp")

# Pipelined SFTP reads: 64 in-flight requests x 32 KiB SFTPFile.MAX_REQUEST_SIZE = 2 MiB bound.
_PREFETCH_MIN_BYTES = 64 * 1024
_PREFETCH_MAX_CONCURRENT_REQUESTS = 64
_PREFETCH_WAIT_SECONDS = 0.005
_SSH_WINDOW_SIZE = 4 * 1024 * 1024
_SSH_MAX_PACKET_SIZE = 32768


def compute_ssh_key_fingerprint(key: paramiko.PKey) -> str:
    digest = hashlib.sha256(key.asbytes()).digest()
    b64 = base64.b64encode(digest).decode("ascii").rstrip("=")
    return f"SHA256:{b64}"


def load_paramiko_pkey(
    key_text: str | None,
    key_path: str | None,
    passphrase: str | None,
) -> paramiko.PKey:
    raw: str | None = key_text
    if not raw and key_path:
        p = Path(key_path)
        if not p.exists():
            raise RemoteConnectionError(f"Private key file not found: {p}")
        raw = p.read_text(encoding="utf-8")
    if not raw:
        raise RemoteConnectionError(
            "Private key auth selected, but no private_key or private_key_path provided"
        )

    key_classes: list[type[paramiko.PKey]] = []
    for attr in ("Ed25519Key", "ECDSAKey", "RSAKey", "DSSKey"):
        cls = getattr(paramiko, attr, None)
        if cls is not None:
            key_classes.append(cls)

    last_err: Exception | None = None
    for cls in key_classes:
        try:
            return cls.from_private_key(io.StringIO(raw), password=passphrase or None)
        except paramiko.PasswordRequiredException as exc:
            raise RemoteConnectionError(
                "Private key requires a passphrase, or passphrase is invalid"
            ) from exc
        except Exception as exc:
            last_err = exc
    raise RemoteConnectionError(f"Unable to parse SSH private key: {last_err}")


class _PrefetchControlledSftpFile(paramiko.SFTPFile):
    """Paramiko SFTPFile whose prefetch worker can be stopped deterministically.

    Paramiko 3.5.1's ``_prefetch_thread`` loops over every chunk and has no
    cancellation hook; on early close (cancel, timeout, error) a worker blocked
    on ``max_concurrent_requests`` spins forever because nobody drains the
    responses.  This override keeps the same bounded window but exits promptly
    when ``abort_prefetch()`` is called or the file is closed.
    """

    def _init_prefetch_control(self) -> None:
        self._prefetch_stop = threading.Event()
        self._prefetch_worker: threading.Thread | None = None

    def _start_prefetch(self, chunks: Any, max_concurrent_requests: Any = None) -> None:
        if not hasattr(self, "_prefetch_stop"):
            self._init_prefetch_control()
        self._prefetching = True
        self._prefetch_done = False
        worker = threading.Thread(
            target=self._prefetch_thread,
            args=(chunks, max_concurrent_requests),
            name="sftp-prefetch",
            daemon=True,
        )
        self._prefetch_worker = worker
        worker.start()

    def _prefetch_thread(self, chunks: Any, max_concurrent_requests: Any) -> None:
        stop = self._prefetch_stop
        for offset, length in chunks:
            while True:
                if stop.is_set() or self._closed:
                    return
                if max_concurrent_requests is None:
                    break
                with self._prefetch_lock:
                    if len(self._prefetch_extents) < max_concurrent_requests:
                        break
                if stop.wait(_PREFETCH_WAIT_SECONDS):
                    return
            if stop.is_set() or self._closed:
                return
            try:
                num = self.sftp._async_request(
                    self, CMD_READ, self.handle, int64(offset), int(length)
                )
            except Exception:
                return
            with self._prefetch_lock:
                self._prefetch_extents[num] = (offset, length)

    def abort_prefetch(self) -> None:
        stop = getattr(self, "_prefetch_stop", None)
        if stop is not None:
            stop.set()
        worker = getattr(self, "_prefetch_worker", None)
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=1.0)


def _enable_prefetch_control(sftp_file: Any) -> None:
    if isinstance(sftp_file, paramiko.SFTPFile) and not isinstance(
        sftp_file, _PrefetchControlledSftpFile
    ):
        sftp_file.__class__ = _PrefetchControlledSftpFile
        sftp_file._init_prefetch_control()


class _SftpClient(paramiko.SFTPClient):
    def open(self, filename: str, mode: str = "r", bufsize: int = -1) -> Any:
        sftp_file = super().open(filename, mode, bufsize)
        _enable_prefetch_control(sftp_file)
        return sftp_file

    file = open


class _SftpReader:
    def __init__(self, sftp_file: Any, *, prefetched: bool = False) -> None:
        self._rf = sftp_file
        self._prefetched = prefetched
        self._closed = False

    def __enter__(self) -> "_SftpReader":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def read(self, n: int) -> bytes:
        return self._rf.read(n)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._prefetched:
            abort = getattr(self._rf, "abort_prefetch", None)
            if abort is not None:
                try:
                    abort()
                except Exception:
                    pass
        try:
            self._rf.close()
        except Exception:
            pass


class SftpSession(RemoteSession):
    def __init__(
        self,
        sftp: paramiko.SFTPClient,
        *,
        read_timeout: float,
        shared_handle: "SftpSharedHandle | None" = None,
    ) -> None:
        self._sftp = sftp
        self._read_timeout = float(read_timeout)
        self._shared_handle = shared_handle
        self._owned_handle: SftpSharedHandle | None = None
        self._aborted = threading.Event()
        self._close_lock = threading.Lock()
        chan = sftp.get_channel()
        if chan is not None:
            chan.settimeout(self._read_timeout)

    def list_dir(self, remote_dir: str) -> list[RemoteEntry]:
        logger.debug("SFTP LISTDIR %s", remote_dir)
        attrs = self._sftp.listdir_attr(remote_dir)
        entries: list[RemoteEntry] = []
        for attr in attrs:
            name = attr.filename
            if name in (".", ".."):
                continue
            mode = attr.st_mode or 0
            is_dir = stat.S_ISDIR(mode)
            size = int(attr.st_size or 0)
            mtime = int(attr.st_mtime or 0)
            full_path = posixpath.join(remote_dir, name)
            if stat.S_ISLNK(mode):
                try:
                    target_stat = self._sftp.stat(full_path)
                    t_mode = target_stat.st_mode or 0
                    is_dir = stat.S_ISDIR(t_mode)
                    size = int(target_stat.st_size or 0)
                    mtime = int(target_stat.st_mtime or mtime)
                except OSError:
                    continue
            entries.append(
                RemoteEntry(
                    name=name,
                    full_path=full_path,
                    is_dir=is_dir,
                    size=size,
                    mtime=mtime,
                )
            )
        entries.sort(key=lambda e: (not e.is_dir, e.name))
        return entries

    def stat_file(self, remote_path: str) -> RemoteEntry:
        attr = self._sftp.stat(remote_path)
        mode = attr.st_mode or 0
        return RemoteEntry(
            name=posixpath.basename(remote_path.rstrip("/")),
            full_path=remote_path,
            is_dir=stat.S_ISDIR(mode),
            size=int(attr.st_size or 0),
            mtime=int(attr.st_mtime or 0),
        )

    def open_reader(
        self,
        remote_path: str,
        offset: int = 0,
        file_size: int | None = None,
    ) -> _SftpReader:
        chan = self._sftp.get_channel()
        if chan is not None:
            chan.settimeout(self._read_timeout)
        logger.debug("SFTP GET %s (offset=%d, size=%s)", remote_path, offset, file_size)
        rf = self._sftp.open(remote_path, "rb")
        if offset > 0:
            rf.seek(offset)
        _enable_prefetch_control(rf)
        prefetched = False
        if file_size is not None and hasattr(rf, "prefetch"):
            remaining = int(file_size) - max(0, int(offset))
            if remaining >= _PREFETCH_MIN_BYTES:
                # Paramiko prefetches from self._realpos, so offset > 0 resumes there.
                rf.prefetch(
                    file_size=int(file_size),
                    max_concurrent_requests=_PREFETCH_MAX_CONCURRENT_REQUESTS,
                )
                prefetched = True
        return _SftpReader(rf, prefetched=prefetched)

    def delete_file(self, remote_path: str) -> None:
        logger.debug("SFTP REMOVE %s", remote_path)
        self._sftp.remove(remote_path)

    def force_abort(self) -> None:
        self._aborted.set()
        with self._close_lock:
            try:
                self._sftp.close()
            except Exception:
                pass
        if self._shared_handle is not None:
            self._shared_handle.force_abort()
        elif self._owned_handle is not None:
            self._owned_handle.force_abort()

    def close(self) -> None:
        with self._close_lock:
            try:
                self._sftp.close()
            except Exception:
                pass
        if self._owned_handle is not None:
            try:
                self._owned_handle.close()
            except Exception:
                pass
            self._owned_handle = None

    def is_healthy(self) -> bool:
        if self._aborted.is_set():
            return False
        try:
            chan = self._sftp.get_channel()
            transport = chan.get_transport() if chan is not None else None
            return bool(
                chan is not None
                and not chan.closed
                and transport is not None
                and transport.is_active()
            )
        except Exception:
            return False


class SftpSharedHandle(SharedTransportHandle):
    """One SSH Transport shared by multiple SFTP channels inside a Job run."""

    def __init__(
        self,
        transport: paramiko.Transport,
        sock: socket.socket,
        *,
        read_timeout: float,
        route_decision: RouteDecision | None = None,
    ) -> None:
        self._transport = transport
        self._sock = sock
        self._read_timeout = float(read_timeout)
        self.route_decision = route_decision
        self._aborted = threading.Event()
        self._lock = threading.Lock()
        self._closed = False

    def open_session(self, ctx: TransportConnectContext) -> RemoteSession:
        if self._aborted.is_set() or not self._transport.is_active():
            raise RemoteConnectionError("Shared SFTP transport is not active")
        sftp = _SftpClient.from_transport(self._transport)
        if sftp is None:
            raise RemoteConnectionError("Failed to open SFTP subsystem channel")
        return SftpSession(sftp, read_timeout=self._read_timeout, shared_handle=self)

    @property
    def is_active(self) -> bool:
        if self._aborted.is_set() or self._closed:
            return False
        try:
            return bool(self._transport.is_active())
        except Exception:
            return False

    def force_abort(self) -> None:
        self._aborted.set()
        with self._lock:
            try:
                self._transport.close()
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._transport.close()
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass


class SftpTransportFactory(TransportFactory):
    capability = TransportCapability(
        protocol_id="sftp",
        display_name="SFTP",
        contract_version="1.0",
        default_port=22,
        supports_host_key_pinning=True,
        supports_channel_multiplex=True,
        supports_resume_offset=True,
        supports_private_key=True,
        secret_fields=("password", "private_key", "passphrase"),
        config_schema={
            "type": "object",
            "properties": {
                "auth_type": {
                    "type": "string",
                    "title": "认证方式",
                    "enum": ["password", "private_key"],
                    "enum_labels": {"password": "密码", "private_key": "私钥"},
                    "default": "password",
                },
                "password": {
                    "type": "string",
                    "title": "密码",
                    "secret": True,
                    "visible_when": {"auth_type": "password"},
                },
                "private_key": {
                    "type": "string",
                    "title": "私钥内容",
                    "secret": True,
                    "multiline": True,
                    "visible_when": {"auth_type": "private_key"},
                },
                "private_key_path": {
                    "type": "string",
                    "title": "私钥路径",
                    "visible_when": {"auth_type": "private_key"},
                },
                "passphrase": {
                    "type": "string",
                    "title": "私钥口令",
                    "secret": True,
                    "visible_when": {"auth_type": "private_key"},
                },
            },
            "required": ["auth_type"],
        },
    )

    def verify_host_key(
        self,
        conn_row: Mapping[str, Any],
        presented_key_type: str,
        presented_key_base64: str,
        presented_fingerprint: str,
    ) -> DiscoveredHostKey:
        pinned_b64 = conn_row.get("host_key_base64")
        if pinned_b64:
            if (
                presented_key_type != conn_row.get("host_key_type")
                or presented_key_base64 != pinned_b64
            ):
                raise HostKeyVerificationError(
                    f"SFTP HOST KEY VERIFICATION FAILED for {conn_row.get('host')}:{conn_row.get('port')}: "
                    f"server presented {presented_key_type} ({presented_fingerprint}) which does not match "
                    f"pinned {conn_row.get('host_key_type')} ({conn_row.get('host_key_fingerprint')}); "
                    "credentials were not sent. Reset the host key if this change is expected."
                )
            return DiscoveredHostKey(
                key_type=presented_key_type,
                key_base64=presented_key_base64,
                fingerprint=presented_fingerprint,
                newly_pinned=False,
            )
        return DiscoveredHostKey(
            key_type=presented_key_type,
            key_base64=presented_key_base64,
            fingerprint=presented_fingerprint,
            newly_pinned=True,
        )

    def open_shared_handle(self, ctx: TransportConnectContext) -> SftpSharedHandle:
        conn = ctx.conn_row
        host = str(conn["host"])
        port = int(conn["port"])
        timeout = float(ctx.timeout_seconds)
        policy: ConnectionProxyPolicy = conn.get("proxy_policy") or "auto"

        try:
            sock, decision = open_routed_socket(
                host,
                port,
                timeout=timeout,
                proxy_cfg=ctx.proxy_cfg,
                conn_policy=policy,
                registry=ctx.dialers,
            )
        except Exception as exc:
            raise RemoteConnectionError(f"Failed to connect to SFTP {host}:{port}: {exc}") from exc

        transport = paramiko.Transport(
            sock,
            default_window_size=_SSH_WINDOW_SIZE,
            default_max_packet_size=_SSH_MAX_PACKET_SIZE,
        )
        transport.banner_timeout = timeout
        transport.auth_timeout = timeout
        pinned_type = conn.get("host_key_type")
        if pinned_type:
            sec_opts = transport.get_security_options()
            avail = list(sec_opts.key_types)
            if pinned_type in avail:
                sec_opts.key_types = [pinned_type] + [kt for kt in avail if kt != pinned_type]

        try:
            transport.start_client(timeout=timeout)
            remote_key = transport.get_remote_server_key()
            key_type = remote_key.get_name()
            key_b64 = remote_key.get_base64()
            fp = compute_ssh_key_fingerprint(remote_key)

            verifier = ctx.host_key_verifier
            if verifier is not None:
                verifier(conn, key_type, key_b64, fp)
            else:
                discovered = self.verify_host_key(conn, key_type, key_b64, fp)
                if discovered.newly_pinned:
                    conn["host_key_type"] = discovered.key_type
                    conn["host_key_base64"] = discovered.key_base64
                    conn["host_key_fingerprint"] = discovered.fingerprint

            auth_type = transport_option(ctx, "auth_type", "password")
            if auth_type == "private_key":
                pkey = load_paramiko_pkey(
                    transport_option(ctx, "private_key"),
                    transport_option(ctx, "private_key_path"),
                    transport_option(ctx, "passphrase"),
                )
                transport.auth_publickey(str(conn.get("username") or ""), pkey)
            else:
                transport.auth_password(
                    str(conn.get("username") or ""),
                    transport_option(ctx, "password") or "",
                )

            if not transport.is_authenticated():
                raise RemoteConnectionError(
                    f"SFTP authentication failed for user '{conn.get('username')}' on {host}:{port}"
                )

            sock.settimeout(float(ctx.socket_read_timeout_seconds))
            transport.set_keepalive(20)
            return SftpSharedHandle(
                transport,
                sock,
                read_timeout=float(ctx.socket_read_timeout_seconds),
                route_decision=decision,
            )
        except HostKeyVerificationError:
            try:
                transport.close()
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                transport.close()
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
            if isinstance(exc, RemoteConnectionError):
                raise
            raise RemoteConnectionError(str(exc)) from exc

    def create_session(self, ctx: TransportConnectContext) -> RemoteSession:
        handle = self.open_shared_handle(ctx)
        try:
            session = handle.open_session(ctx)
        except Exception:
            handle.close()
            raise
        assert isinstance(session, SftpSession)
        session._owned_handle = handle
        return session
