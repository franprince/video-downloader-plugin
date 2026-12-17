"""Shared DNS-pinned, SSRF-guarded HTTP(S) transport and keep-alive connection pool."""

from collections import OrderedDict
from collections.abc import Iterable
import http.client
import http.cookiejar
import select
import selectors
import socket
import ssl
import sys
import threading
import time
from typing import NamedTuple
import urllib.request

from .netguard import ConnectCancelled, connect_pinned_with_addr, validate_public_url

_DEFAULT_STRIP_REDIRECT_HEADERS = frozenset({"host"})

_POOL_IDLE_TIMEOUT = 30.0
_POOL_MAX_PER_HOST = 8
_POOL_MAX_TOTAL = 32


class FetchCancelled(Exception):
    """Raised when an in-flight HTTP fetch is cancelled."""


class _PinnedConnectionMixin:
    def __init__(
        self,
        host,
        *args,
        pinned_addrs: tuple[str, ...],
        cancel_state=None,
        **kwargs,
    ):
        self._pinned_addrs = pinned_addrs
        self._cancel_state = cancel_state
        self.connected_addr: str | None = None  # the pinned IP the socket reached
        super().__init__(host, *args, **kwargs)

    def connect(self):
        if self._cancel_state is not None:
            self._cancel_state.check()
        sys.audit("http.client.connect", self, self.host, self.port)
        try:
            self.sock, self.connected_addr = connect_pinned_with_addr(
                self._pinned_addrs,
                self.port,
                timeout=self.timeout,
                source_address=self.source_address,
                cancel_event=self._cancel_state.event if self._cancel_state is not None else None,
            )
        except ConnectCancelled as e:
            raise FetchCancelled("HLS fetch cancelled") from e
        if self._cancel_state is not None:
            self._cancel_state.register_socket(self.sock)


class _PinnedHTTPConnection(_PinnedConnectionMixin, http.client.HTTPConnection):
    pass


class _PinnedHTTPSConnection(_PinnedConnectionMixin, http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)
        if self._cancel_state is not None:
            self._cancel_state.register_socket(self.sock)


_PoolKey = tuple[str, str, int, int]
_PinnedConn = _PinnedHTTPConnection | _PinnedHTTPSConnection


class _PooledConnection(NamedTuple):
    conn: _PinnedConn
    addr: str
    expires_at: float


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


class PinnedConnectionPool:
    """Thread-safe DNS-pinned HTTP/1.1 keep-alive connection pool with per-host and total LRU limits."""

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
        self._pool: OrderedDict[_PoolKey, list[_PooledConnection]] = OrderedDict()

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
                    kept: list[_PooledConnection] = []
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
                alive: list[_PooledConnection] = []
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
                _PooledConnection(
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


def _pinned_addrs_for(req) -> tuple[str, ...]:
    return getattr(req, "_bvd_pinned_addrs", None) or validate_public_url(req.full_url)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(
            _PinnedHTTPConnection,
            req,
            pinned_addrs=_pinned_addrs_for(req),
            cancel_state=getattr(req, "_bvd_cancel_state", None),
        )


_DEFAULT_HTTPS_CONTEXT: ssl.SSLContext | None = None
_DEFAULT_HTTPS_CONTEXT_LOCK = threading.Lock()


def _get_default_https_context() -> ssl.SSLContext:
    global _DEFAULT_HTTPS_CONTEXT
    context = _DEFAULT_HTTPS_CONTEXT
    if context is not None:
        return context
    with _DEFAULT_HTTPS_CONTEXT_LOCK:
        context = _DEFAULT_HTTPS_CONTEXT
        if context is None:
            context = http.client._create_https_context(http.client.HTTPSConnection._http_vsn)
            _DEFAULT_HTTPS_CONTEXT = context
        return context


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, debuglevel=0, context=None):
        urllib.request.AbstractHTTPHandler.__init__(self, debuglevel)
        self._context = context

    def https_open(self, req):
        context = self._context if self._context is not None else _get_default_https_context()
        return self.do_open(
            _PinnedHTTPSConnection,
            req,
            context=context,
            pinned_addrs=_pinned_addrs_for(req),
            cancel_state=getattr(req, "_bvd_cancel_state", None),
        )


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(
        self,
        *,
        strip_headers: Iterable[str] = _DEFAULT_STRIP_REDIRECT_HEADERS,
        strip_unredirected_headers: bool = False,
        default_max_redirects: int | None = None,
    ):
        self._strip_headers = frozenset(h.lower() for h in strip_headers)
        self._strip_unredirected_headers = strip_unredirected_headers
        self._default_max_redirects = default_max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        cancel_state = getattr(req, "_bvd_cancel_state", None)
        if cancel_state is not None and cancel_state.is_cancelled():
            fp.close()
            raise FetchCancelled("HLS fetch cancelled")
        max_hops = getattr(req, "_bvd_max_redirects", self._default_max_redirects)
        hops = None
        if max_hops is not None:
            hops = getattr(req, "_bvd_redirect_hops", 0) + 1
            if hops > max_hops:
                fp.close()
                raise ValueError(f"too many redirects (limit {max_hops})")
        try:
            addrs = validate_public_url(newurl)
        except ValueError:
            fp.close()
            raise
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            for k in list(new_req.headers):
                if k.lower() in self._strip_headers:
                    del new_req.headers[k]
            if self._strip_unredirected_headers:
                for k in list(new_req.unredirected_hdrs):
                    if k.lower() in self._strip_headers:
                        del new_req.unredirected_hdrs[k]
            new_req._bvd_pinned_addrs = addrs
            if cancel_state is not None:
                new_req._bvd_cancel_state = cancel_state
            if max_hops is not None:
                new_req._bvd_redirect_hops = hops
                new_req._bvd_max_redirects = max_hops
        return new_req


def build_pinned_opener(
    cookie_jar: http.cookiejar.CookieJar | None = None,
    *,
    user_agent: str | None = None,
    strip_redirect_headers: Iterable[str] = _DEFAULT_STRIP_REDIRECT_HEADERS,
    strip_unredirected_headers: bool = False,
    max_redirects: int | None = None,
) -> urllib.request.OpenerDirector:
    """Build a DNS-pinned, SSRF-guarded urllib OpenerDirector."""
    opener = urllib.request.OpenerDirector()
    handlers: list[urllib.request.BaseHandler] = [
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
        _PublicRedirectHandler(
            strip_headers=strip_redirect_headers,
            strip_unredirected_headers=strip_unredirected_headers,
            default_max_redirects=max_redirects,
        ),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ]
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    for handler in handlers:
        opener.add_handler(handler)
    if user_agent is not None:
        opener.addheaders = [("User-Agent", user_agent)]
    return opener
