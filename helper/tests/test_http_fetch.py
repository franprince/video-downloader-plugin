import errno
import http.client
import http.server
import socket
import threading
import time
import unittest
from unittest import mock
import urllib.error

from bvd.http_fetch import (
    _READ_CHUNK_BYTES,
    PinnedConnectionPool,
    _PinnedHTTPConnection,
    _PinnedHTTPSConnection,
    _can_reuse_connection,
    _get_default_https_context,
    _teardown_connection,
    fetch_pooled_get,
)
from bvd.netguard import clear_dns_cache, clear_failed_addr_cache, connect_pinned
from tests._http_harness import (
    make_get_handler,
    patch_dns,
    patch_loopback_connect,
    start_http_server,
)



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
                with (
                    mock.patch("bvd.netguard.socket.create_connection", return_value=raw_sock),
                    self.assertRaises(OSError) as cm,
                ):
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
        with mock.patch("bvd.http_pool._is_idle_socket_alive", return_value=True):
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
            with mock.patch("bvd.http_pool.time.monotonic", return_value=1e12):
                self.assertIsNone(pool.acquire("https", "c.example", 443, None, ("93.184.216.34",)))
            c5.close.assert_called_once()

            pool.close_all()

    def test_thumbnail_and_hls_share_pinned_connection_pool_type(self):
        from bvd import hls, thumbnail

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


class FetchPooledGetTest(unittest.TestCase):
    def setUp(self):
        clear_dns_cache()
        clear_failed_addr_cache()
        self.pool = PinnedConnectionPool()
        self.addCleanup(self.pool.close_all)
        self.addCleanup(clear_dns_cache)
        self.addCleanup(clear_failed_addr_cache)

    def _start_threaded_server(self, handler_cls):
        port = start_http_server(self, handler_cls, server_cls=http.server.ThreadingHTTPServer)
        # Close pooled sockets before ThreadingHTTPServer.shutdown() runs (LIFO cleanup).
        self.addCleanup(self.pool.close_all)
        return port

    @staticmethod
    def _read_all(resp, final_url, _check_cancelled):
        return resp.read(), final_url

    def test_retries_stale_pooled_socket_once_but_not_timeout(self):
        port = self._start_threaded_server(make_get_handler(b"fresh-ok", protocol_version="HTTP/1.1"))

        stale_conn = mock.Mock()
        stale_conn.sock = mock.Mock()
        stale_conn.connected_addr = "93.184.216.34"
        stale_conn.getresponse.side_effect = http.client.RemoteDisconnected("closed")

        with patch_loopback_connect(port), \
             mock.patch("bvd.http_pool._is_idle_socket_alive", return_value=True):
            self.pool.release("http", "cdn.example", port, None, stale_conn)
            body, final_url = fetch_pooled_get(
                f"http://cdn.example:{port}/ok",
                pool=self.pool,
                timeout=5.0,
                max_redirects=3,
                consume=self._read_all,
                pinned_addrs=("93.184.216.34",),
            )
            self.assertEqual(body, b"fresh-ok")
            self.assertEqual(final_url, f"http://cdn.example:{port}/ok")
            stale_conn.close.assert_called_once()

            self.pool.close_all()
            timeout_conn = mock.Mock()
            timeout_conn.sock = mock.Mock()
            timeout_conn.connected_addr = "93.184.216.34"
            timeout_conn.getresponse.side_effect = TimeoutError("read timed out")
            self.pool.release("http", "cdn.example", port, None, timeout_conn)

            with self.assertRaises(TimeoutError):
                fetch_pooled_get(
                    f"http://cdn.example:{port}/ok",
                    pool=self.pool,
                    timeout=5.0,
                    max_redirects=3,
                    consume=self._read_all,
                    pinned_addrs=("93.184.216.34",),
                )
            timeout_conn.close.assert_called_once()

    def test_redirect_drains_small_body_for_reuse_and_closes_oversized_body(self):
        client_ports = []
        redirect_body = {"data": b"small redirect body"}

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                client_ports.append((self.path, self.client_address[1]))
                if self.path == "/start":
                    payload = redirect_body["data"]
                    self.send_response(302)
                    self.send_header("Location", "/final")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                payload = b"done"
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        port = self._start_threaded_server(RedirectHandler)

        with patch_loopback_connect(port), patch_dns(suffixes={".example": "93.184.216.34"}):
            body, final_url = fetch_pooled_get(
                f"http://cdn.example:{port}/start",
                pool=self.pool,
                timeout=5.0,
                max_redirects=3,
                consume=self._read_all,
                pinned_addrs=("93.184.216.34",),
            )
            self.assertEqual(body, b"done")
            self.assertEqual(final_url, f"http://cdn.example:{port}/final")
            self.assertEqual(len(client_ports), 2)
            self.assertEqual(client_ports[0][1], client_ports[1][1])

            client_ports.clear()
            self.pool.close_all()
            redirect_body["data"] = b"x" * (_READ_CHUNK_BYTES + 1024)

            body, final_url = fetch_pooled_get(
                f"http://cdn.example:{port}/start",
                pool=self.pool,
                timeout=5.0,
                max_redirects=3,
                consume=self._read_all,
                pinned_addrs=("93.184.216.34",),
            )
            self.assertEqual(body, b"done")
            self.assertEqual(len(client_ports), 2)
            self.assertNotEqual(client_ports[0][1], client_ports[1][1])

    def test_redirect_strips_host_header_before_next_hop(self):
        seen_hosts = []

        class HostEchoHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                seen_hosts.append((self.path, self.headers.get("Host")))
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", f"http://target.example:{port}/dest")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                payload = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        port = self._start_threaded_server(HostEchoHandler)

        with patch_loopback_connect(port), patch_dns(suffixes={".example": "93.184.216.34"}):
            body, final_url = fetch_pooled_get(
                f"http://origin.example:{port}/start",
                pool=self.pool,
                timeout=5.0,
                max_redirects=3,
                headers={"Host": "custom.example"},
                consume=self._read_all,
                pinned_addrs=("93.184.216.34",),
            )

        self.assertEqual(body, b"ok")
        self.assertEqual(final_url, f"http://target.example:{port}/dest")
        self.assertEqual(
            seen_hosts,
            [("/start", "custom.example"), ("/dest", f"target.example:{port}")],
        )

    def test_redirect_sanitizes_referer_and_drops_origin_cross_origin_but_preserves_same_origin(self):
        seen = []

        class HeaderEchoHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                seen.append((
                    self.path,
                    self.headers.get("Host"),
                    self.headers.get("Referer"),
                    self.headers.get("Origin"),
                    self.headers.get("User-Agent"),
                ))
                if self.path == "/same-start":
                    self.send_response(302)
                    self.send_header("Location", "/same-dest")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/cross-downgrade":
                    self.send_response(302)
                    self.send_header("Location", f"http://origin-b.test:{port}/redirected.m3u8")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/cross-http":
                    self.send_response(302)
                    self.send_header("Location", f"http://origin-b.test:{port}/http-dest.m3u8")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                payload = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        port = self._start_threaded_server(HeaderEchoHandler)
        marker_referer = "https://origin-a.test/private/watch?token=INERT_MARKER_TOKEN"
        marker_origin = "https://origin-a.test"

        with patch_loopback_connect(port), patch_dns(suffixes={".test": "93.184.216.34"}):
            # 1. Same-origin redirect preserves Referer and Origin verbatim.
            body, final_url = fetch_pooled_get(
                f"http://origin-a.test:{port}/same-start",
                pool=self.pool,
                timeout=5.0,
                max_redirects=3,
                headers={"Referer": marker_referer, "Origin": marker_origin, "User-Agent": "UA/1"},
                consume=self._read_all,
                pinned_addrs=("93.184.216.34",),
            )
            self.assertEqual(body, b"ok")
            self.assertEqual(final_url, f"http://origin-a.test:{port}/same-dest")
            self.assertEqual(
                seen[-1],
                ("/same-dest", f"origin-a.test:{port}", marker_referer, marker_origin, "UA/1"),
            )

            # 2. Cross-origin redirect with HTTPS Referer to HTTP target drops Referer and Origin.
            seen.clear()
            body, final_url = fetch_pooled_get(
                f"http://origin-a.test:{port}/cross-downgrade",
                pool=self.pool,
                timeout=5.0,
                max_redirects=3,
                headers={"referer": marker_referer, "origin": marker_origin, "User-Agent": "UA/1"},
                consume=self._read_all,
                pinned_addrs=("93.184.216.34",),
            )
            self.assertEqual(body, b"ok")
            self.assertEqual(final_url, f"http://origin-b.test:{port}/redirected.m3u8")
            self.assertEqual(
                seen[-1],
                ("/redirected.m3u8", f"origin-b.test:{port}", None, None, "UA/1"),
            )

            # 3. Cross-origin HTTP->HTTP redirect reduces HTTP Referer to origin-only and drops Origin.
            seen.clear()
            http_referer = f"http://origin-a.test:{port}/private/watch?token=INERT_MARKER_TOKEN"
            body, final_url = fetch_pooled_get(
                f"http://origin-a.test:{port}/cross-http",
                pool=self.pool,
                timeout=5.0,
                max_redirects=3,
                headers={"Referer": http_referer, "Origin": f"http://origin-a.test:{port}", "User-Agent": "UA/1"},
                consume=self._read_all,
                pinned_addrs=("93.184.216.34",),
            )
            self.assertEqual(body, b"ok")
            self.assertEqual(final_url, f"http://origin-b.test:{port}/http-dest.m3u8")
            self.assertEqual(
                seen[-1],
                ("/http-dest.m3u8", f"origin-b.test:{port}", f"http://origin-a.test:{port}/", None, "UA/1"),
            )

    def test_connection_close_request_header_prevents_pooling(self):
        client_ports = []

        port = self._start_threaded_server(
            make_get_handler(
                b"ok",
                keep_alive=True,
                on_request=lambda h: client_ports.append(h.client_address[1]),
            ),
        )

        with patch_loopback_connect(port):
            for _ in range(2):
                body, _ = fetch_pooled_get(
                    f"http://cdn.example:{port}/item",
                    pool=self.pool,
                    timeout=5.0,
                    max_redirects=3,
                    headers={"connection": "close"},
                    consume=self._read_all,
                    pinned_addrs=("93.184.216.34",),
                )
                self.assertEqual(body, b"ok")

        self.assertEqual(len(client_ports), 2)
        self.assertNotEqual(client_ports[0], client_ports[1])
        self.assertIsNone(self.pool.acquire("http", "cdn.example", port, None, ("93.184.216.34",)))

    def test_teardown_connection_preserves_order_and_handles_none(self):
        events = []
        sock = object()

        class FakeCancelState:
            def detach_socket(self, detached_sock):
                events.append(("detach", detached_sock, conn._cancel_state))
                return True

        class FakeConn:
            def __init__(self, cancel_state):
                self._cancel_state = cancel_state
                self.sock = sock

            def close(self):
                events.append(("close", self._cancel_state, self.sock))
                self.sock = None

        cancel_state = FakeCancelState()
        conn = FakeConn(cancel_state)
        _teardown_connection(conn, cancel_state)  # type: ignore[arg-type]

        self.assertIsNone(conn._cancel_state)
        self.assertIsNone(conn.sock)
        self.assertEqual(
            events,
            [
                ("detach", sock, None),
                ("close", None, sock),
            ],
        )

        # None conn is a no-op and does not touch cancel_state.
        events.clear()
        _teardown_connection(None, cancel_state)  # type: ignore[arg-type]
        self.assertEqual(events, [])

    def test_error_paths_missing_location_non_2xx_and_redirect_limit_policies(self):
        class ErrorHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if self.path == "/missing-loc":
                    self.send_response(302)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/not-found":
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/loop":
                    self.send_response(302)
                    self.send_header("Location", "/loop")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        port = self._start_threaded_server(ErrorHandler)

        with patch_loopback_connect(port), patch_dns(suffixes={".example": "93.184.216.34"}):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                fetch_pooled_get(
                    f"http://cdn.example:{port}/missing-loc",
                    pool=self.pool,
                    timeout=5.0,
                    max_redirects=2,
                    consume=self._read_all,
                    pinned_addrs=("93.184.216.34",),
                )
            self.assertEqual(cm.exception.code, 302)

            with self.assertRaises(urllib.error.HTTPError) as cm:
                fetch_pooled_get(
                    f"http://cdn.example:{port}/not-found",
                    pool=self.pool,
                    timeout=5.0,
                    max_redirects=2,
                    consume=self._read_all,
                    pinned_addrs=("93.184.216.34",),
                )
            self.assertEqual(cm.exception.code, 404)

            with self.assertRaises(urllib.error.HTTPError) as cm:
                fetch_pooled_get(
                    f"http://cdn.example:{port}/loop",
                    pool=self.pool,
                    timeout=5.0,
                    max_redirects=1,
                    consume=self._read_all,
                    pinned_addrs=("93.184.216.34",),
                    redirect_limit_error="http_error",
                )
            self.assertEqual(cm.exception.code, 302)
            self.assertIn("too many redirects (limit 1)", cm.exception.reason)

            with self.assertRaisesRegex(ValueError, r"too many redirects \(limit 1\)"):
                fetch_pooled_get(
                    f"http://cdn.example:{port}/loop",
                    pool=self.pool,
                    timeout=5.0,
                    max_redirects=1,
                    consume=self._read_all,
                    pinned_addrs=("93.184.216.34",),
                    redirect_limit_error="value_error",
                )

            with self.assertRaises(ValueError):
                fetch_pooled_get(
                    f"http://cdn.example:{port}/not-found",
                    pool=self.pool,
                    timeout=5.0,
                    max_redirects=1,
                    consume=self._read_all,
                    pinned_addrs=("93.184.216.34",),
                    redirect_limit_error="invalid",  # type: ignore[arg-type]
                )


if __name__ == "__main__":
    unittest.main()
