"""Shared DNS-pinned, SSRF-guarded HTTP(S) transport and keep-alive connection pool."""

from collections.abc import Callable, Mapping, Sequence
import http.client
import http.cookiejar
import socket
import ssl
import string
import sys
import threading
from typing import Literal, TypeVar
import urllib.error
import urllib.parse
import urllib.request

from .commands import sanitize_headers_for_target
from .http_pool import (
    _KeepAliveConnectionPool,
    _close_connection,
    _connection_header_tokens,
)
from .netguard import ConnectCancelled, abort_socket, connect_pinned_with_addr, validate_public_url

_POOL_IDLE_TIMEOUT = 30.0
_POOL_MAX_PER_HOST = 8
_POOL_MAX_TOTAL = 32
_READ_CHUNK_BYTES = 16 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CANCEL_POLL_SECONDS = 0.05

_T = TypeVar("_T")


class FetchCancelled(Exception):
    """Raised when an in-flight HTTP fetch is cancelled."""


class _FetchCancelState:
    def __init__(self, cancel_event: threading.Event):
        self.event = cancel_event
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._closed = False
        self._cancelled = False

    def is_cancelled(self) -> bool:
        return self._cancelled or self.event.is_set()

    def check(self) -> None:
        if self.is_cancelled():
            raise FetchCancelled("HTTP fetch cancelled")

    def register_socket(self, sock: socket.socket) -> None:
        close_now = False
        with self._lock:
            if self._closed or self._cancelled or self.event.is_set():
                if self.event.is_set():
                    self._cancelled = True
                close_now = True
            else:
                self._sock = sock
        if close_now:
            abort_socket(sock)
            if self.is_cancelled():
                raise FetchCancelled("HTTP fetch cancelled")

    def cancel_active_socket(self) -> None:
        with self._lock:
            self._cancelled = True
            sock = self._sock
            self._sock = None
        if sock is not None:
            abort_socket(sock)

    def detach_socket(self, sock: socket.socket | None = None) -> bool:
        """Detach sock from cancel watching before pooling; return False if already cancelled."""
        with self._lock:
            if self._cancelled or self.event.is_set():
                self._cancelled = True
                if sock is None or self._sock is sock:
                    self._sock = None
                return False
            if sock is None or self._sock is sock:
                self._sock = None
            return True

    def mark_closed(self) -> None:
        with self._lock:
            self._closed = True
            self._sock = None

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed


def _watch_cancel(cancel_state: _FetchCancelState) -> None:
    while not cancel_state.closed:
        if cancel_state.event.wait(_CANCEL_POLL_SECONDS):
            cancel_state.cancel_active_socket()
            return


class _CookieResponseAdapter:
    def __init__(self, headers):
        self._headers = headers

    def info(self):
        return self._headers


def _noop() -> None:
    pass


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
        self._pool: _KeepAliveConnectionPool[_PoolKey, _PinnedConn] = _KeepAliveConnectionPool(
            max_per_host=max_per_host,
            max_total=max_total,
            idle_timeout=idle_timeout,
            close_conn=_close_connection,
        )

    @staticmethod
    def _key(scheme: str, host: str, port: int, ssl_context: ssl.SSLContext | None) -> _PoolKey:
        return (scheme, host.lower(), port, id(ssl_context))

    def acquire(
        self,
        scheme: str,
        host: str,
        port: int,
        ssl_context: ssl.SSLContext | None,
        allowed_addrs: tuple[str, ...],
    ) -> _PinnedConn | None:
        return self._pool.acquire(self._key(scheme, host, port, ssl_context), allowed_addrs)

    def release(
        self,
        scheme: str,
        host: str,
        port: int,
        ssl_context: ssl.SSLContext | None,
        conn: _PinnedConn,
    ) -> None:
        self._pool.release(self._key(scheme, host, port, ssl_context), conn)

    def close_all(self) -> None:
        self._pool.close_all()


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


def _release_if_clean(
    pool: PinnedConnectionPool,
    scheme: str,
    host: str,
    port: int,
    ssl_context: ssl.SSLContext | None,
    conn: _PinnedConn | None,
    resp: http.client.HTTPResponse,
    cancel_state: _FetchCancelState | None,
    *,
    caller_requested_close: bool,
) -> bool:
    if conn is None or caller_requested_close or not _can_reuse_connection(conn, resp):
        return False
    conn._cancel_state = None
    if cancel_state is not None and not cancel_state.detach_socket(conn.sock):
        return False
    pool.release(scheme, host, port, ssl_context, conn)
    return True


def fetch_pooled_get(
    url: str,
    *,
    pool: PinnedConnectionPool,
    timeout: float,
    max_redirects: int,
    consume: Callable[[http.client.HTTPResponse, str, Callable[[], None]], _T],
    headers: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
    pinned_addrs: tuple[str, ...] | None = None,
    cookie_jar: http.cookiejar.CookieJar | None = None,
    cancel_event: threading.Event | None = None,
    redirect_limit_error: Literal["http_error", "value_error"] = "http_error",
) -> _T:
    """Execute a DNS-pinned, SSRF-guarded HTTP/1.1 GET using the caller's connection pool."""
    if redirect_limit_error not in ("http_error", "value_error"):
        raise ValueError(f"unsupported redirect_limit_error: {redirect_limit_error!r}")
    if cancel_event is not None and cancel_event.is_set():
        raise FetchCancelled("HTTP fetch cancelled")

    addrs = validate_public_url(url, pinned_addrs=pinned_addrs)
    req_headers = dict(headers or ())
    current_url = url
    hops = 0
    cancel_state: _FetchCancelState | None = None
    if cancel_event is not None:
        cancel_state = _FetchCancelState(cancel_event)
        cancel_state.check()
        watcher = threading.Thread(
            target=_watch_cancel,
            args=(cancel_state,),
            name="http-fetch-cancel-watch",
            daemon=True,
        )
        watcher.start()
    check_cancelled = cancel_state.check if cancel_state is not None else _noop

    try:
        while True:
            check_cancelled()

            parsed = urllib.parse.urlsplit(current_url)
            scheme = parsed.scheme.lower()
            host = parsed.hostname
            assert host is not None
            port = parsed.port or (443 if scheme == "https" else 80)
            target = parsed.path or "/"
            if parsed.query:
                target = f"{target}?{parsed.query}"

            hop_headers = dict(req_headers)
            cookie_req = None
            if cookie_jar is not None:
                cookie_req = urllib.request.Request(current_url, headers=dict(hop_headers))
                cookie_jar.add_cookie_header(cookie_req)
                cookie_val = cookie_req.unredirected_hdrs.get("Cookie")
                if cookie_val:
                    hop_headers["Cookie"] = cookie_val

            lower_keys = {k.lower() for k in hop_headers}
            if "connection" not in lower_keys:
                hop_headers["Connection"] = "keep-alive"
            caller_requested_close = "close" in {
                token.strip().lower()
                for k, v in hop_headers.items()
                if k.lower() == "connection"
                for token in str(v).split(",")
                if token.strip()
            }
            skip_host = "host" in lower_keys
            skip_accept_encoding = "accept-encoding" in lower_keys

            ssl_context = _get_default_https_context() if scheme == "https" else None
            conn = pool.acquire(scheme, host, port, ssl_context, addrs)
            reused = conn is not None

            try:
                while True:
                    check_cancelled()
                    if conn is None:
                        if scheme == "https":
                            conn = _PinnedHTTPSConnection(
                                host,
                                port,
                                timeout=timeout,
                                context=ssl_context,
                                pinned_addrs=addrs,
                                cancel_state=cancel_state,
                            )
                        else:
                            conn = _PinnedHTTPConnection(
                                host,
                                port,
                                timeout=timeout,
                                pinned_addrs=addrs,
                                cancel_state=cancel_state,
                            )
                        conn.connect()
                    else:
                        conn._cancel_state = cancel_state
                        if cancel_state is not None and conn.sock is not None:
                            cancel_state.register_socket(conn.sock)
                    try:
                        conn.timeout = timeout
                        if conn.sock is not None:
                            conn.sock.settimeout(timeout)
                        conn.putrequest(
                            "GET",
                            target,
                            skip_host=skip_host,
                            skip_accept_encoding=skip_accept_encoding,
                        )
                        for name, value in hop_headers.items():
                            conn.putheader(name, value)
                        conn.endheaders()
                        resp = conn.getresponse()
                        break
                    except (OSError, http.client.HTTPException) as e:
                        conn._cancel_state = None
                        if cancel_state is not None and conn.sock is not None:
                            cancel_state.detach_socket(conn.sock)
                        _close_connection(conn)
                        conn = None
                        if cancel_state is not None and cancel_state.is_cancelled():
                            raise FetchCancelled("HTTP fetch cancelled") from e
                        # A pooled socket the server already closed fails fast; retry it once on a
                        # fresh connection. A timeout is not that: retrying would double the wait.
                        if reused and not isinstance(e, TimeoutError):
                            reused = False
                            continue
                        raise

                if cookie_jar is not None and cookie_req is not None:
                    cookie_jar.extract_cookies(_CookieResponseAdapter(resp.headers), cookie_req)

                if resp.status in _REDIRECT_STATUSES:
                    location = resp.getheader("Location")
                    if not location:
                        raise urllib.error.HTTPError(
                            current_url, resp.status, resp.reason, resp.headers, None
                        )
                    check_cancelled()
                    if hops >= max_redirects:
                        if redirect_limit_error == "value_error":
                            raise ValueError(f"too many redirects (limit {max_redirects})")
                        raise urllib.error.HTTPError(
                            current_url,
                            resp.status,
                            f"too many redirects (limit {max_redirects})",
                            resp.headers,
                            None,
                        )
                    # Quote the Location as urllib's HTTPRedirectHandler does, so spaces or non-ASCII
                    # characters in it don't fail the request line.
                    quoted = urllib.parse.quote(
                        location.strip(), encoding="iso-8859-1", safe=string.punctuation
                    )
                    next_url = urllib.parse.urljoin(current_url, quoted)
                    next_addrs = validate_public_url(next_url)

                    # Drain small redirect bodies so clean keep-alive sockets can return to the pool.
                    if (
                        not caller_requested_close
                        and not resp.will_close
                        and "close" not in _connection_header_tokens(resp.headers)
                        and (cancel_state is None or not cancel_state.is_cancelled())
                    ):
                        try:
                            drained = resp.read(_READ_CHUNK_BYTES + 1)
                            if len(drained) <= _READ_CHUNK_BYTES and _release_if_clean(
                                pool,
                                scheme,
                                host,
                                port,
                                ssl_context,
                                conn,
                                resp,
                                cancel_state,
                                caller_requested_close=caller_requested_close,
                            ):
                                conn = None
                        except (OSError, http.client.HTTPException) as e:
                            if cancel_state is not None and cancel_state.is_cancelled():
                                raise FetchCancelled("HTTP fetch cancelled") from e

                    req_headers = {k: v for k, v in req_headers.items() if k.lower() != "host"}
                    req_headers = sanitize_headers_for_target(req_headers, current_url, next_url)
                    current_url = next_url
                    addrs = next_addrs
                    hops += 1
                    continue

                if not (200 <= resp.status < 300):
                    raise urllib.error.HTTPError(
                        current_url, resp.status, resp.reason, resp.headers, None
                    )

                check_cancelled()
                result = consume(resp, current_url, check_cancelled)
                check_cancelled()

                if _release_if_clean(
                    pool,
                    scheme,
                    host,
                    port,
                    ssl_context,
                    conn,
                    resp,
                    cancel_state,
                    caller_requested_close=caller_requested_close,
                ):
                    conn = None

                return result
            finally:
                if conn is not None:
                    conn._cancel_state = None
                    if cancel_state is not None and conn.sock is not None:
                        cancel_state.detach_socket(conn.sock)
                    _close_connection(conn)
    except FetchCancelled:
        raise
    except Exception as e:
        if cancel_state is not None and cancel_state.is_cancelled():
            raise FetchCancelled("HTTP fetch cancelled") from e
        raise
    finally:
        if cancel_state is not None:
            cancel_state.mark_closed()
