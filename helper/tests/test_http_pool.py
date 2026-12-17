import email.message
import socket
import ssl
import threading
import unittest
from unittest import mock

import bvd.http_pool as http_pool
from bvd.http_pool import (
    _KeepAliveConnectionPool,
    _PooledConnection,
    _connection_header_tokens,
    _is_idle_socket_alive,
    _is_socket_readable,
)


def _make_fake_conn(addr: str | None = "93.184.216.34", *, has_sock: bool = True) -> mock.Mock:
    conn = mock.Mock()
    conn.sock = mock.Mock() if has_sock else None
    conn.connected_addr = addr
    return conn


class KeepAliveConnectionPoolTest(unittest.TestCase):
    def test_lifo_reuse_and_allowed_addrs_filtering(self):
        pool: _KeepAliveConnectionPool[tuple[str, int], mock.Mock] = _KeepAliveConnectionPool(
            max_per_host=4,
            max_total=8,
            idle_timeout=30.0,
        )
        c1 = _make_fake_conn("93.184.216.34")
        c2 = _make_fake_conn("93.184.216.35")
        c3 = _make_fake_conn("93.184.216.34")

        with mock.patch("bvd.http_pool._is_idle_socket_alive", return_value=True):
            pool.release(("cdn.example", 80), c1)
            pool.release(("cdn.example", 80), c2)
            pool.release(("cdn.example", 80), c3)

            # Only 93.184.216.34 is allowed: c2 is discarded and closed; c3 is returned first (LIFO).
            got = pool.acquire(("cdn.example", 80), ("93.184.216.34",))
            self.assertIs(got, c3)
            c2.close.assert_called_once()
            c1.close.assert_not_called()

            # Next acquire returns c1, then pool is empty.
            self.assertIs(pool.acquire(("cdn.example", 80), ("93.184.216.34",)), c1)
            self.assertIsNone(pool.acquire(("cdn.example", 80), ("93.184.216.34",)))

    def test_evicts_per_host_and_global_lru(self):
        pool: _KeepAliveConnectionPool[str, mock.Mock] = _KeepAliveConnectionPool(
            max_per_host=2,
            max_total=3,
            idle_timeout=30.0,
        )
        a1, a2, a3, b1, c1 = (_make_fake_conn() for _ in range(5))

        with mock.patch("bvd.http_pool._is_idle_socket_alive", return_value=True):
            # Per-host cap of 2 evicts oldest entry a1.
            pool.release("a", a1)
            pool.release("a", a2)
            pool.release("a", a3)
            a1.close.assert_called_once()
            a2.close.assert_not_called()
            a3.close.assert_not_called()

            # Adding b1 reaches total cap of 3 (a2, a3, b1).
            pool.release("b", b1)
            self.assertEqual(sum(len(v) for v in pool._pool.values()), 3)

            # Adding c1 evicts LRU host ("a") oldest entry (a2).
            pool.release("c", c1)
            a2.close.assert_called_once()
            a3.close.assert_not_called()
            b1.close.assert_not_called()

            pool.close_all()
            a3.close.assert_called_once()
            b1.close.assert_called_once()
            c1.close.assert_called_once()

    def test_ttl_expiry_purged_on_acquire_and_release(self):
        now = [100.0]
        pool: _KeepAliveConnectionPool[str, mock.Mock] = _KeepAliveConnectionPool(
            max_per_host=4,
            max_total=8,
            idle_timeout=10.0,
        )
        c_stale_a = _make_fake_conn()
        c_stale_b = _make_fake_conn()
        c_fresh = _make_fake_conn()

        with mock.patch("bvd.http_pool.time.monotonic", side_effect=lambda: now[0]), \
             mock.patch("bvd.http_pool._is_idle_socket_alive", return_value=True):
            pool.release("a", c_stale_a)
            pool.release("b", c_stale_b)

            # Advance past TTL: releasing to "c" purges expired entries in "a" and "b".
            now[0] = 110.0
            pool.release("c", c_fresh)
            c_stale_a.close.assert_called_once()
            c_stale_b.close.assert_called_once()
            self.assertEqual(list(pool._pool.keys()), ["c"])

            # Advance past c_fresh TTL: acquire purges and closes it.
            now[0] = 120.0
            self.assertIsNone(pool.acquire("c", ("93.184.216.34",)))
            c_fresh.close.assert_called_once()
            self.assertEqual(len(pool._pool), 0)

    def test_acquire_skips_dead_sockets_and_invokes_discard_hook(self):
        lock = threading.Lock()
        discarded: list[tuple[mock.Mock, bool]] = []
        closed: list[tuple[mock.Mock, bool]] = []

        def on_discard(conn: mock.Mock) -> None:
            discarded.append((conn, lock.locked()))

        def close_conn(conn: mock.Mock) -> None:
            closed.append((conn, lock.locked()))

        pool: _KeepAliveConnectionPool[str, mock.Mock] = _KeepAliveConnectionPool(
            max_per_host=4,
            max_total=8,
            idle_timeout=30.0,
            lock=lock,
            on_discard_locked=on_discard,
            close_conn=close_conn,
        )
        c_alive = _make_fake_conn()
        c_dead = _make_fake_conn()

        pool.release("host", c_alive)
        pool.release("host", c_dead)

        # LIFO pops c_dead first (fails liveness), then c_alive (passes liveness).
        with mock.patch("bvd.http_pool._is_idle_socket_alive", side_effect=[False, True]):
            got = pool.acquire("host", ("93.184.216.34",))

        self.assertIs(got, c_alive)
        self.assertEqual(discarded, [(c_dead, True)])
        self.assertEqual(closed, [(c_dead, False)])

    def test_lifecycle_hooks_locking_and_drain_locked(self):
        lock = threading.Lock()
        accepted_flag = [True]
        can_accept_checks: list[tuple[mock.Mock, bool]] = []
        discarded: list[tuple[mock.Mock, bool]] = []
        closed: list[tuple[mock.Mock, bool]] = []

        def can_accept(conn: mock.Mock) -> bool:
            can_accept_checks.append((conn, lock.locked()))
            return accepted_flag[0]

        def on_discard(conn: mock.Mock) -> None:
            discarded.append((conn, lock.locked()))

        def close_conn(conn: mock.Mock) -> None:
            closed.append((conn, lock.locked()))

        pool: _KeepAliveConnectionPool[str, mock.Mock] = _KeepAliveConnectionPool(
            max_per_host=2,
            max_total=4,
            idle_timeout=30.0,
            lock=lock,
            can_accept_locked=can_accept,
            on_discard_locked=on_discard,
            close_conn=close_conn,
        )

        # Missing sock or connected_addr: discards under lock and closes outside lock.
        c_no_sock = _make_fake_conn(has_sock=False)
        c_no_addr = _make_fake_conn(addr=None)
        pool.release("h", c_no_sock)
        pool.release("h", c_no_addr)
        self.assertEqual(discarded, [(c_no_sock, True), (c_no_addr, True)])
        self.assertEqual(closed, [(c_no_sock, False), (c_no_addr, False)])
        self.assertEqual(can_accept_checks, [])

        # Rejected by can_accept_locked: discards under lock and closes outside lock.
        accepted_flag[0] = False
        c_rejected = _make_fake_conn()
        pool.release("h", c_rejected)
        self.assertEqual(can_accept_checks, [(c_rejected, True)])
        self.assertEqual(discarded[-1], (c_rejected, True))
        self.assertEqual(closed[-1], (c_rejected, False))
        self.assertEqual(len(pool._pool), 0)

        # Accepted connections can be atomically drained via drain_locked().
        accepted_flag[0] = True
        c1, c2 = _make_fake_conn(), _make_fake_conn()
        pool.release("h1", c1)
        pool.release("h2", c2)
        with lock:
            drained = pool.drain_locked()
            self.assertEqual(len(pool._pool), 0)
        self.assertEqual(drained, [c1, c2])

    def test_pooled_connection_namedtuple_fields(self):
        c = _make_fake_conn()
        entry = _PooledConnection(conn=c, addr="93.184.216.34", expires_at=123.5)
        self.assertIs(entry.conn, c)
        self.assertEqual(entry.addr, "93.184.216.34")
        self.assertEqual(entry.expires_at, 123.5)


class SocketLivenessTest(unittest.TestCase):
    def test_tcp_socket_alive_when_idle_and_dead_on_eof_data_or_close(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)

        self.assertTrue(_is_idle_socket_alive(left))

        # Unsolicited data from peer marks idle socket dead.
        right.sendall(b"x")
        self.assertFalse(_is_idle_socket_alive(left))
        self.assertEqual(left.recv(1), b"x")
        self.assertTrue(_is_idle_socket_alive(left))

        # Peer EOF marks socket dead.
        right.close()
        self.assertFalse(_is_idle_socket_alive(left))

        # Closed local fd marks socket dead.
        left.close()
        self.assertFalse(_is_idle_socket_alive(left))

    def test_is_socket_readable_selectors_fallback(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)

        with mock.patch.object(http_pool, "select", new=object()):
            self.assertFalse(_is_socket_readable(left))
            right.sendall(b"!")
            self.assertTrue(_is_socket_readable(left))

    def test_tls_socket_liveness_handles_pending_and_tls13_control_records(self):
        def make_ssl_sock() -> mock.Mock:
            sock = mock.Mock(spec=ssl.SSLSocket)
            sock.fileno.return_value = 42
            sock.pending.return_value = 0
            sock.gettimeout.return_value = 5.0
            return sock

        # Pending buffered decrypted bytes -> dead.
        s_pending = make_ssl_sock()
        s_pending.pending.return_value = 4
        self.assertFalse(_is_idle_socket_alive(s_pending))

        # Not readable -> alive without probing recv.
        s_idle = make_ssl_sock()
        with mock.patch("bvd.http_pool._is_socket_readable", return_value=False):
            self.assertTrue(_is_idle_socket_alive(s_idle))
        s_idle.recv.assert_not_called()

        # Readable + SSLWantReadError (e.g. TLS 1.3 NewSessionTicket) -> alive, timeout restored.
        s_ticket = make_ssl_sock()
        s_ticket.recv.side_effect = ssl.SSLWantReadError()
        with mock.patch("bvd.http_pool._is_socket_readable", return_value=True):
            self.assertTrue(_is_idle_socket_alive(s_ticket))
        s_ticket.setblocking.assert_called_once_with(False)
        s_ticket.recv.assert_called_once_with(1)
        s_ticket.settimeout.assert_called_once_with(5.0)

        # Readable + returns bytes or EOF -> dead, timeout restored.
        s_eof = make_ssl_sock()
        s_eof.recv.return_value = b""
        with mock.patch("bvd.http_pool._is_socket_readable", return_value=True):
            self.assertFalse(_is_idle_socket_alive(s_eof))
        s_eof.settimeout.assert_called_once_with(5.0)

        # Readable + OSError -> dead, timeout restored.
        s_err = make_ssl_sock()
        s_err.recv.side_effect = OSError("connection reset")
        with mock.patch("bvd.http_pool._is_socket_readable", return_value=True):
            self.assertFalse(_is_idle_socket_alive(s_err))
        s_err.settimeout.assert_called_once_with(5.0)


class ConnectionHeaderTokensTest(unittest.TestCase):
    def test_default_header_name_and_multi_value_message(self):
        msg = email.message.Message()
        msg.add_header("Connection", "Keep-Alive, X-Custom-Hop")
        msg.add_header("Connection", "  upgrade , ")
        msg.add_header("Proxy-Connection", "close")

        self.assertEqual(
            _connection_header_tokens(msg),
            {"keep-alive", "x-custom-hop", "upgrade"},
        )
        self.assertEqual(
            _connection_header_tokens(msg, ("Connection", "Proxy-Connection")),
            {"keep-alive", "x-custom-hop", "upgrade", "close"},
        )

    def test_plain_mapping_without_get_all(self):
        headers = {"Connection": "close, Keep-Alive", "Proxy-Connection": "keep-alive"}
        self.assertEqual(_connection_header_tokens(headers), {"close", "keep-alive"})
        self.assertEqual(_connection_header_tokens({}), set())

    def test_plain_mapping_case_insensitive_and_duplicate_cased_keys(self):
        self.assertEqual(
            _connection_header_tokens({"connection": "close, Keep-Alive"}),
            {"close", "keep-alive"},
        )
        self.assertEqual(
            _connection_header_tokens(
                {"CoNnEcTiOn": "Upgrade, X-Hop", "proxy-connection": "close"},
                ("Connection", "Proxy-Connection"),
            ),
            {"upgrade", "x-hop", "close"},
        )
        self.assertEqual(
            _connection_header_tokens(
                {
                    "Connection": "keep-alive",
                    "connection": "close, x-custom",
                    "CONNECTION": "  upgrade ",
                }
            ),
            {"keep-alive", "close", "x-custom", "upgrade"},
        )
        self.assertEqual(
            _connection_header_tokens(
                {
                    "connection": "",
                    "Connection": None,  # type: ignore[dict-item]
                    "CONNECTION": " ,  ",
                }
            ),
            set(),
        )


if __name__ == "__main__":
    unittest.main()
