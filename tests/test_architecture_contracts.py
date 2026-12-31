"""Architecture contract gates: registry contracts, capability consistency, plugin wire tests, and AST dependency checks."""

from __future__ import annotations

import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import httpx
import pytest

from backend.bootstrap import build_registries
from backend.contracts import (
    LOG_LEVEL_CATALOG,
    MASKED_SECRET,
    NOTIFICATION_EVENT_CATALOG,
    PROXY_POLICY_CATALOG,
    ROUTE_ACTION_CATALOG,
    TIME_FILTER_MODE_CATALOG,
    NotificationEventType,
    RegistryError,
    catalog_as_list,
)
from backend.dialers.base import (
    DialerCapability,
    DialerRegistry,
    RegistryError as DialerRegistryError,
)
from backend.dialers.http_connect import HttpConnectDialer
from backend.dialers.socks5 import Socks5hDialer
from backend.models import NetworkProxyConfig
from backend.notifiers.base import (
    NotificationEvent,
    NotifierCapability,
    NotifierRegistry,
    RegistryError as NotifierRegistryError,
)
from backend.notifiers.bark import BarkNotifier
from backend.notifiers.dingtalk import (
    DingtalkNotifier,
    compute_dingtalk_signature,
)
from backend.notifiers.feishu import FeishuNotifier, compute_feishu_signature
from backend.notifiers.generic_webhook import (
    GenericWebhookNotifier,
    compute_webhook_signature,
)
from backend.notifiers.http import NotifierHttpClient
from backend.notifiers.pushplus import PushplusNotifier
from backend.notifiers.wecom import WecomNotifier
from backend.settings import Settings
from backend.main import create_app
from backend.transports.base import (
    GlobalConnectionLimiter,
    HostKeyPinningTransport,
    MultiplexableTransport,
    RemoteEntry,
    RemoteSession,
    SharedJobConnectionContext,
    SharedTransportHandle,
    TransportCapability,
    TransportConnectContext,
    TransportFactory,
    TransportRegistry,
    RegistryError as TransportRegistryError,
)


# ---------------- Local echo and HTTP stub helpers ----------------


class _EchoServer:
    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.host = "127.0.0.1"
        self.port = self._sock.getsockname()[1]
        self._running = True
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        self._sock.settimeout(0.5)
        while self._running:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.sendall(b"BANNER:")
            data = conn.recv(1024)
            conn.sendall(data)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def stop(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except Exception:
            pass


class _StubHTTP:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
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

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = "127.0.0.1"
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def url(self, path: str = "/") -> str:
        return f"http://{self.host}:{self.port}{path}"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def echo_server():
    s = _EchoServer()
    try:
        yield s
    finally:
        s.stop()


@pytest.fixture
def http_stub():
    s = _StubHTTP()
    try:
        yield s
    finally:
        s.stop()


def _read_banner_and_echo(sock: socket.socket) -> bytes:
    sock.settimeout(3.0)
    first = sock.recv(64)
    assert first == b"BANNER:"
    sock.sendall(b"ping")
    return sock.recv(64)


# ---------------- Registry contracts ----------------


def test_registries_are_fail_fast_for_duplicates_and_missing() -> None:
    reg = build_registries()
    with pytest.raises(DialerRegistryError):
        reg.dialers.register(HttpConnectDialer())
    with pytest.raises(DialerRegistryError):
        reg.dialers.get("no-such-scheme")
    with pytest.raises(TransportRegistryError):
        reg.transports.get("no-such-protocol")
    with pytest.raises(NotifierRegistryError):
        reg.notifiers.register(WecomNotifier())
    with pytest.raises(NotifierRegistryError):
        reg.notifiers.get("no-such-channel")

    # Duplicate transport/notifier registration via fresh registries
    t = TransportRegistry()
    from backend.transports.ftp import FtpTransportFactory

    t.register(FtpTransportFactory())
    with pytest.raises(TransportRegistryError):
        t.register(FtpTransportFactory())
    n = NotifierRegistry()
    n.register(BarkNotifier())
    with pytest.raises(NotifierRegistryError):
        n.register(BarkNotifier())

    assert RegistryError is DialerRegistryError is TransportRegistryError is NotifierRegistryError

    for empty in (DialerRegistry(), TransportRegistry(), NotifierRegistry()):
        with pytest.raises(RegistryError):
            empty.get("missing")
        assert empty.ids() == []
        assert empty.capabilities() == []
        assert empty.has("missing") is False
        with pytest.raises(RegistryError):
            empty.secret_fields_for("missing")

    reg.dialers.get_direct()

    class _SecondDirectDialer:
        capability = DialerCapability(
            scheme="anon-direct",
            display_name="匿名直连",
            contract_version="1.0",
            supports_remote_dns=False,
            supports_auth=False,
            secret_fields=(),
            config_schema={"type": "object", "properties": {}},
            is_proxy=False,
            default_port=None,
        )

        def open_socket(self, target_host, target_port, proxy_cfg, timeout):  # pragma: no cover - contract test
            raise AssertionError("not dialed")

    from backend.dialers.direct import DirectDialer

    duplicate = DialerRegistry()
    duplicate.register(DirectDialer())
    duplicate.register(_SecondDirectDialer())  # type: ignore[arg-type]
    with pytest.raises(RegistryError):
        duplicate.get_direct()


def test_capability_metadata_and_catalogs_are_single_source_of_truth() -> None:
    import re

    reg = build_registries()
    all_caps = [
        *reg.dialers.capabilities(),
        *reg.transports.capabilities(),
        *reg.notifiers.capabilities(),
    ]
    title_re = re.compile(r"^[\u4e00-\u9fff]{1,8}$")
    for cap in all_caps:
        assert cap.adapter_id
        assert cap.display_name
        assert cap.contract_version == "1.0"
        assert isinstance(cap.secret_fields, tuple)
        assert isinstance(cap.config_schema, dict)
        props = cap.config_schema.get("properties", {})
        assert isinstance(props, dict)
        for field, prop in props.items():
            title = prop.get("title")
            assert isinstance(title, str) and title_re.match(title), (
                f"{cap.adapter_id}.{field} title must be <=8 Chinese chars: {title!r}"
            )
            if field in cap.secret_fields:
                assert prop.get("secret") is True
        for field in cap.secret_fields:
            assert field in props

    direct_caps = [c for c in reg.dialers.capabilities() if not c.is_proxy]
    proxy_caps = [c for c in reg.dialers.capabilities() if c.is_proxy]
    assert len(direct_caps) == 1 and direct_caps[0].adapter_id == reg.dialers.get_direct().capability.adapter_id
    assert direct_caps[0].default_port is None
    assert proxy_caps and all(c.default_port and 0 < c.default_port < 65536 for c in proxy_caps)
    assert reg.transports.secret_fields_for("sftp") == ("password", "private_key", "passphrase")
    assert reg.notifiers.secret_fields_for("bark") == ("device_key",)

    assert MASKED_SECRET == "••••••••"
    assert [e.value for e in NotificationEventType] == [
        "job.new_files_synced",
        "job.failed",
        "job.recovered",
        "security.host_key_mismatch",
        "storage.low_disk",
    ]
    assert {item["value"] for item in NOTIFICATION_EVENT_CATALOG} == {
        e.value for e in NotificationEventType
    }
    assert {item["value"] for item in catalog_as_list(PROXY_POLICY_CATALOG)} == {"auto", "proxy", "direct"}
    assert {item["value"] for item in catalog_as_list(ROUTE_ACTION_CATALOG)} == {"DIRECT", "PROXY"}
    assert {item["value"] for item in LOG_LEVEL_CATALOG}
    assert {item["value"] for item in TIME_FILTER_MODE_CATALOG}


def test_capabilities_endpoint_exposes_all_ssot_catalogs(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "download",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "data" / "fileflow.db",
        log_file=tmp_path / "logs" / "agent.log",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        res = client.get("/api/capabilities")
        assert res.status_code == 200
        body = res.json()
    assert body["masked_secret"] == MASKED_SECRET
    assert {d["adapter_id"] for d in body["dialers"]} == {"direct", "socks5", "socks5h", "http"}
    assert all({"is_proxy", "default_port", "display_name", "secret_fields"} <= set(d) for d in body["dialers"])
    assert {t["adapter_id"] for t in body["transports"]} == {"sftp", "ftp", "ftps"}
    assert len(body["notifiers"]) == 6
    assert {e["value"] for e in body["notification_events"]} == {e.value for e in NotificationEventType}
    assert {r["value"] for r in body["route_rule_types"]} == {
        "ip_cidr",
        "domain_suffix",
        "domain_glob",
        "domain_keyword",
        "exact",
    }
    assert all(r["label"] for r in body["route_rule_types"])
    assert {p["value"] for p in body["proxy_policies"]} == {"auto", "proxy", "direct"}
    assert {a["value"] for a in body["route_actions"]} == {"DIRECT", "PROXY"}
    assert body["log_levels"] and body["time_filter_modes"]
    assert "credential_encryption_enabled" in body


def test_every_registered_dialer_satisfies_contract(
    echo_server, socks5_proxy_factory, http_proxy_factory
) -> None:
    reg = build_registries()
    caps = reg.dialers.capabilities()
    assert {c.scheme for c in caps} == {"direct", "socks5", "socks5h", "http"}
    for cap in caps:
        assert cap.contract_version == "1.0"
        assert isinstance(cap.config_schema, dict)
        assert "properties" in cap.config_schema

    # direct
    direct = reg.dialers.get("direct")
    sock = direct.open_socket(echo_server.host, echo_server.port, NetworkProxyConfig(), 3.0)
    try:
        assert _read_banner_and_echo(sock) == b"ping"
    finally:
        sock.close()

    # socks5h sends domain to proxy (remote DNS)
    socks_relay = socks5_proxy_factory(host_map={"echo.test": "127.0.0.1"})
    proxy_cfg = NetworkProxyConfig(
        enabled=True, protocol="socks5h", host=socks_relay.host, port=socks_relay.port
    )
    s5h = reg.dialers.get("socks5h")
    assert s5h.capability.supports_remote_dns is True
    sock = s5h.open_socket("echo.test", echo_server.port, proxy_cfg, 3.0)
    try:
        assert _read_banner_and_echo(sock) == b"ping"
    finally:
        sock.close()
    assert "echo.test" in socks_relay.seen_hosts

    # socks5 resolves locally
    socks_local = socks5_proxy_factory()
    proxy_cfg5 = NetworkProxyConfig(
        enabled=True, protocol="socks5", host=socks_local.host, port=socks_local.port
    )
    s5 = reg.dialers.get("socks5")
    assert s5.capability.supports_remote_dns is False
    sock = s5.open_socket("localhost", echo_server.port, proxy_cfg5, 3.0)
    try:
        assert _read_banner_and_echo(sock) == b"ping"
    finally:
        sock.close()
    assert socks_local.seen_hosts and socks_local.seen_hosts[0] in ("127.0.0.1", "::1")

    # http CONNECT with auth + banner preservation (proxy must not swallow upstream banner)
    http_proxy = http_proxy_factory(
        host_map={"echo.test": "127.0.0.1"}, require_auth=("user1", "pass1")
    )
    proxy_cfgh = NetworkProxyConfig(
        enabled=True,
        protocol="http",
        host=http_proxy.host,
        port=http_proxy.port,
        username="user1",
        password="pass1",
    )
    http_dialer = reg.dialers.get("http")
    sock = http_dialer.open_socket("echo.test", echo_server.port, proxy_cfgh, 3.0)
    try:
        assert _read_banner_and_echo(sock) == b"ping"
    finally:
        sock.close()
    assert any(a.startswith("echo.test:") for a in http_proxy.seen_authorities)


def test_transport_factories_declare_consistent_capabilities(
    sftp_server, ftp_server, ftps_server, tmp_path: Path, monkeypatch
) -> None:
    reg = build_registries()
    caps = reg.transports.capabilities()
    assert {c.protocol_id for c in caps} == {"sftp", "ftp", "ftps"}
    for cap in caps:
        assert cap.contract_version == "1.0"
        assert cap.default_port > 0
        factory = reg.transports.get(cap.protocol_id)
        assert cap.supports_channel_multiplex == isinstance(factory, MultiplexableTransport)
        assert cap.supports_host_key_pinning == isinstance(factory, HostKeyPinningTransport)
        assert isinstance(cap.config_schema, dict) and "properties" in cap.config_schema

    sftp_cap = reg.transports.get("sftp").capability
    assert sftp_cap.supports_channel_multiplex and sftp_cap.supports_host_key_pinning
    assert reg.transports.get("ftp").capability.supports_resume_offset

    # Core session contract across all three real local servers
    monkeypatch.setenv("SSL_CERT_FILE", str(ftps_server.cert_path))
    dialers = reg.dialers

    def _ctx(conn_row: dict[str, Any]) -> TransportConnectContext:
        return TransportConnectContext(
            conn_row=conn_row,
            proxy_cfg=NetworkProxyConfig(enabled=False),
            dialers=dialers,
            timeout_seconds=10.0,
            socket_read_timeout_seconds=5.0,
        )

    sftp_server.write_remote_file("a.txt", b"hello")
    ftp_server.write_remote_file("a.txt", b"hello")
    ftps_server.write_remote_file("a.txt", b"hello")

    rows = {
        "sftp": {
            "id": "t-sftp",
            "protocol": "sftp",
            "host": sftp_server.host,
            "port": sftp_server.port,
            "username": sftp_server.username,
            "password": sftp_server.password,
            "auth_type": "password",
            "timeout_seconds": 10,
            "max_concurrent_sessions": 2,
        },
        "ftp": {
            "id": "t-ftp",
            "protocol": "ftp",
            "host": ftp_server.host,
            "port": ftp_server.port,
            "username": ftp_server.username,
            "password": ftp_server.password,
            "passive_mode": True,
            "encoding": "utf-8",
            "timeout_seconds": 10,
            "max_concurrent_sessions": 2,
        },
        "ftps": {
            "id": "t-ftps",
            "protocol": "ftps",
            "host": ftps_server.host,
            "port": ftps_server.port,
            "username": ftps_server.username,
            "password": ftps_server.password,
            "passive_mode": True,
            "encoding": "utf-8",
            "timeout_seconds": 10,
            "max_concurrent_sessions": 2,
        },
    }
    for protocol_id, row in rows.items():
        factory = reg.transports.get(protocol_id)
        session = factory.create_session(_ctx(row))
        try:
            entries = session.list_dir("/")
            assert any(e.name == "a.txt" for e in entries)
            assert isinstance(entries[0], RemoteEntry)
            stat = session.stat_file("/a.txt")
            assert stat.size == 5
            with session.open_reader("/a.txt") as reader:
                assert reader.read(64) == b"hello"
        finally:
            session.close()


def test_router_matches_without_local_dns(monkeypatch) -> None:
    from backend.dialers.router import decide_route, default_lan_routing_rules
    from backend.models import NetworkRoutingRule

    def _no_dns(*args, **kwargs):
        raise AssertionError("routing rule matching must not perform local DNS resolution")

    monkeypatch.setattr(socket, "getaddrinfo", _no_dns)
    cfg = NetworkProxyConfig(
        enabled=True,
        protocol="socks5h",
        host="127.0.0.1",
        port=1080,
        default_policy="PROXY",
        rules=[NetworkRoutingRule(type="domain_suffix", pattern="corp.example", action="PROXY")]
        + default_lan_routing_rules(),
    )
    d1 = decide_route("nas.corp.example", cfg, "auto")
    assert d1.action == "PROXY"
    d2 = decide_route("192.168.1.20", cfg, "auto")
    assert d2.action == "DIRECT"
    d3 = decide_route("example.org", cfg, "auto")
    assert d3.action == "PROXY"
    d4 = decide_route("example.org", cfg, "direct")
    assert d4.action == "DIRECT"


# ---------------- Notifier plugin contract tests ----------------


def _http_client(reg, url_policy: str = "direct") -> NotifierHttpClient:
    return NotifierHttpClient(
        dialers=reg.dialers,
        proxy_cfg=NetworkProxyConfig(enabled=False),
        proxy_policy=url_policy,  # type: ignore[arg-type]
        timeout=5.0,
        max_retries=0,
    )


def test_all_six_notifier_plugins_wire_format_signatures_and_masking(http_stub) -> None:
    reg = build_registries()
    plugins = [
        WecomNotifier(),
        FeishuNotifier(),
        DingtalkNotifier(),
        BarkNotifier(),
        PushplusNotifier(),
        GenericWebhookNotifier(),
    ]
    assert {p.capability.channel_type for p in plugins} == {
        c.channel_type for c in reg.notifiers.capabilities()
    }
    for p in plugins:
        cap = p.capability
        assert cap.contract_version == "1.0"
        assert isinstance(cap.config_schema, dict) and "properties" in cap.config_schema
        assert cap.secret_fields, "each plugin must declare secret fields for masking"
        for field in cap.secret_fields:
            assert field in cap.config_schema["properties"]

    event = NotificationEvent(
        event_type="job.new_files_synced",
        severity="warning",
        title="New files synced",
        message="Job: demo\nNew files: 2",
        job_id="job-1",
        job_name="demo",
    )
    http = _http_client(reg)

    # 1. WeCom
    WecomNotifier().send(
        event,
        {"webhook_url": http_stub.url("/wecom")},
        http=http,
    )
    req = http_stub.requests[-1]
    assert req["path"] == "/wecom"
    body = json.loads(req["body"])
    assert body["msgtype"] == "markdown"
    assert "New files synced" in body["markdown"]["content"]
    assert "New files: 2" in body["markdown"]["content"]

    # 2. Feishu with HMAC timestamp signature
    FeishuNotifier().send(
        event,
        {"webhook_url": http_stub.url("/feishu"), "secret": "feishu-secret"},
        http=http,
    )
    req = http_stub.requests[-1]
    body = json.loads(req["body"])
    assert body["msg_type"] == "text"
    assert "New files synced" in body["content"]["text"]
    assert body["sign"] == compute_feishu_signature(body["timestamp"], "feishu-secret")

    # 3. DingTalk URL timestamp & sign
    DingtalkNotifier().send(
        event,
        {"webhook_url": http_stub.url("/ding?access_token=abc"), "secret": "ding-secret"},
        http=http,
    )
    req = http_stub.requests[-1]
    parts = urlsplit(req["path"])
    assert parts.path == "/ding"
    query = parse_qs(parts.query)
    assert query["access_token"] == ["abc"]
    ts = query["timestamp"][0]
    assert query["sign"][0] == compute_dingtalk_signature(ts, "ding-secret")
    body = json.loads(req["body"])
    assert body["msgtype"] == "markdown"
    assert body["markdown"]["title"] == "New files synced"

    # 4. Bark
    BarkNotifier().send(
        event,
        {
            "server_url": f"http://{http_stub.host}:{http_stub.port}",
            "device_key": "bark-key",
            "group": "firmware",
            "level": "critical",
        },
        http=http,
    )
    req = http_stub.requests[-1]
    assert req["path"] == "/push"
    body = json.loads(req["body"])
    assert body["device_key"] == "bark-key"
    assert body["group"] == "firmware"
    assert body["level"] == "critical"
    assert body["title"] == "New files synced"
    assert "New files: 2" in body["body"]

    # 5. PushPlus
    PushplusNotifier().send(
        event,
        {"token": "pp-token", "endpoint": http_stub.url("/send")},
        http=http,
    )
    req = http_stub.requests[-1]
    assert req["path"] == "/send"
    body = json.loads(req["body"])
    assert body["token"] == "pp-token"
    assert body["template"] == "markdown"
    assert body["title"] == "New files synced"
    assert body["content"] == event.message

    # 6. Generic webhook with custom headers, bearer, HMAC signature
    GenericWebhookNotifier().send(
        event,
        {
            "url": http_stub.url("/generic"),
            "headers": {"X-Custom": "yes"},
            "bearer_token": "bearer-abc",
            "hmac_secret": "hmac-secret",
        },
        http=http,
    )
    req = http_stub.requests[-1]
    assert req["headers"]["authorization"] == "Bearer bearer-abc"
    assert req["headers"]["x-custom"] == "yes"
    assert req["headers"]["x-fileflow-signature"] == compute_webhook_signature(
        "hmac-secret", req["body"]
    )
    body = json.loads(req["body"])
    assert body["event_type"] == "job.new_files_synced"
    assert body["job_name"] == "demo"

    # Secret fields cannot appear in config_schema as plaintext defaults
    for p in plugins:
        props = p.capability.config_schema["properties"]
        for field in p.capability.secret_fields:
            assert props[field].get("secret") is True


# ---------------- AST dependency direction & anonymous touchstone ----------------


CONCRETE_IDS = {
    "direct",
    "sftp",
    "ftp",
    "ftps",
    "wecom_webhook",
    "feishu_webhook",
    "dingtalk_webhook",
    "bark",
    "pushplus",
    "generic_webhook",
    *{event.value for event in NotificationEventType},
}
FORBIDDEN_AXIS_SUBMODULES = {
    "dialers": {"direct", "socks5", "http_connect", "router"},
    "transports": {"sftp", "ftp", "ftps"},
    "notifiers": {
        "wecom",
        "feishu",
        "dingtalk",
        "bark",
        "pushplus",
        "generic_webhook",
        "dispatcher",
        "http",
    },
}


def _business_files() -> list[Path]:
    backend = Path(__file__).resolve().parent.parent / "backend"
    files = [
        backend / "engine.py",
        backend / "scheduler.py",
        backend / "db.py",
        backend / "filters.py",
        backend / "dialers" / "router.py",
    ]
    files.extend(sorted((backend / "api").glob("*.py")))
    return files


def _module_tail(node: ast.AST) -> list[str]:
    if isinstance(node, ast.ImportFrom):
        if node.module:
            return node.module.split(".")
        return [a.name for a in node.names]
    if isinstance(node, ast.Import):
        out: list[str] = []
        for a in node.names:
            out.extend(a.name.split("."))
        return out
    return []


def test_ast_business_layers_import_no_concrete_impl_and_no_name_branch() -> None:
    violations: list[str] = []
    for path in _business_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                parts = _module_tail(node)
                for idx, part in enumerate(parts[:-1]):
                    if part in FORBIDDEN_AXIS_SUBMODULES:
                        nxt = parts[idx + 1]
                        if nxt in FORBIDDEN_AXIS_SUBMODULES[part]:
                            violations.append(
                                f"{path.name}:{getattr(node, 'lineno', 0)} imports concrete module {part}.{nxt}"
                            )
                # `from ..notifiers import dispatcher` style
                if isinstance(node, ast.ImportFrom) and node.module:
                    mod_parts = node.module.split(".")
                    if mod_parts and mod_parts[0] in FORBIDDEN_AXIS_SUBMODULES:
                        for alias in node.names:
                            if alias.name in FORBIDDEN_AXIS_SUBMODULES[mod_parts[0]]:
                                violations.append(
                                    f"{path.name}:{node.lineno} imports concrete symbol {mod_parts[0]}.{alias.name}"
                                )
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value in CONCRETE_IDS:
                    violations.append(
                        f"{path.name}:{getattr(node, 'lineno', 0)} contains protocol/channel literal {node.value!r}"
                    )
            if isinstance(node, ast.Compare):
                for comp in [node.left, *node.comparators]:
                    for sub in ast.walk(comp):
                        if isinstance(sub, ast.Constant) and sub.value in CONCRETE_IDS:
                            violations.append(
                                f"{path.name}:{node.lineno} branches on implementation name literal {sub.value!r}"
                            )
            if isinstance(node, ast.Match):
                for case in node.cases:
                    for sub in ast.walk(case.pattern):
                        if isinstance(sub, ast.Constant) and sub.value in CONCRETE_IDS:
                            violations.append(
                                f"{path.name}:{node.lineno} matches implementation name literal {sub.value!r}"
                            )
    assert not violations, "\n".join(violations)


class _FakeSession(RemoteSession):
    def __init__(self) -> None:
        self.closed = False

    def list_dir(self, remote_dir: str) -> list[RemoteEntry]:
        return []

    def stat_file(self, remote_path: str) -> RemoteEntry:
        return RemoteEntry(name="x", full_path=remote_path, is_dir=False, size=0, mtime=0)

    def open_reader(self, remote_path: str, offset: int = 0, file_size: int | None = None):
        class _R:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return None

            def read(self_inner, n: int) -> bytes:
                return b""

        return _R()

    def delete_file(self, remote_path: str) -> None:
        return None

    def force_abort(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class _FakeSharedHandle(SharedTransportHandle):
    def __init__(self, counter: dict[str, int]) -> None:
        self.counter = counter
        self.closed = False

    def open_session(self, ctx: TransportConnectContext) -> RemoteSession:
        self.counter["sessions"] += 1
        return _FakeSession()

    def close(self) -> None:
        self.closed = True

    @property
    def is_active(self) -> bool:
        return not self.closed


class _FakeMultiplexFactory(TransportFactory):
    capability = TransportCapability(
        protocol_id="anon-multiplex-proto",
        display_name="匿名复用",
        contract_version="1.0",
        default_port=9999,
        supports_host_key_pinning=False,
        supports_channel_multiplex=True,
        supports_resume_offset=False,
        supports_private_key=False,
        secret_fields=(),
        config_schema={"properties": {}},
    )

    def __init__(self) -> None:
        self.counter = {"handles": 0, "sessions": 0}

    def create_session(self, ctx: TransportConnectContext) -> RemoteSession:
        raise AssertionError("multiplex transport should open shared handle")

    def open_shared_handle(self, ctx: TransportConnectContext) -> SharedTransportHandle:
        self.counter["handles"] += 1
        return _FakeSharedHandle(self.counter)


class _FakeStreamFactory(TransportFactory):
    capability = TransportCapability(
        protocol_id="anon-stream-proto",
        display_name="匿名直连",
        contract_version="1.0",
        default_port=9998,
        supports_host_key_pinning=False,
        supports_channel_multiplex=False,
        supports_resume_offset=False,
        supports_private_key=False,
        secret_fields=(),
        config_schema={"properties": {}},
    )

    def __init__(self) -> None:
        self.counter = {"sessions": 0}

    def create_session(self, ctx: TransportConnectContext) -> RemoteSession:
        self.counter["sessions"] += 1
        return _FakeSession()


class _FakePinnedFactory(TransportFactory):
    capability = TransportCapability(
        protocol_id="anon-pinned-proto",
        display_name="匿名校验",
        contract_version="1.0",
        default_port=9997,
        supports_host_key_pinning=True,
        supports_channel_multiplex=False,
        supports_resume_offset=False,
        supports_private_key=False,
        secret_fields=(),
        config_schema={"properties": {}},
    )

    def __init__(self) -> None:
        self.counter = {"sessions": 0}

    def create_session(self, ctx: TransportConnectContext) -> RemoteSession:
        self.counter["sessions"] += 1
        assert ctx.host_key_verifier is not None
        ctx.host_key_verifier(ctx.conn_row, "ssh-ed25519", "AAAA", "SHA256:abc")
        return _FakeSession()

    def verify_host_key(self, conn_row, presented_key_type, presented_key_base64, presented_fingerprint):
        from backend.transports.base import DiscoveredHostKey

        return DiscoveredHostKey(
            key_type=presented_key_type,
            key_base64=presented_key_base64,
            fingerprint=presented_fingerprint,
            newly_pinned=True,
        )


def test_anonymous_touchstone_capability_only_behavior() -> None:
    """Renaming implementations to arbitrary IDs must not change orchestration behavior."""
    transports = TransportRegistry()
    multiplex = _FakeMultiplexFactory()
    stream = _FakeStreamFactory()
    pinned = _FakePinnedFactory()
    transports.register(multiplex)
    transports.register(stream)
    transports.register(pinned)
    dialers = DialerRegistry()
    limiter = GlobalConnectionLimiter()
    proxy_cfg = NetworkProxyConfig(enabled=False)

    # Multiplexed protocol: one shared handle, two concurrent sessions
    ctx1 = SharedJobConnectionContext(
        {
            "id": "c-mux",
            "protocol": "anon-multiplex-proto",
            "max_concurrent_sessions": 4,
            "timeout_seconds": 5,
        },
        transports=transports,
        proxy_cfg=proxy_cfg,
        dialers=dialers,
        limiter=limiter,
    )
    assert ctx1._can_multiplex is True
    barrier = threading.Barrier(2)

    def _hold(c: SharedJobConnectionContext) -> None:
        with c.checkout_session():
            barrier.wait(timeout=3)
            time.sleep(0.05)

    threads = [threading.Thread(target=_hold, args=(ctx1,)) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ctx1.close()
    assert multiplex.counter["handles"] == 1
    assert multiplex.counter["sessions"] == 2
    assert ctx1.tcp_connections_opened == 1

    # Non-multiplex protocol: two concurrent sessions each create their own connection
    ctx2 = SharedJobConnectionContext(
        {
            "id": "c-stream",
            "protocol": "anon-stream-proto",
            "max_concurrent_sessions": 4,
            "timeout_seconds": 5,
        },
        transports=transports,
        proxy_cfg=proxy_cfg,
        dialers=dialers,
        limiter=limiter,
    )
    assert ctx2._can_multiplex is False
    barrier2 = threading.Barrier(2)

    def _hold2(c: SharedJobConnectionContext) -> None:
        with c.checkout_session():
            barrier2.wait(timeout=3)
            time.sleep(0.05)

    threads = [threading.Thread(target=_hold2, args=(ctx2,)) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ctx2.close()
    assert stream.counter["sessions"] == 2
    assert ctx2.tcp_connections_opened == 2

    # Host key pinning protocol: capability drives verifier invocation and pinning callback
    pinned_keys: list[tuple[str, str, str]] = []
    ctx3 = SharedJobConnectionContext(
        {
            "id": "c-pinned",
            "protocol": "anon-pinned-proto",
            "max_concurrent_sessions": 2,
            "timeout_seconds": 5,
        },
        transports=transports,
        proxy_cfg=proxy_cfg,
        dialers=dialers,
        limiter=limiter,
        on_pin_host_key=lambda kt, kb, fp: pinned_keys.append((kt, kb, fp)),
    )
    assert ctx3._can_pin_host_key is True
    with ctx3.checkout_session():
        pass
    assert pinned_keys == [("ssh-ed25519", "AAAA", "SHA256:abc")]
    assert ctx3.discovered_host_key is not None
    ctx3.close()


def test_connection_port_none_uses_capability_default_and_custom_transport_options_encrypted(
    tmp_path: Path,
) -> None:
    class _AnonymousOptionsFactory(TransportFactory):
        capability = TransportCapability(
            protocol_id="anon-options-proto",
            display_name="匿名选项",
            contract_version="1.0",
            default_port=8443,
            supports_host_key_pinning=False,
            supports_channel_multiplex=False,
            supports_resume_offset=False,
            supports_private_key=False,
            secret_fields=("custom_token",),
            config_schema={
                "type": "object",
                "properties": {
                    "custom_token": {"type": "string", "title": "自定义令牌", "secret": True},
                    "bucket": {"type": "string", "title": "存储桶"},
                },
            },
        )

        def create_session(self, ctx: TransportConnectContext) -> RemoteSession:
            raise AssertionError("custom transport is creation-only in this contract test")

    settings = Settings(
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "download",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "data" / "fileflow.db",
        log_file=tmp_path / "logs" / "agent.log",
        master_key="m3-contract-test-master-key",
    )
    app = create_app(settings)
    app.state.registries.transports.register(_AnonymousOptionsFactory())

    with TestClient(app) as client:
        created = client.post(
            "/api/connections",
            json={
                "name": "anon-options-conn",
                "protocol": "anon-options-proto",
                "host": "127.0.0.1",
                "username": "operator",
                "options": {
                    "custom_token": "SuperSecretToken123",
                    "bucket": "fw",
                },
            },
        )
        assert created.status_code == 201, created.text
        created_body = created.json()
        assert created_body["port"] == 8443
        assert created_body["options"]["custom_token"] == MASKED_SECRET
        assert created_body["options"]["bucket"] == "fw"

        listed = client.get("/api/connections")
        assert listed.status_code == 200
        rows = [row for row in listed.json() if row["name"] == "anon-options-conn"]
        assert len(rows) == 1
        assert rows[0]["port"] == 8443
        assert rows[0]["options"]["custom_token"] == MASKED_SECRET
        assert rows[0]["options"]["bucket"] == "fw"

    raw = sqlite3.connect(settings.db_path)
    try:
        stored = raw.execute(
            "SELECT options_json, password, private_key, passphrase FROM connections WHERE name = ?",
            ("anon-options-conn",),
        ).fetchone()
    finally:
        raw.close()
    assert stored is not None
    options_json, legacy_password, legacy_private_key, legacy_passphrase = stored
    assert "enc:v1:" in options_json
    assert "SuperSecretToken123" not in options_json
    parsed = json.loads(options_json)
    assert parsed["custom_token"].startswith("enc:v1:")
    assert parsed["bucket"] == "fw"
    assert legacy_password is None and legacy_private_key is None and legacy_passphrase is None
