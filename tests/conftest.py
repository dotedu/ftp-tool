"""Real local SFTP, FTP, FTPS, SOCKS5h, and HTTP CONNECT server fixtures for end-to-end tests."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import ipaddress
import os
from pathlib import Path
import posixpath
import select
import socket
import ssl
import threading
import time
from typing import Iterator

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import paramiko
from pyftpdlib.authorizers import DummyAuthorizer
from pyftpdlib.handlers import FTPHandler
from pyftpdlib.ioloop import IOLoop
from pyftpdlib.servers import ThreadedFTPServer
import pytest


class _StubSSHServer(paramiko.ServerInterface):
    def __init__(
        self,
        username: str,
        password: str,
        authorized_pubkey: paramiko.PKey | None = None,
        tracker: "LocalSFTPServer | None" = None,
    ) -> None:
        self.username = username
        self.password = password
        self.authorized_pubkey = authorized_pubkey
        self.tracker = tracker

    def check_channel_request(self, kind: str, chanid: int) -> int:
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def get_allowed_auths(self, username: str) -> str:
        return "password,publickey"

    def check_auth_password(self, username: str, password: str) -> int:
        if self.tracker is not None:
            self.tracker.record_password_auth_attempt()
        if username == self.username and password == self.password:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_auth_publickey(self, username: str, key: paramiko.PKey) -> int:
        if self.tracker is not None:
            self.tracker.record_publickey_auth_attempt()
        if (
            self.authorized_pubkey is not None
            and username == self.username
            and key.asbytes() == self.authorized_pubkey.asbytes()
        ):
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED


class _LocalFSHandle(paramiko.SFTPHandle):
    def __init__(self, flags: int, readfile=None, writefile=None, tracker=None, rel_path: str = "") -> None:
        super().__init__(flags)
        self.readfile = readfile
        self.writefile = writefile
        self.tracker = tracker
        self.rel_path = rel_path

    def read(self, offset: int, length: int) -> bytes:
        if self.tracker is not None:
            self.tracker.record_read(self.rel_path, offset)
            self.tracker.maybe_delay(self.rel_path, offset)
        self.readfile.seek(offset)
        return self.readfile.read(length)

    def close(self) -> None:
        if self.readfile is not None:
            self.readfile.close()
        if self.writefile is not None:
            self.writefile.close()
        super().close()


class _LocalSFTPServerInterface(paramiko.SFTPServerInterface):
    def __init__(
        self,
        server: paramiko.ServerInterface,
        root_dir: Path,
        tracker: "LocalSFTPServer",
    ) -> None:
        super().__init__(server)
        self.root_dir = root_dir.resolve()
        self.tracker = tracker
        self.tracker.record_sftp_session()

    def _realpath(self, sftp_path: str) -> Path:
        norm = posixpath.normpath("/" + sftp_path.replace("\\", "/")).lstrip("/")
        target = (self.root_dir / norm).resolve()
        target.relative_to(self.root_dir)
        return target

    def canonicalize(self, path: str) -> str:
        if not path or path == ".":
            return "/"
        norm = posixpath.normpath("/" + path.replace("\\", "/"))
        return norm.replace("\\", "/")

    def list_folder(self, path: str):
        norm = self.canonicalize(path)
        self.tracker.record_listed_dir(norm)
        try:
            local = self._realpath(norm)
            out = []
            for child in local.iterdir():
                st = child.stat()
                attr = paramiko.SFTPAttributes.from_stat(st)
                attr.filename = child.name
                out.append(attr)
            return out
        except FileNotFoundError:
            return paramiko.SFTP_NO_SUCH_FILE
        except OSError:
            return paramiko.SFTP_FAILURE

    def stat(self, path: str):
        try:
            local = self._realpath(path)
            return paramiko.SFTPAttributes.from_stat(local.stat())
        except FileNotFoundError:
            return paramiko.SFTP_NO_SUCH_FILE

    def lstat(self, path: str):
        return self.stat(path)

    def open(self, path: str, flags: int, attr):
        try:
            local = self._realpath(path)
            rel = local.relative_to(self.root_dir).as_posix()
            f = local.open("rb")
            return _LocalFSHandle(flags, readfile=f, tracker=self.tracker, rel_path=rel)
        except FileNotFoundError:
            return paramiko.SFTP_NO_SUCH_FILE
        except OSError:
            return paramiko.SFTP_FAILURE

    def remove(self, path: str):
        try:
            local = self._realpath(path)
            local.unlink()
            return paramiko.SFTP_OK
        except FileNotFoundError:
            return paramiko.SFTP_NO_SUCH_FILE
        except OSError:
            return paramiko.SFTP_FAILURE


class LocalSFTPServer:
    def __init__(self, root_dir: Path, tmp_dir: Path) -> None:
        self.root_dir = root_dir
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.username = "sftp_tester"
        self.password = "SuperSecretSftpPass!99"

        self.host_key = paramiko.RSAKey.generate(2048)
        self.client_key = paramiko.RSAKey.generate(2048)
        self.client_key_path = tmp_dir / "client_id_ed25519"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        self.client_key.write_private_key_file(str(self.client_key_path))

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.host = "127.0.0.1"
        self.port = self._sock.getsockname()[1]

        self._lock = threading.Lock()
        self.tcp_accept_count = 0
        self.sftp_session_count = 0
        self.password_auth_attempts = 0
        self.publickey_auth_attempts = 0
        self.listed_dirs: list[str] = []
        self.read_offsets: list[tuple[str, int]] = []
        self._stall_path: str | None = None
        self._stall_offset_gt = 0
        self._stall_seconds = 0.0
        self._stall_done = False
        self._chunk_delay_seconds = 0.0
        self._running = True
        self._transports: list[paramiko.Transport] = []
        self._accept_thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._accept_thread.start()

    def reset_counters(self) -> None:
        with self._lock:
            self.tcp_accept_count = 0
            self.sftp_session_count = 0
            self.password_auth_attempts = 0
            self.publickey_auth_attempts = 0
            self.listed_dirs.clear()
            self.read_offsets.clear()

    def configure_stall(self, rel_path: str, *, offset_gt: int, seconds: float) -> None:
        with self._lock:
            self._stall_path = rel_path.lstrip("/")
            self._stall_offset_gt = offset_gt
            self._stall_seconds = seconds
            self._stall_done = False

    def configure_chunk_delay(self, seconds: float) -> None:
        with self._lock:
            self._chunk_delay_seconds = seconds

    def record_sftp_session(self) -> None:
        with self._lock:
            self.sftp_session_count += 1

    def record_listed_dir(self, path: str) -> None:
        with self._lock:
            self.listed_dirs.append(path)

    def record_password_auth_attempt(self) -> None:
        with self._lock:
            self.password_auth_attempts += 1

    def record_publickey_auth_attempt(self) -> None:
        with self._lock:
            self.publickey_auth_attempts += 1

    def record_read(self, rel_path: str, offset: int) -> None:
        with self._lock:
            self.read_offsets.append((rel_path, offset))

    def maybe_delay(self, rel_path: str, offset: int) -> None:
        with self._lock:
            delay = self._chunk_delay_seconds
            stall = (
                self._stall_path == rel_path
                and offset > self._stall_offset_gt
                and not self._stall_done
            )
            if stall:
                self._stall_done = True
                stall_seconds = self._stall_seconds
            else:
                stall_seconds = 0.0
        if delay:
            time.sleep(delay)
        if stall_seconds:
            time.sleep(stall_seconds)

    def _handle_client(self, client_sock: socket.socket) -> None:
        transport = paramiko.Transport(client_sock)
        transport.add_server_key(self.host_key)
        transport.set_subsystem_handler(
            "sftp",
            paramiko.SFTPServer,
            sftp_si=_LocalSFTPServerInterface,
            root_dir=self.root_dir,
            tracker=self,
        )
        server = _StubSSHServer(self.username, self.password, self.client_key, tracker=self)
        try:
            transport.start_server(server=server)
            with self._lock:
                self._transports.append(transport)
            while transport.is_active() and self._running:
                chan = transport.accept(timeout=0.5)
                if chan is None:
                    continue
        except Exception:
            pass

    def _serve_loop(self) -> None:
        self._sock.settimeout(0.5)
        while self._running:
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self.tcp_accept_count += 1
            t = threading.Thread(target=self._handle_client, args=(client,), daemon=True)
            t.start()

    def write_remote_file(self, rel_path: str, content: bytes, mtime: float | None = None) -> Path:
        p = self.root_dir / rel_path.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def stop(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except Exception:
            pass
        with self._lock:
            transports = list(self._transports)
        for tr in transports:
            try:
                tr.close()
            except Exception:
                pass


@pytest.fixture
def sftp_server(tmp_path: Path) -> Iterator[LocalSFTPServer]:
    srv = LocalSFTPServer(tmp_path / "sftp_root", tmp_path / "ssh_meta")
    try:
        yield srv
    finally:
        srv.stop()


class _IsolatedThreadedFTPServer(ThreadedFTPServer):
    """ThreadedFTPServer with per-instance shutdown flag and lock.

    pyftpdlib defines _exit and _lock on the ThreadedFTPServer class, so a
    shutdown of one instance (including the delayed second close_all() run by
    serve_forever's thread) sets the shared Event and kills worker threads of
    every other instance in the process. Shadowing both as instance attributes
    keeps each server's lifecycle independent.
    """

    def __init__(self, address_or_socket, handler, ioloop=None, backlog=100):
        self._exit = threading.Event()
        self._lock = threading.Lock()
        super().__init__(address_or_socket, handler, ioloop=ioloop, backlog=backlog)


class LocalFTPServer:
    def __init__(self, root_dir: Path, *, masquerade_address: str | None = None) -> None:
        self.root_dir = root_dir
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.username = "ftp_tester"
        self.password = "FtpSecretPass#88"

        authorizer = DummyAuthorizer()
        authorizer.add_user(self.username, self.password, str(self.root_dir), perm="elradfmwMT")

        class QuietHandler(FTPHandler):
            pass

        QuietHandler.authorizer = authorizer
        QuietHandler.passive_ports = range(50000, 50200)
        if masquerade_address:
            QuietHandler.masquerade_address = masquerade_address
        QuietHandler.encoding = "utf-8"

        self._server = _IsolatedThreadedFTPServer(
            ("127.0.0.1", 0), QuietHandler, ioloop=IOLoop.factory()
        )
        self.host = "127.0.0.1"
        self.port = self._server.address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"timeout": 0.1, "blocking": True, "handle_exit": False},
            daemon=True,
        )
        self._thread.start()

    def write_remote_file(self, rel_path: str, content: bytes, mtime: float | None = None) -> Path:
        p = self.root_dir / rel_path.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def stop(self) -> None:
        self._server.close_all()
        self._thread.join(timeout=5)


@pytest.fixture
def ftp_server(tmp_path: Path) -> Iterator[LocalFTPServer]:
    srv = LocalFTPServer(tmp_path / "ftp_root")
    try:
        yield srv
    finally:
        srv.stop()


def _generate_self_signed_cert(tmp_dir: Path) -> tuple[Path, Path]:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "CN"),
            x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
        ]
    )
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_dir / "ftps_cert.pem"
    key_path = tmp_dir / "ftps_key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class LocalTlsFTPServer:
    """Minimal explicit-TLS FTP server (AUTH TLS + PROT P) with TLS session reuse tracking."""

    def __init__(self, root_dir: Path, tmp_dir: Path) -> None:
        self.root_dir = root_dir
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.username = "ftps_tester"
        self.password = "FtpsSecretPass#77"
        self.cert_path, self.key_path = _generate_self_signed_cert(tmp_dir)

        self._ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ssl_ctx.load_cert_chain(str(self.cert_path), str(self.key_path))
        self._ssl_ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        self._ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self._ssl_ctx.num_tickets = 0

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.host = "127.0.0.1"
        self.port = self._sock.getsockname()[1]
        self._running = True
        self._lock = threading.Lock()
        self.tcp_accept_count = 0
        self.data_session_reused: bool | None = None
        self._accept_thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._accept_thread.start()

    def write_remote_file(self, rel_path: str, content: bytes, mtime: float | None = None) -> Path:
        p = self.root_dir / rel_path.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def stop(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except Exception:
            pass

    def _serve_loop(self) -> None:
        self._sock.settimeout(0.5)
        while self._running:
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self.tcp_accept_count += 1
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _resolve(self, path: str) -> Path:
        norm = posixpath.normpath("/" + path.replace("\\", "/")).lstrip("/")
        target = (self.root_dir / norm).resolve()
        target.relative_to(self.root_dir.resolve())
        return target

    def _handle_client(self, raw_sock: socket.socket) -> None:
        sock: socket.socket = raw_sock
        buf = bytearray()
        authed = False
        prot_p = False
        rest_offset = 0
        pasv_listener: socket.socket | None = None

        def send(line: str) -> None:
            sock.sendall((line + "\r\n").encode("utf-8"))

        def read_line() -> bytes | None:
            nonlocal buf
            while True:
                idx = buf.find(b"\n")
                if idx >= 0:
                    line = bytes(buf[: idx + 1])
                    del buf[: idx + 1]
                    return line
                try:
                    data = sock.recv(4096)
                except Exception:
                    return None
                if not data:
                    return None
                buf.extend(data)

        def open_pasv() -> int:
            nonlocal pasv_listener
            if pasv_listener is not None:
                try:
                    pasv_listener.close()
                except Exception:
                    pass
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(10.0)
            pasv_listener = listener
            return listener.getsockname()[1]

        def accept_data() -> socket.socket:
            nonlocal pasv_listener
            assert pasv_listener is not None
            conn, _ = pasv_listener.accept()
            pasv_listener.close()
            pasv_listener = None
            if prot_p:
                conn = self._ssl_ctx.wrap_socket(conn, server_side=True)
                with self._lock:
                    self.data_session_reused = bool(conn.session_reused)
            return conn

        def close_data(data: socket.socket) -> None:
            try:
                if isinstance(data, ssl.SSLSocket):
                    data.unwrap()
            except Exception:
                pass
            try:
                data.close()
            except Exception:
                pass

        try:
            send("220 FTPS test server ready")
            while True:
                raw_line = read_line()
                if raw_line is None:
                    break
                try:
                    line = raw_line.decode("utf-8").rstrip("\r\n")
                except UnicodeDecodeError:
                    line = raw_line.decode("latin-1").rstrip("\r\n")
                if not line:
                    continue
                parts = line.split(" ", 1)
                cmd = parts[0].upper()
                arg = parts[1] if len(parts) > 1 else ""

                if cmd == "AUTH" and arg.upper() in ("TLS", "SSL"):
                    send("234 Proceed with negotiation")
                    sock = self._ssl_ctx.wrap_socket(sock, server_side=True)
                    buf = bytearray()
                elif cmd == "USER":
                    send("331 Password required")
                elif cmd == "PASS":
                    if arg == self.password:
                        authed = True
                        send("230 Logged in")
                    else:
                        send("530 Login incorrect")
                elif cmd == "PBSZ":
                    send("200 PBSZ=0")
                elif cmd == "PROT":
                    prot_p = arg.upper() == "P"
                    send("200 PROT set")
                elif cmd == "TYPE":
                    send("200 Type set")
                elif cmd == "NOOP":
                    send("200 NOOP ok")
                elif cmd == "OPTS":
                    send("200 OPTS ok")
                elif cmd == "SYST":
                    send("215 UNIX Type: L8")
                elif cmd == "FEAT":
                    sock.sendall(
                        b"211-Features:\r\n MLSD\r\n SIZE\r\n MDTM\r\n REST STREAM\r\n UTF8\r\n EPSV\r\n211 End\r\n"
                    )
                elif cmd == "PASV":
                    port = open_pasv()
                    p1, p2 = divmod(port, 256)
                    send(f"227 Entering Passive Mode (127,0,0,1,{p1},{p2})")
                elif cmd == "EPSV":
                    port = open_pasv()
                    send(f"229 Entering Extended Passive Mode (|||{port}|)")
                elif cmd == "REST":
                    rest_offset = int(arg.strip() or "0")
                    send(f"350 Restarting at {rest_offset}")
                elif cmd == "SIZE":
                    try:
                        send(f"213 {self._resolve(arg).stat().st_size}")
                    except Exception:
                        send("550 Not found")
                elif cmd == "MDTM":
                    try:
                        st = self._resolve(arg).stat()
                        dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                        send(f"213 {dt.strftime('%Y%m%d%H%M%S')}")
                    except Exception:
                        send("550 Not found")
                elif cmd == "MLSD":
                    send("150 Opening data connection")
                    data = accept_data()
                    try:
                        base = self._resolve(arg or "/")
                        for child in sorted(base.iterdir()):
                            st = child.stat()
                            dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                            ftype = "dir" if child.is_dir() else "file"
                            line_out = (
                                f"type={ftype};size={st.st_size};"
                                f"modify={dt.strftime('%Y%m%d%H%M%S')}; {child.name}\r\n"
                            )
                            data.sendall(line_out.encode("utf-8"))
                    finally:
                        close_data(data)
                    send("226 Transfer complete")
                elif cmd == "RETR":
                    if not authed:
                        send("530 Not logged in")
                        continue
                    try:
                        target = self._resolve(arg)
                        content = target.read_bytes()[rest_offset:]
                    except Exception:
                        send("550 Not found")
                        continue
                    rest_offset = 0
                    send("150 Opening data connection")
                    data = accept_data()
                    try:
                        data.sendall(content)
                    finally:
                        close_data(data)
                    send("226 Transfer complete")
                elif cmd == "DELE":
                    try:
                        self._resolve(arg).unlink()
                        send("250 Deleted")
                    except Exception:
                        send("550 Cannot delete")
                elif cmd == "CWD":
                    send("250 CWD ok")
                elif cmd == "QUIT":
                    send("221 Bye")
                    break
                else:
                    send("502 Command not implemented")
        except Exception:
            pass
        finally:
            if pasv_listener is not None:
                try:
                    pasv_listener.close()
                except Exception:
                    pass
            try:
                sock.close()
            except Exception:
                pass


@pytest.fixture
def ftps_server(tmp_path: Path) -> Iterator[LocalTlsFTPServer]:
    srv = LocalTlsFTPServer(tmp_path / "ftps_root", tmp_path / "ftps_meta")
    try:
        yield srv
    finally:
        srv.stop()


def _relay(a: socket.socket, b: socket.socket) -> None:
    sockets = [a, b]
    try:
        while True:
            readable, _, _ = select.select(sockets, [], [], 5.0)
            if not readable:
                continue
            for s in readable:
                data = s.recv(65536)
                if not data:
                    return
                other = b if s is a else a
                other.sendall(data)
    except Exception:
        pass
    finally:
        for s in sockets:
            try:
                s.close()
            except Exception:
                pass


class LocalSocks5Proxy:
    def __init__(self, *, host_map: dict[str, str] | None = None, require_auth: tuple[str, str] | None = None) -> None:
        self.host_map = {k.lower(): v for k, v in (host_map or {}).items()}
        self.require_auth = require_auth
        self.seen_hosts: list[str] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(32)
        self.host = "127.0.0.1"
        self.port = self._sock.getsockname()[1]
        self._running = True
        threading.Thread(target=self._serve_loop, daemon=True).start()

    def stop(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except Exception:
            pass

    def _serve_loop(self) -> None:
        self._sock.settimeout(0.5)
        while self._running:
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _recv_exact(self, sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("closed")
            buf.extend(chunk)
        return bytes(buf)

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            ver, nmethods = self._recv_exact(client, 2)
            methods = self._recv_exact(client, nmethods)
            if self.require_auth is not None:
                if 0x02 not in methods:
                    client.sendall(b"\x05\xff")
                    return
                client.sendall(b"\x05\x02")
                _auth_ver, ulen = self._recv_exact(client, 2)
                user = self._recv_exact(client, ulen).decode("utf-8")
                plen = self._recv_exact(client, 1)[0]
                pw = self._recv_exact(client, plen).decode("utf-8")
                if (user, pw) != self.require_auth:
                    client.sendall(b"\x01\x01")
                    return
                client.sendall(b"\x01\x00")
            else:
                client.sendall(b"\x05\x00")

            _ver, _cmd, _rsv, atyp = self._recv_exact(client, 4)
            if atyp == 0x01:
                host = socket.inet_ntoa(self._recv_exact(client, 4))
            elif atyp == 0x04:
                host = socket.inet_ntop(socket.AF_INET6, self._recv_exact(client, 16))
            elif atyp == 0x03:
                dlen = self._recv_exact(client, 1)[0]
                host = self._recv_exact(client, dlen).decode("utf-8")
            else:
                client.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            port = int.from_bytes(self._recv_exact(client, 2), "big")
            self.seen_hosts.append(host)
            target_host = self.host_map.get(host.lower(), host)
            upstream = socket.create_connection((target_host, port), timeout=5.0)
            client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            _relay(client, upstream)
        except Exception:
            try:
                client.close()
            except Exception:
                pass
            if upstream is not None:
                try:
                    upstream.close()
                except Exception:
                    pass


class LocalHttpConnectProxy:
    def __init__(self, *, host_map: dict[str, str] | None = None, require_auth: tuple[str, str] | None = None) -> None:
        self.host_map = {k.lower(): v for k, v in (host_map or {}).items()}
        self.require_auth = require_auth
        self.seen_authorities: list[str] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(32)
        self.host = "127.0.0.1"
        self.port = self._sock.getsockname()[1]
        self._running = True
        threading.Thread(target=self._serve_loop, daemon=True).start()

    def stop(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except Exception:
            pass

    def _serve_loop(self) -> None:
        self._sock.settimeout(0.5)
        while self._running:
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            buf = bytearray()
            while not buf.endswith(b"\r\n\r\n"):
                chunk = client.recv(1)
                if not chunk:
                    return
                buf.extend(chunk)
                if len(buf) > 16384:
                    return
            header_text = buf.decode("iso-8859-1")
            lines = header_text.split("\r\n")
            request_line = lines[0]
            parts = request_line.split(" ")
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return
            authority = parts[1]
            self.seen_authorities.append(authority)
            if self.require_auth is not None:
                expected = "Basic " + base64.b64encode(
                    f"{self.require_auth[0]}:{self.require_auth[1]}".encode("utf-8")
                ).decode("ascii")
                auth_line = ""
                for ln in lines[1:]:
                    if ln.lower().startswith("proxy-authorization:"):
                        auth_line = ln.split(":", 1)[1].strip()
                if auth_line != expected:
                    client.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                    return
            host, _, port_s = authority.rpartition(":")
            host = host.strip("[]")
            port = int(port_s)
            target_host = self.host_map.get(host.lower(), host)
            upstream = socket.create_connection((target_host, port), timeout=5.0)
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            _relay(client, upstream)
        except Exception:
            try:
                client.close()
            except Exception:
                pass
            if upstream is not None:
                try:
                    upstream.close()
                except Exception:
                    pass


@pytest.fixture
def socks5_proxy_factory():
    created: list[LocalSocks5Proxy] = []

    def _make(**kwargs) -> LocalSocks5Proxy:
        proxy = LocalSocks5Proxy(**kwargs)
        created.append(proxy)
        return proxy

    try:
        yield _make
    finally:
        for p in created:
            p.stop()


@pytest.fixture
def http_proxy_factory():
    created: list[LocalHttpConnectProxy] = []

    def _make(**kwargs) -> LocalHttpConnectProxy:
        proxy = LocalHttpConnectProxy(**kwargs)
        created.append(proxy)
        return proxy

    try:
        yield _make
    finally:
        for p in created:
            p.stop()


class StubHTTP:
    def __init__(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                outer.requests.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": raw,
                    }
                )
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = "127.0.0.1"
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def url(self, path: str = "/") -> str:
        return f"http://{self.host}:{self.port}{path}"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def http_stub():
    s = StubHTTP()
    try:
        yield s
    finally:
        s.stop()
