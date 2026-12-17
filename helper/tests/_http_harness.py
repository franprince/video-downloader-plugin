"""Shared loopback HTTP server and netguard connection-routing helpers for tests."""

from collections.abc import Iterable
import contextlib
import errno
import http.server
import socket
import threading
import unittest
from unittest import mock

import bvd.netguard as netguard

DEFAULT_PUBLIC_IPS = ("93.184.216.34", "93.184.216.35")


def _start_server(
    test_case: unittest.TestCase,
    server: http.server.HTTPServer,
) -> http.server.HTTPServer:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    test_case.addCleanup(server.server_close)
    test_case.addCleanup(server.shutdown)
    return server


def start_http_server(
    test_case: unittest.TestCase,
    handler_cls: type[http.server.BaseHTTPRequestHandler],
    *,
    server_cls: type[http.server.HTTPServer] = http.server.HTTPServer,
) -> int:
    """Start a local HTTPServer on an ephemeral loopback port and register cleanup."""
    server = server_cls(("127.0.0.1", 0), handler_cls)
    _start_server(test_case, server)
    return server.server_address[1]


class _TrackingServerMixin:
    accepted: list[tuple[str, int]]
    sockets: list[socket.socket]
    _record_sockets: bool

    def __init__(self, *args, record_sockets: bool = False, **kwargs):
        self.accepted = []
        self.sockets = []
        self._record_sockets = record_sockets
        super().__init__(*args, **kwargs)

    @property
    def port(self) -> int:
        return self.server_address[1]

    @property
    def accepted_connections(self) -> int:
        return len(self.accepted)

    def get_request(self):
        sock, addr = super().get_request()
        self.accepted.append(addr)
        if self._record_sockets:
            self.sockets.append(sock)
        return sock, addr


class TrackingHTTPServer(_TrackingServerMixin, http.server.HTTPServer):
    pass


class ThreadingTrackingHTTPServer(_TrackingServerMixin, http.server.ThreadingHTTPServer):
    daemon_threads = True


def start_tracking_server(
    test_case: unittest.TestCase,
    handler_cls: type[http.server.BaseHTTPRequestHandler],
    *,
    threaded: bool = False,
    record_sockets: bool = False,
) -> TrackingHTTPServer | ThreadingTrackingHTTPServer:
    """Start a loopback HTTP server that tracks accepted connections and optionally sockets."""
    server_cls = ThreadingTrackingHTTPServer if threaded else TrackingHTTPServer
    server = server_cls(("127.0.0.1", 0), handler_cls, record_sockets=record_sockets)
    _start_server(test_case, server)
    return server


def start_route_server(
    test_case: unittest.TestCase,
    routes: dict[str, tuple[int, dict[str, str], bytes]],
) -> tuple[int, list[str]]:
    """Start a loopback HTTP server serving a route table and recording request paths."""
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            status, headers, body = routes.get(self.path, (404, {}, b"not found"))
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    port = start_http_server(test_case, Handler)
    return port, hits


@contextlib.contextmanager
def patch_loopback_connect(
    port: int,
    *,
    public_ips: Iterable[str] = DEFAULT_PUBLIC_IPS,
    recorded_addrs: list[tuple[str, int]] | None = None,
):
    """Patch netguard TCP connect hooks to reroute test public IPs to 127.0.0.1:port."""
    targets = frozenset((ip, port) for ip in public_ips)
    real_create_connection = socket.create_connection
    real_create_nonblocking = netguard._create_nonblocking_socket

    def fake_create_connection(address, *args, **kwargs):
        if recorded_addrs is not None:
            recorded_addrs.append(address)
        if address in targets:
            return real_create_connection(("127.0.0.1", port), *args, **kwargs)
        return real_create_connection(address, *args, **kwargs)

    def fake_create_nonblocking(addr, target_port, source_address=None):
        # Racing and cancellable connects dial with non-blocking sockets instead.
        if recorded_addrs is not None:
            recorded_addrs.append((addr, target_port))
        if (addr, target_port) in targets:
            return real_create_nonblocking("127.0.0.1", port, source_address)
        return real_create_nonblocking(addr, target_port, source_address)

    with mock.patch("bvd.netguard.socket.create_connection", side_effect=fake_create_connection), \
         mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_create_nonblocking):
        yield


class StalledConnectSocket:
    """Real OS socketpair endpoint with a full send buffer so EVENT_WRITE blocks."""

    def __init__(self, cleanup_peers: list[socket.socket]) -> None:
        a, b = socket.socketpair()
        a.setblocking(False)
        b.setblocking(False)
        a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        b.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        while True:
            try:
                a.send(b"x" * 4096)
            except BlockingIOError:
                break
        cleanup_peers.append(b)
        self._sock = a
        self.closed = False

    def fileno(self) -> int:
        return self._sock.fileno()

    def connect_ex(self, _address) -> int:
        return errno.EINPROGRESS

    def getsockopt(self, level: int, optname: int) -> int:
        return self._sock.getsockopt(level, optname)

    def setsockopt(self, *args, **kwargs) -> None:
        self._sock.setsockopt(*args, **kwargs)

    def settimeout(self, value: float | None) -> None:
        self._sock.settimeout(value)

    def shutdown(self, how: int) -> None:
        self._sock.shutdown(how)

    def close(self) -> None:
        self.closed = True
        self._sock.close()