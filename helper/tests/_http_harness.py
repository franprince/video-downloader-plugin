"""Shared loopback HTTP server and netguard connection-routing helpers for tests."""

from collections.abc import Callable, Iterable, Mapping
import contextlib
import errno
import http.server
import socket
import threading
import unittest
from unittest import mock

import bvd.netguard as netguard

DEFAULT_PUBLIC_IPS = ("93.184.216.34", "93.184.216.35")
_REAL_GETADDRINFO = socket.getaddrinfo


def _start_server(
    test_case: unittest.TestCase,
    server: http.server.HTTPServer,
) -> http.server.HTTPServer:
    # shutdown() waits for the next poll, even after every response has completed.
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True,
    )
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


def make_get_handler(
    body: bytes | Mapping[str, bytes] | Callable[[str], bytes] = b"",
    *,
    status: int = 200,
    headers: Mapping[str, str] | None = None,
    protocol_version: str = "HTTP/1.0",
    keep_alive: bool = False,
    disable_nagle_algorithm: bool | None = None,
    on_request: Callable[[http.server.BaseHTTPRequestHandler], None] | None = None,
) -> type[http.server.BaseHTTPRequestHandler]:
    """Build a BaseHTTPRequestHandler subclass serving GET responses with silenced logging."""
    effective_protocol = "HTTP/1.1" if keep_alive else protocol_version
    effective_disable_nagle = keep_alive if disable_nagle_algorithm is None else disable_nagle_algorithm
    extra_headers = tuple(headers.items()) if headers is not None else ()
    extra_header_names = {k.lower() for k, _ in extra_headers}

    class GetHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = effective_protocol
        disable_nagle_algorithm = effective_disable_nagle

        def do_GET(self):
            if on_request is not None:
                on_request(self)
            if callable(body):
                payload = body(self.path)
            elif isinstance(body, Mapping):
                payload = body[self.path]
            else:
                payload = body
            self.send_response(status)
            for k, v in extra_headers:
                self.send_header(k, v)
            if effective_protocol == "HTTP/1.1" and "content-length" not in extra_header_names:
                self.send_header("Content-Length", str(len(payload)))
            if keep_alive and "connection" not in extra_header_names:
                self.send_header("Connection", "keep-alive")
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def log_message(self, *args):
            pass

    return GetHandler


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


def start_stalled_tcp_server(
    test_case: unittest.TestCase,
    *,
    read_request: bool = True,
    partial_response: bytes | None = None,
    canned_responses: Mapping[bytes, bytes] | None = None,
    max_connections: int = 1,
    stall_timeout: float = 5.0,
) -> tuple[int, threading.Event, threading.Event]:
    """Start a loopback TCP listener that stalls connections until released."""
    accepted = threading.Event()
    release = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(max(4, max_connections))
    port = srv.getsockname()[1]

    canned = tuple(canned_responses.items()) if canned_responses else ()

    def serve() -> None:
        for _ in range(max_connections):
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                data = b""
                if read_request or canned:
                    conn.settimeout(2.0)
                    try:
                        data = conn.recv(4096)
                    except OSError:
                        if canned:
                            return
                if canned:
                    matched_response = None
                    for pattern, response in canned:
                        if pattern in data:
                            matched_response = response
                            break
                    if matched_response is not None:
                        try:
                            conn.sendall(matched_response)
                        except OSError:
                            return
                        continue
                if partial_response is not None:
                    with contextlib.suppress(OSError):
                        conn.sendall(partial_response)
                accepted.set()
                release.wait(timeout=stall_timeout)

    threading.Thread(target=serve, daemon=True).start()
    test_case.addCleanup(release.set)
    test_case.addCleanup(srv.close)
    return port, accepted, release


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


def _make_addrinfo(ip: str, port: int | str | None) -> tuple:
    resolved_port = port or 80
    if ":" in ip:
        return (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, resolved_port, 0, 0))
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, resolved_port))


@contextlib.contextmanager
def patch_dns(
    hosts: Mapping[str, object] | None = None,
    *,
    suffixes: Mapping[str, object] | None = None,
    default_ip: object = None,
    recorded_hosts: list[str] | None = None,
):
    """Patch bvd.netguard.socket.getaddrinfo with declarative host/suffix/default rules.

    Each rule value may be:
    - an IP string (e.g. "93.184.216.34")
    - a non-empty list of IP strings for sequential per-call responses (clamping at the last IP)
    - a tuple of IP strings (including ()) for multi-record or empty single-call responses
    - an empty list or list of raw getaddrinfo 5-tuples
    - a BaseException instance or subclass to raise (e.g. socket.gaierror(...))

    Lookups for "127.0.0.1" (unless explicitly listed in ``hosts``) and any unmatched host
    delegate to the unpatched ``socket.getaddrinfo``.
    """
    host_map = dict(hosts) if hosts is not None else {}
    suffix_items = tuple(suffixes.items()) if suffixes is not None else ()
    seq_counts: dict[str, int] = {}
    lock = threading.Lock()

    def _resolve_spec(key: str, spec: object, port: int | str | None):
        if isinstance(spec, BaseException):
            raise spec
        if isinstance(spec, type) and issubclass(spec, BaseException):
            raise spec()
        if isinstance(spec, str):
            return [_make_addrinfo(spec, port)]
        if isinstance(spec, tuple):
            return [_make_addrinfo(ip, port) for ip in spec]
        if isinstance(spec, list):
            if not spec or isinstance(spec[0], tuple):
                return list(spec)
            with lock:
                idx = seq_counts.get(key, 0)
                seq_counts[key] = idx + 1
            ip = spec[idx] if idx < len(spec) else spec[-1]
            return [_make_addrinfo(ip, port)]
        raise TypeError(f"Unsupported DNS mock spec: {spec!r}")

    def fake_getaddrinfo(host, port=None, *args, **kwargs):
        if host == "127.0.0.1" and host not in host_map:
            return _REAL_GETADDRINFO(host, port, *args, **kwargs)
        if recorded_hosts is not None:
            with lock:
                recorded_hosts.append(host)
        if host in host_map:
            return _resolve_spec(f"host:{host}", host_map[host], port)
        if isinstance(host, str):
            for suffix, spec in suffix_items:
                if host.endswith(suffix):
                    return _resolve_spec(f"suffix:{suffix}", spec, port)
        if default_ip is not None:
            return _resolve_spec("default", default_ip, port)
        return _REAL_GETADDRINFO(host, port, *args, **kwargs)

    with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo):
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
