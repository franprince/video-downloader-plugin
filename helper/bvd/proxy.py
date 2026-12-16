"""Local authenticated HTTP and HTTPS CONNECT proxy with SSRF protection and IP pinning."""

import base64
import binascii
import errno
import hmac
import http.client
import http.server
import io
import secrets
import selectors
import socket
import threading
import urllib.parse
from collections import OrderedDict
from collections.abc import Mapping
import os
import time
from typing import NamedTuple

from . import netguard

_CONNECT_TIMEOUT = 15.0
_CONNECT_STAGGER_DELAY = 0.25
_FAILED_ADDR_TTL = 60.0
_FAILED_ADDR_MAX_ENTRIES = 512
_CLIENT_HEADER_TIMEOUT = 30.0  # a client that connects must send its request promptly
_UPSTREAM_READ_TIMEOUT = 60.0  # per read, once the upstream connection is established
_UPSTREAM_POOL_IDLE_TIMEOUT = 30.0
_UPSTREAM_POOL_MAX_PER_HOST = 16
_UPSTREAM_POOL_MAX_TOTAL = 64
_TUNNEL_IDLE_TIMEOUT = 300.0
_RELAY_CHUNK_BYTES = 64 * 1024
_SERVER_POLL_INTERVAL = 0.05
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
# Every probe and download shares this proxy, and each download opens up to 8 connections
# (-N 8), so 64 refused fragments once ~8 downloads ran at once. 256 leaves room for ~30.
_MAX_CONCURRENT_CONNECTIONS = 256
_MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024
_MAX_CHUNK_LINE_BYTES = 64 * 1024

_OVERLOADED_BODY = b"Too many concurrent connections"
_OVERLOADED_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"Content-Length: " + str(len(_OVERLOADED_BODY)).encode("ascii") + b"\r\n"
    b"Connection: close\r\n"
    b"\r\n"
    + _OVERLOADED_BODY
)


class _PayloadTooLargeError(Exception):
    """Raised when an HTTP request body exceeds _MAX_REQUEST_BODY_BYTES."""

_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
})


def proxy_env(proxy_url: str, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a subprocess environment routing all HTTP(S) clients (yt-dlp, ffmpeg) through proxy_url."""
    env = dict(os.environ if base_env is None else base_env)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env[key] = proxy_url
    env["NO_PROXY"] = ""
    env["no_proxy"] = ""
    return env


def redact_proxy_credentials(text: str, proxy_url: str | None) -> str:
    """Strip proxy credentials from any text before logging or returning to the extension."""
    if not text or not proxy_url:
        return text
    parsed = urllib.parse.urlsplit(proxy_url)
    redacted = text
    if parsed.password:
        redacted = redacted.replace(parsed.password, "<redacted>")
    if parsed.username and parsed.password:
        redacted = redacted.replace(f"{parsed.username}:{parsed.password}@", "<redacted>@")
    elif parsed.username:
        redacted = redacted.replace(f"{parsed.username}@", "<redacted>@")
    return redacted


def _abort_socket(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


_FAILED_ADDRS_LOCK = threading.Lock()
_FAILED_ADDRS: OrderedDict[tuple[str, int], float] = OrderedDict()


def clear_failed_addr_cache() -> None:
    """Clear short-lived connect failure memory (primarily for test isolation)."""
    with _FAILED_ADDRS_LOCK:
        _FAILED_ADDRS.clear()


def _record_connect_failure(addr: str, port: int) -> None:
    key = (addr, port)
    now = time.monotonic()
    with _FAILED_ADDRS_LOCK:
        if len(_FAILED_ADDRS) >= _FAILED_ADDR_MAX_ENTRIES and key not in _FAILED_ADDRS:
            expired = [k for k, exp in _FAILED_ADDRS.items() if exp <= now]
            for k in expired:
                del _FAILED_ADDRS[k]
            while len(_FAILED_ADDRS) >= _FAILED_ADDR_MAX_ENTRIES:
                _FAILED_ADDRS.popitem(last=False)
        _FAILED_ADDRS[key] = now + _FAILED_ADDR_TTL
        _FAILED_ADDRS.move_to_end(key)


def _clear_connect_failure(addr: str, port: int) -> None:
    with _FAILED_ADDRS_LOCK:
        _FAILED_ADDRS.pop((addr, port), None)


def _order_connect_candidates(addrs: tuple[str, ...], port: int) -> list[str]:
    v6 = [addr for addr in addrs if ":" in addr]
    v4 = [addr for addr in addrs if ":" not in addr]
    interleaved: list[str] = []
    i = 0
    while i < len(v6) or i < len(v4):
        if i < len(v6):
            interleaved.append(v6[i])
        if i < len(v4):
            interleaved.append(v4[i])
        i += 1

    now = time.monotonic()
    healthy: list[str] = []
    failed: list[str] = []
    with _FAILED_ADDRS_LOCK:
        for addr in interleaved:
            key = (addr, port)
            exp = _FAILED_ADDRS.get(key)
            if exp is not None:
                if exp > now:
                    failed.append(addr)
                    continue
                del _FAILED_ADDRS[key]
            healthy.append(addr)
    return healthy + failed


def _apply_tcp_nodelay(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError as e:
        if e.errno != errno.ENOPROTOOPT:
            _abort_socket(sock)
            raise


def _connect_pinned_with_addr(
    addrs: tuple[str, ...],
    port: int,
    timeout: float = _CONNECT_TIMEOUT,
) -> tuple[socket.socket, str]:
    """Open a TCP socket directly to one of the already-validated public IP addresses."""
    if not addrs:
        raise OSError("no addresses to connect")

    if len(addrs) == 1:
        addr = addrs[0]
        try:
            sock = socket.create_connection((addr, port), timeout=timeout)
            _apply_tcp_nodelay(sock)
            _clear_connect_failure(addr, port)
            return sock, addr
        except OSError:
            _record_connect_failure(addr, port)
            raise

    candidates = _order_connect_candidates(addrs, port)
    deadline = time.monotonic() + timeout
    done_cond = threading.Condition()
    winner: socket.socket | None = None
    winner_index: int | None = None
    last_err: OSError | None = None
    completed_attempts = 0
    cancelled = False
    attempt_failed = [False] * len(candidates)

    def _attempt(idx: int, addr: str, attempt_timeout: float) -> None:
        nonlocal winner, winner_index, last_err, completed_attempts
        sock: socket.socket | None = None
        err: OSError | None = None
        try:
            sock = socket.create_connection((addr, port), timeout=attempt_timeout)
            _apply_tcp_nodelay(sock)
        except OSError as e:
            sock = None
            err = e

        should_close = False
        won = False
        with done_cond:
            completed_attempts += 1
            if sock is not None:
                if winner is None and not cancelled:
                    winner = sock
                    winner_index = idx
                    won = True
                    done_cond.notify_all()
                else:
                    should_close = True
            else:
                attempt_failed[idx] = True
                if err is not None:
                    last_err = err
                done_cond.notify_all()

        if should_close and sock is not None:
            _abort_socket(sock)
        elif won:
            _clear_connect_failure(addr, port)
        elif err is not None:
            _record_connect_failure(addr, port)

    launched = 0
    for idx, addr in enumerate(candidates):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        t = threading.Thread(
            target=_attempt,
            args=(idx, addr, remaining),
            name=f"bvd-connect-{idx}",
            daemon=True,
        )
        t.start()
        launched += 1

        if idx + 1 < len(candidates):
            stagger_deadline = min(deadline, time.monotonic() + _CONNECT_STAGGER_DELAY)
            with done_cond:
                while winner is None and not attempt_failed[idx]:
                    wait_for = stagger_deadline - time.monotonic()
                    if wait_for <= 0:
                        break
                    done_cond.wait(timeout=wait_for)
                if winner is not None:
                    break

    with done_cond:
        while winner is None and completed_attempts < launched:
            wait_for = deadline - time.monotonic()
            if wait_for <= 0:
                break
            done_cond.wait(timeout=wait_for)
        cancelled = True
        result_sock = winner
        result_idx = winner_index
        final_err = last_err

    if result_sock is not None:
        if result_idx is not None:
            for failed_idx in range(result_idx):
                _record_connect_failure(candidates[failed_idx], port)
            return result_sock, candidates[result_idx]
        return result_sock, candidates[0]

    for failed_idx in range(launched):
        _record_connect_failure(candidates[failed_idx], port)
    if final_err is not None:
        raise final_err
    raise TimeoutError(f"timed out connecting to {candidates!r} on port {port}")


def _connect_pinned(addrs: tuple[str, ...], port: int, timeout: float = _CONNECT_TIMEOUT) -> socket.socket:
    """Open a TCP socket directly to one of the already-validated public IP addresses."""
    sock, _addr = _connect_pinned_with_addr(addrs, port, timeout=timeout)
    return sock


class _PinnedUpstreamHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, *, pinned_addrs: tuple[str, ...], timeout: float = _CONNECT_TIMEOUT):
        self._pinned_addrs = pinned_addrs
        self.connected_addr: str | None = None
        super().__init__(host, port, timeout=timeout)

    def connect(self) -> None:
        self.sock, self.connected_addr = _connect_pinned_with_addr(
            self._pinned_addrs,
            self.port,
            timeout=self.timeout,
        )


class _PooledUpstream(NamedTuple):
    conn: _PinnedUpstreamHTTPConnection
    addr: str
    expires_at: float


def _is_idle_socket_alive(sock: socket.socket) -> bool:
    """Return True if an idle TCP socket has no EOF/error or unsolicited buffered bytes."""
    try:
        if sock.fileno() < 0:
            return False
    except OSError:
        return False

    prev_timeout = sock.gettimeout()
    try:
        sock.setblocking(False)
        # EOF (b"") means peer closed; non-empty bytes mean unsolicited data/desync.
        sock.recv(1, socket.MSG_PEEK)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        try:
            sock.settimeout(prev_timeout)
        except OSError:
            pass


def _parse_connect_target(authority: str) -> tuple[str, int, str]:
    """Parse CONNECT host:port authority. Returns (host, port, canonical_https_url) or raises ValueError."""
    if not authority or any(ch in authority for ch in ("/", "?", "#", "@", " ", "\t", "\r", "\n")):
        raise ValueError("invalid CONNECT target")
    if authority.startswith("["):
        end = authority.find("]")
        if end == -1 or end + 1 >= len(authority) or authority[end + 1] != ":":
            raise ValueError("invalid IPv6 CONNECT target")
        host = authority[1:end]
        port_str = authority[end + 2:]
    else:
        if authority.count(":") != 1:
            raise ValueError("CONNECT target must include host:port")
        host, port_str = authority.split(":", 1)
    if not host or not port_str.isdigit():
        raise ValueError("invalid CONNECT host or port")
    port = int(port_str)
    if not (1 <= port <= 65535):
        raise ValueError("CONNECT port out of range")
    url_host = f"[{host}]" if ":" in host else host
    return host, port, f"https://{url_host}:{port}"


def _connection_header_tokens(headers: Mapping[str, str]) -> set[str]:
    tokens: set[str] = set()
    for header_name in ("Connection", "Proxy-Connection"):
        for value in headers.get_all(header_name, []) if hasattr(headers, "get_all") else [headers.get(header_name, "")]:
            if not value:
                continue
            for item in value.split(","):
                token = item.strip().lower()
                if token:
                    tokens.add(token)
    return tokens


class _GuardingProxyServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(
        self,
        server_address,
        handler_cls,
        *,
        expected_auth: bytes,
        max_connections: int | None = None,
    ):
        self.expected_auth = expected_auth
        self._sockets_lock = threading.Lock()
        self._active_sockets: set[socket.socket] = set()
        self._upstream_pool: OrderedDict[tuple[str, int], list[_PooledUpstream]] = OrderedDict()
        self._closed = False
        limit = _MAX_CONCURRENT_CONNECTIONS if max_connections is None else max_connections
        self._conn_semaphore = threading.BoundedSemaphore(max(1, limit))
        super().__init__(server_address, handler_cls)

    @staticmethod
    def _reject_overloaded(request: socket.socket) -> None:
        try:
            request.setblocking(False)
            request.send(_OVERLOADED_RESPONSE)
        except OSError:
            pass

    def process_request(self, request, client_address) -> None:
        if not self._conn_semaphore.acquire(blocking=False):
            self._reject_overloaded(request)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._conn_semaphore.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_semaphore.release()

    def register_socket(self, sock: socket.socket) -> bool:
        with self._sockets_lock:
            if self._closed:
                return False
            self._active_sockets.add(sock)
            return True

    def unregister_socket(self, sock: socket.socket) -> None:
        with self._sockets_lock:
            self._active_sockets.discard(sock)

    def _discard_pooled_locked(self, entry: _PooledUpstream, to_close: list[_PinnedUpstreamHTTPConnection]) -> None:
        if entry.conn.sock is not None:
            self._active_sockets.discard(entry.conn.sock)
        to_close.append(entry.conn)

    def _close_conns(self, conns: list[_PinnedUpstreamHTTPConnection]) -> None:
        for conn in conns:
            sock = conn.sock
            if sock is not None:
                _abort_socket(sock)
            try:
                conn.close()
            except OSError:
                pass

    def acquire_upstream(
        self,
        host: str,
        port: int,
        allowed_addrs: tuple[str, ...],
    ) -> _PinnedUpstreamHTTPConnection | None:
        key = (host.lower(), port)
        allowed = set(allowed_addrs)
        while True:
            now = time.monotonic()
            candidate: _PinnedUpstreamHTTPConnection | None = None
            to_close: list[_PinnedUpstreamHTTPConnection] = []
            with self._sockets_lock:
                if self._closed:
                    return None
                bucket = self._upstream_pool.get(key)
                if bucket:
                    kept: list[_PooledUpstream] = []
                    for entry in bucket:
                        if entry.expires_at <= now or entry.addr not in allowed or entry.conn.sock is None:
                            self._discard_pooled_locked(entry, to_close)
                        else:
                            kept.append(entry)
                    if kept:
                        candidate = kept.pop().conn
                    if kept:
                        self._upstream_pool[key] = kept
                        self._upstream_pool.move_to_end(key)
                    else:
                        self._upstream_pool.pop(key, None)

            if to_close:
                self._close_conns(to_close)

            if candidate is None:
                return None

            if candidate.sock is not None and _is_idle_socket_alive(candidate.sock):
                return candidate

            if candidate.sock is not None:
                self.unregister_socket(candidate.sock)
            self._close_conns([candidate])

    def release_upstream(self, host: str, port: int, conn: _PinnedUpstreamHTTPConnection) -> None:
        sock = conn.sock
        addr = conn.connected_addr
        if sock is None or addr is None:
            if sock is not None:
                self.unregister_socket(sock)
            self._close_conns([conn])
            return

        key = (host.lower(), port)
        now = time.monotonic()
        to_close: list[_PinnedUpstreamHTTPConnection] = []
        with self._sockets_lock:
            if self._closed or sock not in self._active_sockets:
                self._active_sockets.discard(sock)
                to_close.append(conn)
            else:
                # Purge expired idle entries first.
                empty_keys: list[tuple[str, int]] = []
                for k, bucket in self._upstream_pool.items():
                    alive = []
                    for entry in bucket:
                        if entry.expires_at <= now or entry.conn.sock is None:
                            self._discard_pooled_locked(entry, to_close)
                        else:
                            alive.append(entry)
                    if alive:
                        self._upstream_pool[k] = alive
                    else:
                        empty_keys.append(k)
                for k in empty_keys:
                    del self._upstream_pool[k]

                bucket = self._upstream_pool.setdefault(key, [])
                while len(bucket) >= _UPSTREAM_POOL_MAX_PER_HOST:
                    self._discard_pooled_locked(bucket.pop(0), to_close)

                total = sum(len(b) for b in self._upstream_pool.values())
                while total >= _UPSTREAM_POOL_MAX_TOTAL and self._upstream_pool:
                    oldest_key, oldest_bucket = next(iter(self._upstream_pool.items()))
                    self._discard_pooled_locked(oldest_bucket.pop(0), to_close)
                    total -= 1
                    if not oldest_bucket:
                        del self._upstream_pool[oldest_key]
                        if oldest_key == key:
                            bucket = self._upstream_pool.setdefault(key, [])

                bucket.append(_PooledUpstream(conn=conn, addr=addr, expires_at=now + _UPSTREAM_POOL_IDLE_TIMEOUT))
                self._upstream_pool.move_to_end(key)

        if to_close:
            self._close_conns(to_close)

    def close_active_sockets(self) -> None:
        with self._sockets_lock:
            self._closed = True
            sockets = list(self._active_sockets)
            self._active_sockets.clear()
            pooled_conns = [entry.conn for bucket in self._upstream_pool.values() for entry in bucket]
            self._upstream_pool.clear()
        for sock in sockets:
            _abort_socket(sock)
        for conn in pooled_conns:
            try:
                conn.close()
            except OSError:
                pass


class _GuardingProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    rbufsize = -1  # Buffer header/chunk reads; do_CONNECT drains any buffered bytes before raw relay.
    timeout = _CLIENT_HEADER_TIMEOUT
    disable_nagle_algorithm = True

    def setup(self) -> None:
        super().setup()
        # Tracked from the start so close() also drops idle and unauthenticated clients.
        self._registered = self.server.register_socket(self.connection)

    def handle(self) -> None:
        if self._registered:
            super().handle()

    def finish(self) -> None:
        try:
            super().finish()
        finally:
            self.server.unregister_socket(self.connection)

    def _read_exact(self, size: int) -> bytes:
        """Read up to size bytes from self.rfile, looping until size bytes are read or EOF is reached."""
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = self.rfile.read(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _drain_rfile_buffer(self) -> bytes:
        """Drain any bytes already buffered in self.rfile without blocking on self.connection."""
        if not isinstance(self.rfile, io.BufferedReader):
            return b""
        prev_timeout = self.connection.gettimeout()
        self.connection.setblocking(False)
        try:
            return self.rfile.read1()
        except BlockingIOError:
            return b""
        finally:
            self.connection.settimeout(prev_timeout)

    def log_message(self, format: str, *args) -> None:
        # Never log proxy credentials, cookies, or request details to stderr.
        return

    def _send_plain(self, code: int, reason: str, body: str = "", extra_headers: dict[str, str] | None = None) -> None:
        payload = body.encode("utf-8")
        self.send_response(code, reason)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if payload and self.command != "HEAD":
            self.wfile.write(payload)
        self.close_connection = True

    def _authenticate(self) -> bool:
        header = self.headers.get("Proxy-Authorization")
        if header:
            parts = header.strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "basic":
                try:
                    decoded = base64.b64decode(parts[1].strip(), validate=True)
                except (ValueError, binascii.Error):
                    decoded = b""
                if hmac.compare_digest(decoded, self.server.expected_auth):
                    return True
        self._send_plain(
            407,
            "Proxy Authentication Required",
            "Proxy authentication required",
            {"Proxy-Authenticate": 'Basic realm="bvd-proxy"'},
        )
        return False

    def do_CONNECT(self) -> None:
        if not self._authenticate():
            return
        try:
            _host, port, target_url = _parse_connect_target(self.path)
        except ValueError as e:
            self._send_plain(400, "Bad Request", str(e))
            return

        try:
            addrs = netguard.validate_public_url(target_url)
        except ValueError as e:
            self._send_plain(403, "Forbidden", str(e))
            return

        try:
            upstream = _connect_pinned(addrs, port, timeout=_CONNECT_TIMEOUT)
        except OSError:
            self._send_plain(502, "Bad Gateway", "Upstream connection failed")
            return

        if not self.server.register_socket(upstream):
            _abort_socket(upstream)
            self.close_connection = True
            return

        try:
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self.wfile.flush()
            buffered = self._drain_rfile_buffer()
            self._relay_tunnel(self.connection, upstream, initial_client_data=buffered)
        except OSError:
            pass
        finally:
            self.server.unregister_socket(upstream)
            _abort_socket(upstream)
            self.close_connection = True

    def _relay_tunnel(
        self,
        client_sock: socket.socket,
        upstream_sock: socket.socket,
        initial_client_data: bytes = b"",
    ) -> None:
        client_sock.settimeout(_TUNNEL_IDLE_TIMEOUT)
        upstream_sock.settimeout(_TUNNEL_IDLE_TIMEOUT)
        if initial_client_data:
            try:
                upstream_sock.sendall(initial_client_data)
            except OSError:
                return
        peers = {client_sock: upstream_sock, upstream_sock: client_sock}
        sel = selectors.DefaultSelector()
        try:
            sel.register(client_sock, selectors.EVENT_READ)
            sel.register(upstream_sock, selectors.EVENT_READ)
            while sel.get_map():
                events = sel.select(timeout=_TUNNEL_IDLE_TIMEOUT)
                if not events:
                    return
                for key, _ in events:
                    src = key.fileobj
                    dst = peers[src]
                    try:
                        data = src.recv(_RELAY_CHUNK_BYTES)
                    except OSError:
                        return
                    if not data:
                        sel.unregister(src)
                        try:
                            dst.shutdown(socket.SHUT_WR)
                        except OSError:
                            return
                        continue
                    try:
                        dst.sendall(data)
                    except OSError:
                        return
        finally:
            sel.close()

    def _read_request_body(self) -> bytes | None:
        transfer_encoding = self.headers.get("Transfer-Encoding", "")
        if "chunked" in transfer_encoding.lower():
            chunks: list[bytes] = []
            total_bytes = 0
            while True:
                line = self.rfile.readline(_MAX_CHUNK_LINE_BYTES + 1)
                if not line:
                    raise ValueError("incomplete chunked request")
                if len(line) > _MAX_CHUNK_LINE_BYTES:
                    raise ValueError("chunk size line too long")
                size_str = line.split(b";", 1)[0].strip()
                size = int(size_str, 16)
                if size < 0:
                    raise ValueError("negative chunk size")
                if size == 0:
                    # Drain trailer headers until blank line.
                    while True:
                        trailer = self.rfile.readline(_MAX_CHUNK_LINE_BYTES + 1)
                        if len(trailer) > _MAX_CHUNK_LINE_BYTES:
                            raise ValueError("chunk trailer line too long")
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                if size > _MAX_REQUEST_BODY_BYTES - total_bytes:
                    raise _PayloadTooLargeError("Request body too large")
                data = self._read_exact(size)
                if len(data) != size:
                    raise ValueError("truncated chunked request")
                chunks.append(data)
                total_bytes += size
                crlf = self._read_exact(2)
                if crlf != b"\r\n":
                    raise ValueError("malformed chunk terminator")
            return b"".join(chunks)

        length_hdr = self.headers.get("Content-Length")
        if length_hdr is None:
            return None
        length = int(length_hdr)
        if length < 0:
            raise ValueError("negative Content-Length")
        if length > _MAX_REQUEST_BODY_BYTES:
            raise _PayloadTooLargeError("Request body too large")
        if length == 0:
            return b""
        data = self._read_exact(length)
        if len(data) != length:
            raise ValueError("truncated request body")
        return data

    def _discard_upstream(self, conn: _PinnedUpstreamHTTPConnection) -> None:
        if conn.sock is not None:
            self.server.unregister_socket(conn.sock)
        conn.close()

    def _handle_http(self) -> None:
        self._headers_sent = False
        if not self._authenticate():
            return

        parsed = urllib.parse.urlsplit(self.path)
        if not parsed.scheme:
            self._send_plain(400, "Bad Request", "Proxy requires an absolute URI")
            return

        try:
            addrs = netguard.validate_public_url(self.path)
        except ValueError as e:
            self._send_plain(403, "Forbidden", str(e))
            return

        if parsed.scheme != "http" or not parsed.netloc:
            self._send_plain(403, "Forbidden", "Use CONNECT for HTTPS requests")
            return

        try:
            body = self._read_request_body()
        except _PayloadTooLargeError as e:
            self._send_plain(413, "Content Too Large", str(e))
            return
        except ValueError as e:
            self._send_plain(400, "Bad Request", str(e))
            return

        port = parsed.port or 80
        host = parsed.hostname or ""
        target_path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")

        req_conn_tokens = _connection_header_tokens(self.headers)
        hop_by_hop = _HOP_BY_HOP_HEADERS | req_conn_tokens
        out_headers: list[tuple[str, str]] = []
        has_host = False
        for name, value in self.headers.items():
            lower = name.lower()
            if lower in hop_by_hop:
                continue
            if lower == "host":
                has_host = True
            if lower == "content-length" and body is not None:
                continue
            out_headers.append((name, value))
        if not has_host:
            out_headers.append(("Host", parsed.netloc))
        if body is not None:
            out_headers.append(("Content-Length", str(len(body))))
        out_headers.append(("Connection", "keep-alive"))

        client_wants_keepalive = (
            ("close" not in req_conn_tokens)
            if self.request_version >= "HTTP/1.1"
            else ("keep-alive" in req_conn_tokens and "close" not in req_conn_tokens)
        )

        conn: _PinnedUpstreamHTTPConnection | None = self.server.acquire_upstream(host, port, addrs)
        reused = conn is not None
        keep_client_alive = False
        try:
            while True:
                if conn is None:
                    conn = _PinnedUpstreamHTTPConnection(host, port, pinned_addrs=addrs, timeout=_CONNECT_TIMEOUT)
                    conn.connect()
                    if conn.sock is not None and not self.server.register_socket(conn.sock):
                        conn.close()
                        conn = None
                        self.close_connection = True
                        return
                # The connect timeout is too tight for a slow origin mid-body; the client may also
                # take a while to drain a large response.
                conn.sock.settimeout(_UPSTREAM_READ_TIMEOUT)
                self.connection.settimeout(_TUNNEL_IDLE_TIMEOUT)
                try:
                    conn.putrequest(self.command, target_path, skip_host=True, skip_accept_encoding=True)
                    for name, value in out_headers:
                        conn.putheader(name, value)
                    conn.endheaders(body)
                    resp = conn.getresponse()
                    break
                except (OSError, http.client.HTTPException):
                    self._discard_upstream(conn)
                    conn = None
                    if reused and self.command in _IDEMPOTENT_METHODS:
                        reused = False
                        continue
                    raise

            has_body = self.command != "HEAD" and resp.status not in (204, 304) and not (100 <= resp.status < 200)
            content_length = resp.getheader("Content-Length")
            # Without a Content-Length the client could not tell a cut-off body from a complete
            # one on a close-delimited reply, so re-frame it as chunked: the terminating chunk
            # is only sent once the upstream body has been read to its end.
            rechunk = has_body and content_length is None and self.request_version != "HTTP/1.0"
            response_self_delimited = (
                not (100 <= resp.status < 200)
                and (not has_body or content_length is not None or rechunk)
            )
            keep_client_alive = client_wants_keepalive and response_self_delimited

            self.send_response(resp.status, resp.reason)
            resp_conn_tokens = _connection_header_tokens(resp.headers)
            resp_hop_by_hop = _HOP_BY_HOP_HEADERS | resp_conn_tokens
            for name, value in resp.getheaders():
                if name.lower() in resp_hop_by_hop:
                    continue
                self.send_header(name, value)
            if rechunk:
                self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "keep-alive" if keep_client_alive else "close")
            self.end_headers()

            if has_body:
                while True:
                    chunk = resp.read(_RELAY_CHUNK_BYTES)
                    if not chunk:
                        break
                    if rechunk:
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    else:
                        self.wfile.write(chunk)
                if not resp.chunked and resp.length not in (None, 0):
                    raise http.client.IncompleteRead(b"", resp.length)
                if rechunk:
                    self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

            can_pool_upstream = (
                conn is not None
                and conn.sock is not None
                and not resp.will_close
                and "close" not in resp_conn_tokens
                and resp.isclosed()
                and not (100 <= resp.status < 200)
            )
            if can_pool_upstream:
                self.server.release_upstream(host, port, conn)
                conn = None

            if keep_client_alive:
                self.close_connection = False
                self.connection.settimeout(_CLIENT_HEADER_TIMEOUT)
            else:
                self.close_connection = True
        except (OSError, http.client.HTTPException):
            # Covers refused/reset/timed-out upstreams and malformed or truncated replies.
            self.close_connection = True
            if not self._headers_sent:
                try:
                    self._send_plain(502, "Bad Gateway", "Upstream request failed")
                except OSError:
                    pass
            else:
                # Headers are already out: drop the connection so the client sees a short body
                # (missing bytes or no terminating chunk) instead of a clean end.
                _abort_socket(self.connection)
        finally:
            if conn is not None:
                self._discard_upstream(conn)

    def end_headers(self) -> None:
        self._headers_sent = True
        super().end_headers()

    do_GET = _handle_http
    do_HEAD = _handle_http
    do_POST = _handle_http
    do_PUT = _handle_http
    do_DELETE = _handle_http
    do_OPTIONS = _handle_http
    do_PATCH = _handle_http


class SSRFGuardProxy:
    """In-process local HTTP/HTTPS CONNECT proxy bound to 127.0.0.1 with per-instance auth."""

    def __init__(self) -> None:
        self._username = "bvd"
        self._password = secrets.token_hex(24)
        expected_auth = f"{self._username}:{self._password}".encode("ascii")
        self._server = _GuardingProxyServer(("127.0.0.1", 0), _GuardingProxyHandler, expected_auth=expected_auth)
        self.host, self.port = self._server.server_address
        self.url = f"http://{self._username}:{self._password}@{self.host}:{self.port}"
        self._closed = False
        self._close_lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": _SERVER_POLL_INTERVAL},
            name="ssrf-proxy",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._server.close_active_sockets()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)

    def __enter__(self) -> "SSRFGuardProxy":
        return self

    def __exit__(self, *args) -> None:
        self.close()
