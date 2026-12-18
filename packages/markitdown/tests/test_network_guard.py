"""Refusing HTTP(S) connections to non-public addresses (SSRF)."""

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator, List

import pytest
from urllib3.connection import HTTPConnection

from markitdown import BlockedAddressError, MarkItDown
from markitdown import _network_guard as guard
from markitdown._network_guard import is_blocked_address


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.1.2.3",
        "10.0.0.5",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",  # cloud metadata
        "100.64.0.1",  # carrier-grade NAT
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "::",
        "fe80::1",
        "fe80::1%eth0",
        "fc00::1",
        "::ffff:127.0.0.1",  # IPv4-mapped
        "::ffff:10.0.0.1",
        "64:ff9b::7f00:1",  # NAT64 -> 127.0.0.1
        "64:ff9b::a00:1",  # NAT64 -> 10.0.0.1
        "64:ff9b::a9fe:a9fe",  # NAT64 -> 169.254.169.254
        "2002:7f00:1::",  # 6to4 -> 127.0.0.1
    ],
)
def test_non_public_addresses_are_blocked(address: str) -> None:
    assert is_blocked_address(address)


@pytest.mark.parametrize(
    "address",
    [
        "8.8.8.8",
        "93.184.216.34",
        "140.82.121.4",
        "2001:4860:4860::8888",
        "::ffff:8.8.8.8",
        "64:ff9b::808:808",  # NAT64 -> 8.8.8.8, how public hosts look on IPv6-only nets
    ],
)
def test_public_addresses_are_allowed(address: str) -> None:
    assert not is_blocked_address(address)


class _Handler(BaseHTTPRequestHandler):
    seen: List[str] = []

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:
        type(self).seen.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"internal")


@pytest.fixture
def local_server() -> Iterator[str]:
    _Handler.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_guard_is_off_by_default(local_server: str) -> None:
    result = MarkItDown().convert(f"http://{local_server}/a.txt")
    assert result.markdown == "internal"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_loopback_is_refused_before_any_request_is_sent(
    local_server: str, host: str
) -> None:
    port = local_server.rsplit(":", 1)[1]
    markitdown = MarkItDown(block_private_addresses=True)

    with pytest.raises(BlockedAddressError, match="non-public"):
        markitdown.convert(f"http://{host}:{port}/a.txt")
    assert _Handler.seen == []


def test_blocked_address_error_is_a_value_error() -> None:
    assert issubclass(BlockedAddressError, ValueError)


def test_guard_covers_a_caller_supplied_session(local_server: str) -> None:
    import requests

    markitdown = MarkItDown(
        requests_session=requests.Session(), block_private_addresses=True
    )
    with pytest.raises(BlockedAddressError):
        markitdown.convert(f"http://{local_server}/a.txt")


class _Socket:
    def __init__(self, peer: str) -> None:
        self.peer, self.closed = peer, False

    def getpeername(self):
        return (self.peer, 80)

    def close(self) -> None:
        self.closed = True


def _connection(monkeypatch, resolved: List[str], peer: str):
    """A guarded connection whose DNS answer and connected peer are scripted."""
    connected_to: List[str] = []
    sock = _Socket(peer)

    def fake_getaddrinfo(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in resolved]

    def fake_new_conn(self):
        connected_to.append(self._dns_host)
        return sock

    monkeypatch.setattr(guard.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(HTTPConnection, "_new_conn", fake_new_conn)
    return guard._GuardedHTTPConnection("evil.test", 80), connected_to, sock


def test_any_blocked_dns_answer_refuses_the_connection(monkeypatch) -> None:
    conn, connected_to, _ = _connection(
        monkeypatch, ["8.8.8.8", "10.0.0.1"], peer="8.8.8.8"
    )

    with pytest.raises(BlockedAddressError, match="10.0.0.1"):
        conn._new_conn()
    assert connected_to == []


def test_connection_is_pinned_to_the_checked_address(monkeypatch) -> None:
    conn, connected_to, _ = _connection(monkeypatch, ["8.8.8.8"], peer="8.8.8.8")

    conn._new_conn()

    assert connected_to == ["8.8.8.8"]  # not a fresh, possibly different, lookup
    assert conn._dns_host == "evil.test"  # restored for TLS/Host handling


def test_connected_peer_is_verified_and_closed_if_blocked(monkeypatch) -> None:
    conn, _, sock = _connection(monkeypatch, ["8.8.8.8"], peer="169.254.169.254")

    with pytest.raises(BlockedAddressError):
        conn._new_conn()
    assert sock.closed
