import errno
import socket
import threading
import time
import unittest
from unittest import mock

from bvd.http_fetch import (
    PinnedConnectionPool,
    _PinnedHTTPConnection,
    _PinnedHTTPSConnection,
    _can_reuse_connection,
    _get_default_https_context,
)
from bvd.netguard import clear_dns_cache, clear_failed_addr_cache, connect_pinned



class PinnedTransportTest(unittest.TestCase):
    def setUp(self):
        clear_dns_cache()
        clear_failed_addr_cache()
        self.addCleanup(clear_dns_cache)
        self.addCleanup(clear_failed_addr_cache)

    def test_https_connection_audits_and_wraps_pinned_socket(self):
        events = []
        raw_sock = mock.Mock()
        wrapped_sock = mock.Mock()

        def record_setsockopt(level, optname, value):
            events.append(("setsockopt", level, optname, value))

        raw_sock.setsockopt.side_effect = record_setsockopt

        context = mock.Mock()

        def record_wrap(sock, *, server_hostname=None):
            events.append(("wrap_socket", sock, server_hostname))
            return wrapped_sock

        context.wrap_socket.side_effect = record_wrap

        def record_audit(event, *args):
            # sys.audit is process-wide: keep only the connect event under test, not unrelated
            # events such as the import audit that mock.patch's target lookup raises.
            if event == "http.client.connect":
                events.append(("audit", event, args))

        def record_connect(address, timeout=None, source_address=None):
            events.append(("create_connection", address))
            return raw_sock

        conn = _PinnedHTTPSConnection("cdn.example", 443, context=context, pinned_addrs=("93.184.216.34",))
        with mock.patch("bvd.http_fetch.sys.audit", side_effect=record_audit), \
             mock.patch("bvd.netguard.socket.create_connection", side_effect=record_connect):
            conn.connect()

        self.assertIs(conn.sock, wrapped_sock)
        self.assertEqual(events, [
            ("audit", "http.client.connect", (conn, "cdn.example", 443)),
            ("create_connection", ("93.184.216.34", 443)),
            ("setsockopt", socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
            ("wrap_socket", raw_sock, "cdn.example"),
        ])

    def test_tcp_nodelay_ignores_enoprotoopt_and_reraises_other_oserror(self):
        for scheme, conn_cls in (("http", _PinnedHTTPConnection), ("https", _PinnedHTTPSConnection)):
            with self.subTest(scheme=scheme, case="enoprotoopt"):
                raw_sock = mock.Mock()
                raw_sock.setsockopt.side_effect = OSError(errno.ENOPROTOOPT, "Protocol not available")
                wrapped_sock = mock.Mock()
                context = mock.Mock()
                context.wrap_socket.return_value = wrapped_sock
                kwargs = {"context": context} if scheme == "https" else {}
                conn = conn_cls("cdn.example", 443 if scheme == "https" else 80,
                                pinned_addrs=("93.184.216.34",), **kwargs)
                with mock.patch("bvd.netguard.socket.create_connection", return_value=raw_sock):
                    conn.connect()
                if scheme == "https":
                    context.wrap_socket.assert_called_once_with(raw_sock, server_hostname="cdn.example")
                    self.assertIs(conn.sock, wrapped_sock)
                else:
                    self.assertIs(conn.sock, raw_sock)

            with self.subTest(scheme=scheme, case="other_oserror"):
                raw_sock = mock.Mock()
                raw_sock.setsockopt.side_effect = OSError(errno.EINVAL, "Invalid argument")
                context = mock.Mock()
                kwargs = {"context": context} if scheme == "https" else {}
                conn = conn_cls("cdn.example", 443 if scheme == "https" else 80,
                                pinned_addrs=("93.184.216.34",), **kwargs)
                with mock.patch("bvd.netguard.socket.create_connection", return_value=raw_sock):
                    with self.assertRaises(OSError) as cm:
                        conn.connect()
                self.assertEqual(cm.exception.errno, errno.EINVAL)
                if scheme == "https":
                    context.wrap_socket.assert_not_called()

    def test_connect_pinned_handles_none_and_global_default_timeout_and_source_address(self):
        from bvd import netguard as netguard_mod

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(16)
        port = srv.getsockname()[1]
        self.addCleanup(srv.close)

        real_create_connection = socket.create_connection
        real_create_nonblocking = netguard_mod._create_nonblocking_socket

        for timeout_arg in (None, socket._GLOBAL_DEFAULT_TIMEOUT):
            for addrs in (("198.51.100.50",), ("198.51.100.50", "198.51.100.51")):
                with self.subTest(timeout=timeout_arg, addrs=addrs):
                    clear_failed_addr_cache()
                    seen_addrs = []
                    seen_source_addrs = []

                    def fake_create_connection(address, *args, **kwargs):
                        seen_addrs.append(address)
                        seen_source_addrs.append(kwargs.get("source_address"))
                        return real_create_connection(("127.0.0.1", port), *args, **kwargs)

                    def fake_create_nonblocking(addr, target_port, source_address=None):
                        seen_addrs.append((addr, target_port))
                        seen_source_addrs.append(source_address)
                        return real_create_nonblocking("127.0.0.1", port, source_address)

                    with mock.patch("bvd.netguard.socket.create_connection", side_effect=fake_create_connection), \
                         mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_create_nonblocking):
                        sock = connect_pinned(addrs, 443, timeout=timeout_arg, source_address=("127.0.0.1", 0))
                    self.addCleanup(sock.close)

                    expected_timeout = None if timeout_arg is None else socket.getdefaulttimeout()
                    self.assertEqual(sock.gettimeout(), expected_timeout)
                    self.assertEqual(sock.getsockname()[0], "127.0.0.1")
                    self.assertNotEqual(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY), 0)
                    self.assertEqual(seen_addrs[0], (addrs[0], 443))
                    self.assertEqual(seen_source_addrs[0], ("127.0.0.1", 0))


class SharedHTTPSContextTest(unittest.TestCase):
    def test_concurrent_get_default_https_context_initializes_once(self):
        class FakeSSLContext:
            post_handshake_auth = None

            def set_alpn_protocols(self, protocols):
                self.alpn_protocols = list(protocols)

        created = []

        def slow_create():
            time.sleep(0.01)
            ctx = FakeSSLContext()
            created.append(ctx)
            return ctx

        worker_count = 8
        barrier = threading.Barrier(worker_count)
        results = [None] * worker_count

        def worker(idx):
            barrier.wait()
            results[idx] = _get_default_https_context()

        with mock.patch("bvd.http_fetch._DEFAULT_HTTPS_CONTEXT", None), \
             mock.patch("ssl._create_default_https_context", side_effect=slow_create) as create_ctx:
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(worker_count)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

        self.assertEqual(create_ctx.call_count, 1)
        self.assertEqual(len(created), 1)
        self.assertTrue(all(ctx is created[0] for ctx in results))


class PinnedConnectionPoolTest(unittest.TestCase):
    def test_enforces_per_host_total_ttl_and_allowed_addr_validation(self):
        pool = PinnedConnectionPool(max_per_host=2, max_total=3, idle_timeout=10.0)

        def make_fake_conn(addr="93.184.216.34"):
            conn = mock.Mock()
            conn.sock = mock.Mock()
            conn.connected_addr = addr
            return conn

        c1, c2, c3, c4, c5 = (make_fake_conn() for _ in range(5))
        with mock.patch("bvd.http_fetch._is_idle_socket_alive", return_value=True):
            pool.release("https", "a.example", 443, None, c1)
            pool.release("https", "a.example", 443, None, c2)
            pool.release("https", "a.example", 443, None, c3)
            c1.close.assert_called_once()
            c2.close.assert_not_called()

            # Total cap of 3: adding b.example fits; adding c.example evicts LRU host a.example (c2).
            pool.release("https", "b.example", 443, None, c4)
            pool.release("https", "c.example", 443, None, c5)
            c2.close.assert_called_once()

            # Disallowed IP closes and discards matching host entry.
            self.assertIsNone(pool.acquire("https", "b.example", 443, None, ("93.184.216.35",)))
            c4.close.assert_called_once()

            # Allowed IP acquires the pooled connection.
            acquired = pool.acquire("https", "A.EXAMPLE", 443, None, ("93.184.216.34",))
            self.assertIs(acquired, c3)

            # Expired entries are purged on acquire.
            with mock.patch("bvd.http_fetch.time.monotonic", return_value=1e12):
                self.assertIsNone(pool.acquire("https", "c.example", 443, None, ("93.184.216.34",)))
            c5.close.assert_called_once()

            pool.close_all()

    def test_thumbnail_and_hls_share_pinned_connection_pool_type(self):
        from bvd import hls, thumbnail

        self.assertIs(thumbnail._ThumbnailConnectionPool, PinnedConnectionPool)
        self.assertIsInstance(thumbnail._THUMBNAIL_POOL, PinnedConnectionPool)
        self.assertIsInstance(hls._HLS_POOL, PinnedConnectionPool)

    def test_can_reuse_connection_rejects_unclosed_or_close_header(self):
        conn = mock.Mock()
        conn.sock = mock.Mock()
        conn.connected_addr = "93.184.216.34"

        resp = mock.Mock()
        resp.will_close = False
        resp.isclosed.return_value = True
        resp.chunked = False
        resp.length = 0
        resp.headers = {"Connection": "keep-alive"}
        self.assertTrue(_can_reuse_connection(conn, resp))

        resp.isclosed.return_value = False
        self.assertFalse(_can_reuse_connection(conn, resp))

        resp.isclosed.return_value = True
        resp.headers = {"Connection": "close"}
        self.assertFalse(_can_reuse_connection(conn, resp))


if __name__ == "__main__":
    unittest.main()
