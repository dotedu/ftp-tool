"""Plain FTP transport: routed control + passive data sockets, PASV private-IP fallback, REST resume, abortable reads."""

from __future__ import annotations

from datetime import datetime, timezone
import ftplib
import ipaddress
import logging
import posixpath
import re
import socket
import threading
import time
from typing import Any, BinaryIO

from ..dialers.router import RouteDecision, open_routed_socket
from .base import (
    RemoteConnectionError,
    RemoteEntry,
    RemoteSession,
    TransportCapability,
    TransportConnectContext,
    TransportFactory,
    TransferCancelledError,
    transport_option,
)

logger = logging.getLogger("fileflow.transport.ftp")

_FTP_UNIX_LINE_RE = re.compile(
    r"^(?P<perm>[d\-l][rwxstST\-]{9})\s+\d+\s+\S+\s+\S+\s+(?P<size>\d+)\s+"
    r"(?P<date>[A-Za-z]{3}\s+\d+\s+(?:\d{2}:\d{2}|\d{4}))\s+(?P<name>.+)$"
)


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.strip().strip("[]"))
    except ValueError:
        return None


def _is_private_or_unroutable(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
    )


class RoutedFTPMixin:
    """Routes both control and passive data channels through the shared DialerRegistry."""

    _ff_dialers: Any
    _ff_proxy_cfg: Any
    _ff_conn_policy: Any
    _ff_route_decision: RouteDecision | None = None
    _ff_read_timeout: float = 15.0

    def connect(self, host: str = "", port: int = 0, timeout: float | None = None, source_address=None):  # type: ignore[override]
        if host != "":
            self.host = host  # type: ignore[attr-defined]
        if port > 0:
            self.port = port  # type: ignore[attr-defined]
        if timeout is not None:
            self.timeout = timeout  # type: ignore[attr-defined]
        sock, decision = open_routed_socket(
            self.host,  # type: ignore[attr-defined]
            int(self.port),  # type: ignore[attr-defined]
            timeout=float(self.timeout or 30),  # type: ignore[attr-defined]
            proxy_cfg=self._ff_proxy_cfg,
            conn_policy=self._ff_conn_policy,
            registry=self._ff_dialers,
        )
        self._ff_route_decision = decision
        self.sock = sock  # type: ignore[attr-defined]
        self.af = sock.family  # type: ignore[attr-defined]
        self.file = sock.makefile("r", encoding=self.encoding)  # type: ignore[attr-defined]
        self.welcome = self.getresp()  # type: ignore[attr-defined]
        return self.welcome  # type: ignore[attr-defined]

    def _ff_resolve_pasv_host(self, raw_host: str) -> str:
        raw_ip = _parse_ip(raw_host)
        if raw_ip is None:
            return raw_host
        control_host = str(self.host)  # type: ignore[attr-defined]
        control_ip = _parse_ip(control_host)
        if raw_ip.is_unspecified:
            return control_host
        if _is_private_or_unroutable(raw_ip):
            # Private/unroutable PASV address from a server reached via public host or domain:
            # fall back to the control connection target host.
            if control_ip is None or not _is_private_or_unroutable(control_ip):
                return control_host
        return raw_host

    def makepasv(self):  # type: ignore[override]
        if self.af == socket.AF_INET:  # type: ignore[attr-defined]
            raw_host, port = ftplib.parse227(self.sendcmd("PASV"))  # type: ignore[attr-defined]
            return self._ff_resolve_pasv_host(raw_host), port
        host, port = ftplib.parse229(  # type: ignore[attr-defined]
            self.sendcmd("EPSV"), self.sock.getpeername()  # type: ignore[attr-defined]
        )
        return host, port

    def _ff_open_data_socket(self, host: str, port: int) -> socket.socket:
        action = self._ff_route_decision.action if self._ff_route_decision else "DIRECT"
        data_policy = "proxy" if action == "PROXY" else "direct"
        conn, _ = open_routed_socket(
            host,
            int(port),
            timeout=float(self.timeout or 60),  # type: ignore[attr-defined]
            proxy_cfg=self._ff_proxy_cfg,
            conn_policy=data_policy,
            registry=self._ff_dialers,
        )
        return conn

    def ntransfercmd(self, cmd: str, rest: int | None = None):  # type: ignore[override]
        if not self.passiveserver:  # type: ignore[attr-defined]
            return super().ntransfercmd(cmd, rest)  # type: ignore[misc]

        size = None
        host, port = self.makepasv()
        conn = self._ff_open_data_socket(host, port)
        try:
            if rest is not None:
                self.sendcmd(f"REST {rest}")  # type: ignore[attr-defined]
            resp = self.sendcmd(cmd)  # type: ignore[attr-defined]
            if resp[0] == "2":
                resp = self.getresp()  # type: ignore[attr-defined]
            if resp[0] != "1":
                raise ftplib.error_reply(resp)
        except Exception:
            conn.close()
            raise

        if resp[:3] == "150":
            size = ftplib.parse150(resp)
        return conn, size


class RoutedFTP(RoutedFTPMixin, ftplib.FTP):
    def __init__(
        self,
        *,
        encoding: str = "utf-8",
        dialers: Any,
        proxy_cfg: Any,
        conn_policy: str = "auto",
        read_timeout: float = 15.0,
    ) -> None:
        self._ff_dialers = dialers
        self._ff_proxy_cfg = proxy_cfg
        self._ff_conn_policy = conn_policy
        self._ff_read_timeout = read_timeout
        super().__init__(encoding=encoding)


class _FtpReader:
    def __init__(self, session: "FtpSession", conn: socket.socket) -> None:
        self._session = session
        self._conn = conn
        self._eof = False
        self._closed = False
        self._has_error = False

    def __enter__(self) -> "_FtpReader":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is not None:
            self._has_error = True
        self.close()

    def read(self, n: int) -> bytes:
        if self._closed:
            return b""
        try:
            data = self._conn.recv(n)
        except socket.timeout as exc:
            self._has_error = True
            raise TimeoutError("FTP data socket read timed out") from exc
        except OSError as exc:
            self._has_error = True
            if self._session.is_aborted():
                raise TransferCancelledError("FTP transfer aborted") from exc
            raise RemoteConnectionError(f"FTP data read failed: {exc}") from exc
        if not data:
            self._eof = True
        return data

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._session._untrack_data_socket(self._conn)
        try:
            self._conn.close()
        except Exception:
            pass
        if self._eof and not self._has_error and not self._session.is_aborted():
            try:
                self._session._finalize_transfer()
            except Exception:
                pass


class FtpSession(RemoteSession):
    def __init__(
        self,
        ftp: ftplib.FTP,
        *,
        protocol: str,
        read_timeout: float,
    ) -> None:
        self._ftp = ftp
        self._protocol = protocol
        self._read_timeout = float(read_timeout)
        self._mlsd_supported: bool | None = None
        self._data_lock = threading.Lock()
        self._active_data_sockets: set[socket.socket] = set()
        self._aborted = threading.Event()
        self._closed = threading.Event()
        try:
            if self._ftp.sock is not None:
                self._ftp.sock.settimeout(self._read_timeout)
        except Exception:
            pass

    def _track_data_socket(self, conn: socket.socket) -> None:
        with self._data_lock:
            self._active_data_sockets.add(conn)

    def _untrack_data_socket(self, conn: socket.socket) -> None:
        with self._data_lock:
            self._active_data_sockets.discard(conn)

    def _finalize_transfer(self) -> None:
        self._ftp.voidresp()

    def _parse_mdtm(self, val: str) -> int:
        clean = val.strip().split(".")[0]
        dt = datetime.strptime(clean[:14], "%Y%m%d%H%M%S")
        return int(dt.replace(tzinfo=timezone.utc).timestamp())

    def list_dir(self, remote_dir: str) -> list[RemoteEntry]:
        logger.debug("%s LIST %s", self._protocol.upper(), remote_dir)
        entries: list[RemoteEntry] = []
        if self._mlsd_supported is not False:
            try:
                mlsd_items = list(self._ftp.mlsd(remote_dir))
                self._mlsd_supported = True
                for name, facts in mlsd_items:
                    if name in (".", ".."):
                        continue
                    ftype = (facts.get("type") or "").lower()
                    if ftype in ("cdir", "pdir"):
                        continue
                    is_dir = ftype == "dir"
                    size = int(facts.get("size") or 0)
                    mtime = 0
                    if facts.get("modify"):
                        try:
                            mtime = self._parse_mdtm(facts["modify"])
                        except ValueError:
                            mtime = 0
                    entries.append(
                        RemoteEntry(
                            name=name,
                            full_path=posixpath.join(remote_dir, name),
                            is_dir=is_dir,
                            size=size,
                            mtime=mtime,
                        )
                    )
                entries.sort(key=lambda e: (not e.is_dir, e.name))
                return entries
            except ftplib.error_perm as exc:
                if str(exc).startswith(("500", "501", "502")):
                    self._mlsd_supported = False
                else:
                    raise

        lines: list[str] = []
        self._ftp.cwd(remote_dir)
        self._ftp.retrlines("LIST", lines.append)
        for line in lines:
            m = _FTP_UNIX_LINE_RE.match(line.strip())
            if not m:
                continue
            name = m.group("name").strip()
            if name in (".", ".."):
                continue
            if " -> " in name and m.group("perm").startswith("l"):
                name = name.split(" -> ", 1)[0]
            is_dir = m.group("perm").startswith("d")
            size = int(m.group("size"))
            full_path = posixpath.join(remote_dir, name)
            mtime = 0
            if not is_dir:
                try:
                    resp = self._ftp.voidcmd(f"MDTM {full_path}")
                    if resp.startswith("213 "):
                        mtime = self._parse_mdtm(resp[4:])
                except Exception:
                    mtime = int(time.time())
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
        self._ftp.voidcmd("TYPE I")
        size = 0
        resp = self._ftp.sendcmd(f"SIZE {remote_path}")
        if resp.startswith("213 "):
            size = int(resp[4:].strip())
        mtime = 0
        try:
            mresp = self._ftp.sendcmd(f"MDTM {remote_path}")
            if mresp.startswith("213 "):
                mtime = self._parse_mdtm(mresp[4:])
        except Exception:
            mtime = 0
        return RemoteEntry(
            name=posixpath.basename(remote_path.rstrip("/")),
            full_path=remote_path,
            is_dir=False,
            size=size,
            mtime=mtime,
        )

    def open_reader(
        self,
        remote_path: str,
        offset: int = 0,
        file_size: int | None = None,
    ) -> _FtpReader:
        if self._aborted.is_set():
            raise TransferCancelledError("FTP session aborted")
        self._ftp.voidcmd("TYPE I")
        logger.debug("%s RETR %s (rest=%d)", self._protocol.upper(), remote_path, offset)
        conn, _size = self._ftp.ntransfercmd(
            f"RETR {remote_path}", rest=offset if offset > 0 else None
        )
        conn.settimeout(self._read_timeout)
        self._track_data_socket(conn)
        return _FtpReader(self, conn)

    def delete_file(self, remote_path: str) -> None:
        logger.debug("%s DELE %s", self._protocol.upper(), remote_path)
        self._ftp.delete(remote_path)

    def pwd(self) -> str:
        return self._ftp.pwd()

    def is_aborted(self) -> bool:
        return self._aborted.is_set()

    def is_healthy(self) -> bool:
        if self._aborted.is_set() or self._closed.is_set():
            return False
        try:
            self._ftp.voidcmd("NOOP")
            return True
        except Exception:
            return False

    def force_abort(self) -> None:
        self._aborted.set()
        with self._data_lock:
            socks = list(self._active_data_sockets)
            self._active_data_sockets.clear()
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        self._force_close_control()

    def _force_close_control(self) -> None:
        sock = getattr(self._ftp, "sock", None)
        try:
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                sock.close()
        except Exception:
            pass
        try:
            self._ftp.close()
        except Exception:
            pass

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        with self._data_lock:
            socks = list(self._active_data_sockets)
            self._active_data_sockets.clear()
        for sock in socks:
            try:
                sock.close()
            except Exception:
                pass
        if self._aborted.is_set():
            self._force_close_control()
            return
        try:
            self._ftp.quit()
        except Exception:
            self._force_close_control()


class FtpTransportFactory(TransportFactory):
    capability = TransportCapability(
        protocol_id="ftp",
        display_name="FTP",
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

        ftp = RoutedFTP(
            encoding=encoding,
            dialers=ctx.dialers,
            proxy_cfg=ctx.proxy_cfg,
            conn_policy=policy,
            read_timeout=float(ctx.socket_read_timeout_seconds),
        )
        try:
            ftp.connect(host=host, port=port, timeout=timeout)
            ftp.login(user=username, passwd=password)
        except Exception as exc:
            try:
                ftp.close()
            except Exception:
                pass
            if isinstance(exc, RemoteConnectionError):
                raise
            raise RemoteConnectionError(f"FTP connection failed for {host}:{port}: {exc}") from exc

        effective_passive = True if (
            ftp._ff_route_decision and ftp._ff_route_decision.action == "PROXY"
        ) else passive
        ftp.set_pasv(effective_passive)
        return FtpSession(ftp, protocol="ftp", read_timeout=float(ctx.socket_read_timeout_seconds))
