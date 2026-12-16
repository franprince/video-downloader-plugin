"""SSRF-guarded thumbnail fetcher: DNS-pinned, cookieless, redirect-validated, size-capped."""

import base64
import string
import http.client
import select
import selectors
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
from collections import OrderedDict
from typing import NamedTuple

from .http_fetch import _get_default_https_context, _PinnedHTTPConnection, _PinnedHTTPSConnection
from .netguard import validate_public_url

ALLOWED_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
_CONTENT_TYPE_ALIASES = {"image/jpg": "image/jpeg"}

# 512 KiB raw -> ~683 KiB base64, comfortably below framing.MAX_OUTGOING (1 MiB).
MAX_THUMBNAIL_BYTES = 512 * 1024
MAX_REDIRECTS = 3
DEFAULT_TIMEOUT = 5.0
_READ_CHUNK_BYTES = 16 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_ACCEPT_HEADER = "image/webp,image/png,image/jpeg,image/gif"

_POOL_IDLE_TIMEOUT = 30.0
_POOL_MAX_PER_HOST = 8
_POOL_MAX_TOTAL = 32

_PoolKey = tuple[str, str, int, int]
_PinnedConn = _PinnedHTTPConnection | _PinnedHTTPSConnection


class _PooledThumbnailConnection(NamedTuple):
    conn: _PinnedConn
    addr: str
    expires_at: float


def _user_agent() -> str:
    try:
        from yt_dlp.utils.networking import std_headers
        return std_headers["User-Agent"]
    except (ImportError, KeyError):
        return "Mozilla/5.0"


_REQUEST_HEADERS: tuple[tuple[str, str], ...] | None = None
_REQUEST_HEADERS_LOCK = threading.Lock()


def _request_headers() -> tuple[tuple[str, str], ...]:
    # Image CDNs (e.g. Wikimedia) refuse the default "Python-urllib" agent; use yt-dlp's browser UA.
    return (
        ("User-Agent", _user_agent()),
        ("Accept", _ACCEPT_HEADER),
        ("Connection", "keep-alive"),
    )


def _get_request_headers() -> tuple[tuple[str, str], ...]:
    global _REQUEST_HEADERS
    headers = _REQUEST_HEADERS
    if headers is not None:
        return headers
    with _REQUEST_HEADERS_LOCK:
        headers = _REQUEST_HEADERS
        if headers is None:
            headers = _request_headers()
            _REQUEST_HEADERS = headers
        return headers


def _close_connection(conn: _PinnedConn | None) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except OSError:
        pass


def _is_socket_readable(sock: socket.socket) -> bool:
    if hasattr(select, "poll"):
        poller = select.poll()
        poller.register(sock, select.POLLIN | select.POLLERR | select.POLLHUP)
        return bool(poller.poll(0))
    with selectors.DefaultSelector() as selector:
        selector.register(sock, selectors.EVENT_READ)
        return bool(selector.select(timeout=0))


def _is_idle_socket_alive(sock: socket.socket) -> bool:
    """Return True if an idle TCP or TLS socket has no EOF/error or unsolicited buffered bytes."""
    try:
        if sock.fileno() < 0:
            return False
    except OSError:
        return False

    if isinstance(sock, ssl.SSLSocket):
        try:
            if sock.pending() > 0:
                return False
        except OSError:
            return False

    try:
        readable = _is_socket_readable(sock)
    except (OSError, ValueError):
        return False

    if not readable:
        return True

    if isinstance(sock, ssl.SSLSocket):
        # TLS 1.3 peers can send post-handshake NewSessionTicket records while idle.
        # Probe with a non-blocking recv(1) (never MSG_PEEK on SSLSocket): SSLWantReadError
        # means only control records were processed and the connection is still healthy.
        prev_timeout = sock.gettimeout()
        try:
            sock.setblocking(False)
            sock.recv(1)
            return False
        except (ssl.SSLWantReadError, BlockingIOError):
            return True
        except OSError:
            return False
        finally:
            try:
                sock.settimeout(prev_timeout)
            except OSError:
                pass

    return False


class _ThumbnailConnectionPool:
    def __init__(
        self,
        *,
        max_per_host: int = _POOL_MAX_PER_HOST,
        max_total: int = _POOL_MAX_TOTAL,
        idle_timeout: float = _POOL_IDLE_TIMEOUT,
    ) -> None:
        self._max_per_host = max_per_host
        self._max_total = max_total
        self._idle_timeout = idle_timeout
        self._lock = threading.Lock()
        self._pool: OrderedDict[_PoolKey, list[_PooledThumbnailConnection]] = OrderedDict()

    @staticmethod
    def _key(scheme: str, host: str, port: int, ssl_context: ssl.SSLContext | None) -> _PoolKey:
        return (scheme, host.lower(), port, id(ssl_context))

    @staticmethod
    def _close_all(conns: list[_PinnedConn]) -> None:
        for conn in conns:
            _close_connection(conn)

    def acquire(
        self,
        scheme: str,
        host: str,
        port: int,
        ssl_context: ssl.SSLContext | None,
        allowed_addrs: tuple[str, ...],
    ) -> _PinnedConn | None:
        key = self._key(scheme, host, port, ssl_context)
        allowed = set(allowed_addrs)
        while True:
            now = time.monotonic()
            candidate: _PinnedConn | None = None
            to_close: list[_PinnedConn] = []
            with self._lock:
                bucket = self._pool.get(key)
                if bucket:
                    kept: list[_PooledThumbnailConnection] = []
                    for entry in bucket:
                        if entry.expires_at <= now or entry.addr not in allowed or entry.conn.sock is None:
                            to_close.append(entry.conn)
                        else:
                            kept.append(entry)
                    if kept:
                        candidate = kept.pop().conn
                    if kept:
                        self._pool[key] = kept
                        self._pool.move_to_end(key)
                    else:
                        self._pool.pop(key, None)

            if to_close:
                self._close_all(to_close)

            if candidate is None:
                return None

            if candidate.sock is not None and _is_idle_socket_alive(candidate.sock):
                return candidate

            _close_connection(candidate)

    def release(
        self,
        scheme: str,
        host: str,
        port: int,
        ssl_context: ssl.SSLContext | None,
        conn: _PinnedConn,
    ) -> None:
        sock = conn.sock
        addr = conn.connected_addr
        if sock is None or addr is None:
            _close_connection(conn)
            return

        key = self._key(scheme, host, port, ssl_context)
        now = time.monotonic()
        to_close: list[_PinnedConn] = []
        with self._lock:
            empty_keys: list[_PoolKey] = []
            for k, bucket in self._pool.items():
                alive: list[_PooledThumbnailConnection] = []
                for entry in bucket:
                    if entry.expires_at <= now or entry.conn.sock is None:
                        to_close.append(entry.conn)
                    else:
                        alive.append(entry)
                if alive:
                    self._pool[k] = alive
                else:
                    empty_keys.append(k)
            for k in empty_keys:
                del self._pool[k]

            bucket = self._pool.setdefault(key, [])
            while len(bucket) >= self._max_per_host:
                to_close.append(bucket.pop(0).conn)

            total = sum(len(b) for b in self._pool.values())
            while total >= self._max_total and self._pool:
                oldest_key, oldest_bucket = next(iter(self._pool.items()))
                to_close.append(oldest_bucket.pop(0).conn)
                total -= 1
                if not oldest_bucket:
                    del self._pool[oldest_key]
                    if oldest_key == key:
                        bucket = self._pool.setdefault(key, [])

            bucket.append(
                _PooledThumbnailConnection(
                    conn=conn,
                    addr=addr,
                    expires_at=now + self._idle_timeout,
                )
            )
            self._pool.move_to_end(key)

        if to_close:
            self._close_all(to_close)

    def close_all(self) -> None:
        with self._lock:
            conns = [entry.conn for bucket in self._pool.values() for entry in bucket]
            self._pool.clear()
        if conns:
            self._close_all(conns)


_THUMBNAIL_POOL = _ThumbnailConnectionPool()


def close_thumbnail_pool() -> None:
    """Close all idle pooled thumbnail connections."""
    _THUMBNAIL_POOL.close_all()


def _connection_header_tokens(headers) -> set[str]:
    tokens: set[str] = set()
    values = headers.get_all("Connection", []) if hasattr(headers, "get_all") else [headers.get("Connection", "")]
    for value in values:
        if not value:
            continue
        for item in value.split(","):
            token = item.strip().lower()
            if token:
                tokens.add(token)
    return tokens


def _can_reuse_connection(conn: _PinnedConn | None, resp: http.client.HTTPResponse) -> bool:
    if conn is None or conn.sock is None or conn.connected_addr is None:
        return False
    if resp.will_close or not resp.isclosed():
        return False
    if not resp.chunked and resp.length not in (None, 0):
        return False
    if "close" in _connection_header_tokens(resp.headers):
        return False
    return True


def _parse_allowed_content_type(raw_header: str | None) -> str:
    if not raw_header or not isinstance(raw_header, str):
        raise ValueError("missing Content-Type header")
    media_type = raw_header.split(";", 1)[0].strip().lower()
    media_type = _CONTENT_TYPE_ALIASES.get(media_type, media_type)
    if media_type not in ALLOWED_CONTENT_TYPES:
        raise ValueError(f"unsupported thumbnail Content-Type: {media_type or 'empty'}")
    return media_type


def fetch_thumbnail(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_THUMBNAIL_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    pinned_addrs: tuple[str, ...] | None = None,
) -> str:
    """Fetch a public thumbnail URL without cookies/credentials and return a data:image/... URI."""
    addrs = validate_public_url(url, pinned_addrs=pinned_addrs)
    current_url = url
    hops = 0
    headers = _get_request_headers()

    while True:
        parsed = urllib.parse.urlsplit(current_url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        assert host is not None
        port = parsed.port or (443 if scheme == "https" else 80)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        ssl_context = _get_default_https_context() if scheme == "https" else None
        conn = _THUMBNAIL_POOL.acquire(scheme, host, port, ssl_context, addrs)
        reused = conn is not None

        try:
            while True:
                if conn is None:
                    if scheme == "https":
                        conn = _PinnedHTTPSConnection(
                            host,
                            port,
                            timeout=timeout,
                            context=ssl_context,
                            pinned_addrs=addrs,
                        )
                    else:
                        conn = _PinnedHTTPConnection(
                            host,
                            port,
                            timeout=timeout,
                            pinned_addrs=addrs,
                        )
                    conn.connect()
                try:
                    conn.timeout = timeout
                    if conn.sock is not None:
                        conn.sock.settimeout(timeout)
                    conn.putrequest("GET", target)
                    for name, value in headers:
                        conn.putheader(name, value)
                    conn.endheaders()
                    resp = conn.getresponse()
                    break
                except (OSError, http.client.HTTPException):
                    _close_connection(conn)
                    conn = None
                    if reused:
                        reused = False
                        continue
                    raise

            if resp.status in _REDIRECT_STATUSES:
                location = resp.getheader("Location")
                if not location:
                    raise urllib.error.HTTPError(
                        current_url, resp.status, resp.reason, resp.headers, None
                    )
                if hops >= max_redirects:
                    raise ValueError(f"too many redirects (limit {max_redirects})")
                # Quote the Location as urllib's HTTPRedirectHandler does, so spaces or non-ASCII
                # characters in it don't fail the request line.
                quoted = urllib.parse.quote(location.strip(), encoding="iso-8859-1", safe=string.punctuation)
                next_url = urllib.parse.urljoin(current_url, quoted)
                next_addrs = validate_public_url(next_url)

                # Drain small redirect bodies so clean keep-alive sockets can return to the pool.
                if not resp.will_close and "close" not in _connection_header_tokens(resp.headers):
                    try:
                        drained = resp.read(_READ_CHUNK_BYTES + 1)
                        if len(drained) <= _READ_CHUNK_BYTES and _can_reuse_connection(conn, resp):
                            _THUMBNAIL_POOL.release(scheme, host, port, ssl_context, conn)
                            conn = None
                    except (OSError, http.client.HTTPException):
                        pass

                current_url = next_url
                addrs = next_addrs
                hops += 1
                continue

            if not (200 <= resp.status < 300):
                raise urllib.error.HTTPError(
                    current_url, resp.status, resp.reason, resp.headers, None
                )

            content_type = _parse_allowed_content_type(resp.headers.get("Content-Type"))
            raw_length = resp.headers.get("Content-Length")
            if raw_length is not None:
                try:
                    declared_length = int(raw_length.strip())
                except ValueError:
                    declared_length = -1
                if declared_length > max_bytes:
                    raise ValueError(
                        f"thumbnail exceeds size limit ({declared_length} > {max_bytes} bytes)"
                    )

            chunks: list[bytes] = []
            total = 0
            while True:
                to_read = min(_READ_CHUNK_BYTES, max_bytes - total + 1)
                chunk = resp.read(to_read)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"thumbnail exceeds size limit ({max_bytes} bytes)")
                chunks.append(chunk)

            if total == 0:
                raise ValueError("empty thumbnail response")

            if _can_reuse_connection(conn, resp):
                _THUMBNAIL_POOL.release(scheme, host, port, ssl_context, conn)
                conn = None

            encoded = base64.b64encode(b"".join(chunks)).decode("ascii")
            return f"data:{content_type};base64,{encoded}"
        finally:
            if conn is not None:
                _close_connection(conn)
