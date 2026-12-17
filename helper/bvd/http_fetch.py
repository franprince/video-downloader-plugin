"""Shared DNS-pinned, SSRF-guarded HTTP(S) transport and keep-alive connection pool."""

import http.client
import ssl
import sys
import threading

from .http_pool import (
    _KeepAliveConnectionPool,
    _close_connection,
    _connection_header_tokens,
    _is_idle_socket_alive,  # noqa: F401 - re-exported for thumbnail/tests
)
from .netguard import ConnectCancelled, connect_pinned_with_addr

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
