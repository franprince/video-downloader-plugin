"""Shared HTTP keep-alive connection pool, socket liveness checks, and Connection header parser."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Hashable, Mapping
import select
import selectors
import socket
import ssl
import threading
import time
from typing import Any, Generic, NamedTuple, TypeVar

KeyT = TypeVar("KeyT", bound=Hashable)
ConnT = TypeVar("ConnT")


class _PooledConnection(NamedTuple):
    conn: Any
    addr: str
    expires_at: float


def _close_connection(conn: Any) -> None:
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


def _connection_header_tokens(
    headers: Mapping[str, str],
    header_names: tuple[str, ...] = ("Connection",),
) -> set[str]:
    if hasattr(headers, "get_all"):
        values: list[Any] = []
        for header_name in header_names:
            values.extend(headers.get_all(header_name, []) or [])
    else:
        target_names = {name.lower() for name in header_names}
        values = [
            value
            for key, value in headers.items()
            if key.lower() in target_names
        ]

    tokens: set[str] = set()
    for value in values:
        if not value:
            continue
        for item in str(value).split(","):
            token = item.strip().lower()
            if token:
                tokens.add(token)
    return tokens


class _KeepAliveConnectionPool(Generic[KeyT, ConnT]):
    """Thread-safe LRU/LIFO keep-alive connection pool with TTL expiry and address pinning."""

    def __init__(
        self,
        *,
        max_per_host: int,
        max_total: int,
        idle_timeout: float,
        lock: threading.Lock | None = None,
        can_accept_locked: Callable[[ConnT], bool] | None = None,
        on_discard_locked: Callable[[ConnT], None] | None = None,
        close_conn: Callable[[ConnT], None] | None = None,
    ) -> None:
        self._max_per_host = max_per_host
        self._max_total = max_total
        self._idle_timeout = idle_timeout
        self._lock = lock if lock is not None else threading.Lock()
        self._can_accept_locked = can_accept_locked
        self._on_discard_locked = on_discard_locked
        self._close_conn = close_conn if close_conn is not None else _close_connection
        self._pool: OrderedDict[KeyT, list[_PooledConnection]] = OrderedDict()

    def _discard_locked(self, conn: ConnT, to_close: list[ConnT]) -> None:
        if self._on_discard_locked is not None:
            self._on_discard_locked(conn)
        to_close.append(conn)

    def _close_conns(self, conns: list[ConnT]) -> None:
        for conn in conns:
            self._close_conn(conn)

    def acquire(self, key: KeyT, allowed_addrs: tuple[str, ...]) -> ConnT | None:
        allowed = set(allowed_addrs)
        while True:
            now = time.monotonic()
            candidate: ConnT | None = None
            to_close: list[ConnT] = []
            with self._lock:
                bucket = self._pool.get(key)
                if bucket:
                    kept: list[_PooledConnection] = []
                    for entry in bucket:
                        if entry.expires_at <= now or entry.addr not in allowed or entry.conn.sock is None:
                            self._discard_locked(entry.conn, to_close)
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
                self._close_conns(to_close)

            if candidate is None:
                return None

            if candidate.sock is not None and _is_idle_socket_alive(candidate.sock):
                return candidate

            if self._on_discard_locked is not None:
                with self._lock:
                    self._on_discard_locked(candidate)
            self._close_conn(candidate)

    def release(self, key: KeyT, conn: ConnT) -> None:
        sock = conn.sock
        addr = conn.connected_addr
        if sock is None or addr is None:
            if self._on_discard_locked is not None:
                with self._lock:
                    self._on_discard_locked(conn)
            self._close_conn(conn)
            return

        now = time.monotonic()
        to_close: list[ConnT] = []
        with self._lock:
            if (
                self._max_per_host <= 0
                or self._max_total <= 0
                or (self._can_accept_locked is not None and not self._can_accept_locked(conn))
            ):
                self._discard_locked(conn, to_close)
            else:
                empty_keys: list[KeyT] = []
                for k, bucket in self._pool.items():
                    alive: list[_PooledConnection] = []
                    for entry in bucket:
                        if entry.expires_at <= now or entry.conn.sock is None:
                            self._discard_locked(entry.conn, to_close)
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
                    self._discard_locked(bucket.pop(0).conn, to_close)

                total = sum(len(b) for b in self._pool.values())
                while total >= self._max_total and self._pool:
                    oldest_key, oldest_bucket = next(iter(self._pool.items()))
                    self._discard_locked(oldest_bucket.pop(0).conn, to_close)
                    total -= 1
                    if not oldest_bucket:
                        del self._pool[oldest_key]
                        if oldest_key == key:
                            bucket = self._pool.setdefault(key, [])

                bucket.append(_PooledConnection(conn=conn, addr=addr, expires_at=now + self._idle_timeout))
                self._pool.move_to_end(key)

        if to_close:
            self._close_conns(to_close)

    def drain_locked(self) -> list[ConnT]:
        """Remove and return all pooled connections. Caller must hold self._lock."""
        conns = [entry.conn for bucket in self._pool.values() for entry in bucket]
        self._pool.clear()
        return conns

    def close_all(self) -> None:
        with self._lock:
            conns = self.drain_locked()
            if self._on_discard_locked is not None:
                for conn in conns:
                    self._on_discard_locked(conn)
        if conns:
            self._close_conns(conns)
