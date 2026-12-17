import errno
import http.cookiejar
import http.server
import socket
import threading
import time
import unittest
import urllib.request
from unittest import mock

import bvd.http_fetch as http_fetch_mod
from bvd.http_fetch import (
    FetchCancelled,
    PinnedConnectionPool,
    _PinnedHTTPConnection,
    _PinnedHTTPSConnection,
    _PinnedHTTPSHandler,
    _PublicRedirectHandler,
    _can_reuse_connection,
    _get_default_https_context,
    _pinned_addrs_for,
    build_pinned_opener,
)
from bvd.netguard import clear_dns_cache, clear_failed_addr_cache, connect_pinned
from tests._http_harness import patch_loopback_connect, start_http_server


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

    def test_pinned_addrs_for_uses_attached_addrs_or_validates_url(self):
        req = urllib.request.Request("https://cdn.example/playlist.m3u8")
        req._bvd_pinned_addrs = ("93.184.216.34",)
        with mock.patch("bvd.http_fetch.validate_public_url") as validate_mock:
            self.assertEqual(_pinned_addrs_for(req), ("93.184.216.34",))
        validate_mock.assert_not_called()

        for case, attached in (("missing", None), ("none", None), ("empty", ())):
            with self.subTest(case=case):
                fallback_req = urllib.request.Request("https://cdn.example/playlist.m3u8")
                if case != "missing":
                    fallback_req._bvd_pinned_addrs = attached
                with mock.patch("bvd.http_fetch.validate_public_url", return_value=("93.184.216.34",)) as validate_mock:
                    self.assertEqual(_pinned_addrs_for(fallback_req), ("93.184.216.34",))
                validate_mock.assert_called_once_with("https://cdn.example/playlist.m3u8")

        private_req = urllib.request.Request("https://127.0.0.1/playlist.m3u8")
        with self.assertRaises(ValueError):
            _pinned_addrs_for(private_req)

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


class PublicRedirectHandlerTest(unittest.TestCase):
    def test_default_strips_only_host_header(self):
        handler = _PublicRedirectHandler()
        req = urllib.request.Request(
            "https://a.example/start",
            headers={"Host": "a.example", "Authorization": "Bearer tok", "Cookie": "sid=1"},
        )
        req.add_unredirected_header("Cookie", "unredir=1")
        fp = mock.Mock()
        with mock.patch("bvd.http_fetch.validate_public_url", return_value=("93.184.216.34",)):
            new_req = handler.redirect_request(req, fp, 302, "Found", {}, "https://b.example/next")

        self.assertIsNotNone(new_req)
        self.assertNotIn("Host", new_req.headers)
        self.assertIn("Authorization", new_req.headers)
        self.assertIn("Cookie", new_req.headers)
        self.assertEqual(new_req._bvd_pinned_addrs, ("93.184.216.34",))
        self.assertFalse(hasattr(new_req, "_bvd_redirect_hops"))
        self.assertFalse(hasattr(new_req, "_bvd_max_redirects"))

    def test_custom_strip_headers_and_unredirected_headers_and_hop_limit(self):
        handler = _PublicRedirectHandler(
            strip_headers=frozenset({"host", "cookie", "authorization"}),
            strip_unredirected_headers=True,
            default_max_redirects=2,
        )
        req = urllib.request.Request(
            "https://a.example/start",
            headers={"Host": "a.example", "Authorization": "Bearer tok", "Cookie": "sid=1", "Accept": "image/png"},
        )
        req.add_unredirected_header("Authorization", "Bearer unredir")
        req.add_unredirected_header("Cookie", "unredir=1")
        fp = mock.Mock()
        with mock.patch("bvd.http_fetch.validate_public_url", return_value=("93.184.216.34",)):
            hop1 = handler.redirect_request(req, fp, 302, "Found", {}, "https://b.example/1")
            hop2 = handler.redirect_request(hop1, fp, 302, "Found", {}, "https://b.example/2")
            with self.assertRaises(ValueError):
                handler.redirect_request(hop2, fp, 302, "Found", {}, "https://b.example/3")

        fp.close.assert_called_once()
        for hdr in ("Host", "Cookie", "Authorization"):
            self.assertNotIn(hdr, hop1.headers)
            self.assertNotIn(hdr, hop1.unredirected_hdrs)
        self.assertEqual(hop1.headers.get("Accept"), "image/png")
        self.assertEqual(hop1._bvd_redirect_hops, 1)
        self.assertEqual(hop2._bvd_redirect_hops, 2)
        self.assertEqual(hop2._bvd_max_redirects, 2)

    def test_cancelled_redirect_closes_fp_and_raises_fetch_cancelled(self):
        handler = _PublicRedirectHandler()
        cancel_state = mock.Mock()
        cancel_state.is_cancelled.return_value = True
        req = urllib.request.Request("https://a.example/start")
        req._bvd_cancel_state = cancel_state
        fp = mock.Mock()
        with self.assertRaises(FetchCancelled):
            handler.redirect_request(req, fp, 302, "Found", {}, "https://b.example/next")
        fp.close.assert_called_once()

    def test_build_pinned_opener_sets_optional_user_agent(self):
        default_opener = build_pinned_opener()
        custom_opener = build_pinned_opener(user_agent="Mozilla/5.0 TestAgent")
        self.assertEqual(custom_opener.addheaders, [("User-Agent", "Mozilla/5.0 TestAgent")])
        self.assertNotEqual(default_opener.addheaders, custom_opener.addheaders)


class PinnedHTTPSHandlerSSLContextTest(unittest.TestCase):
    def setUp(self):
        clear_dns_cache()
        clear_failed_addr_cache()
        self.addCleanup(clear_dns_cache)
        self.addCleanup(clear_failed_addr_cache)

    def test_handler_init_does_not_eagerly_create_ssl_context(self):
        with mock.patch("bvd.http_fetch._DEFAULT_HTTPS_CONTEXT", None), \
             mock.patch("ssl._create_default_https_context", side_effect=AssertionError("unexpected eager SSLContext")):
            handler = _PinnedHTTPSHandler()
        self.assertIsNone(handler._context)

    def test_reuses_single_ssl_context_across_requests_redirects_and_cookie_openers(self):
        class RedirectAndOkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/redir":
                    self.send_response(302)
                    self.send_header("Location", f"https://cdn.example:{port}/media.m3u8")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.end_headers()
                self.wfile.write(b"#EXTM3U\n#EXT-X-ENDLIST\n")

            def log_message(self, *args):
                pass

        port = start_http_server(self, RedirectAndOkHandler)

        real_getaddrinfo = socket.getaddrinfo
        wrapped_hostnames = []

        class FakeSSLContext:
            post_handshake_auth = None

            def set_alpn_protocols(self, protocols):
                self.alpn_protocols = list(protocols)

            def wrap_socket(self, sock, *, server_hostname=None):
                wrapped_hostnames.append(server_hostname)
                return sock

        fake_ctx = FakeSSLContext()

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "public.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
            if host == "cdn.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        opener = build_pinned_opener()

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             patch_loopback_connect(port), \
             mock.patch("bvd.http_fetch._DEFAULT_HTTPS_CONTEXT", None), \
             mock.patch("ssl._create_default_https_context", return_value=fake_ctx) as create_ctx:
            # 1. HTTPS redirect hop (public.example -> cdn.example): 2 HTTPS connections.
            with opener.open(urllib.request.Request(f"https://public.example:{port}/redir"), timeout=5) as resp:
                body1 = resp.read().decode("utf-8")
            # 2. Repeated cookieless HTTPS request: 1 HTTPS connection.
            with opener.open(urllib.request.Request(f"https://cdn.example:{port}/media.m3u8"), timeout=5) as resp:
                body2 = resp.read().decode("utf-8")
            # 3. Separate cookie-bearing opener constructing a new _PinnedHTTPSHandler: 1 HTTPS connection.
            cookie_opener = build_pinned_opener(http.cookiejar.CookieJar())
            req = urllib.request.Request(f"https://cdn.example:{port}/media.m3u8")
            req._bvd_pinned_addrs = ("93.184.216.35",)
            with cookie_opener.open(req, timeout=5) as resp:
                body3 = resp.read().decode("utf-8")

        self.assertEqual(body1, "#EXTM3U\n#EXT-X-ENDLIST\n")
        self.assertEqual(body2, "#EXTM3U\n#EXT-X-ENDLIST\n")
        self.assertEqual(body3, "#EXTM3U\n#EXT-X-ENDLIST\n")
        self.assertEqual(create_ctx.call_count, 1)
        self.assertEqual(wrapped_hostnames, ["public.example", "cdn.example", "cdn.example", "cdn.example"])
        self.assertEqual(fake_ctx.alpn_protocols, ["http/1.1"])

    def test_explicit_context_overrides_shared_default_without_mutating_cache(self):
        class OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"#EXTM3U\n")

            def log_message(self, *args):
                pass

        port = start_http_server(self, OkHandler)

        wrapped_hostnames = []

        class CustomSSLContext:
            def wrap_socket(self, sock, *, server_hostname=None):
                wrapped_hostnames.append(server_hostname)
                return sock

        custom_ctx = CustomSSLContext()

        opener = urllib.request.OpenerDirector()
        opener.add_handler(_PinnedHTTPSHandler(context=custom_ctx))
        req = urllib.request.Request(f"https://cdn.example:{port}/media.m3u8")
        req._bvd_pinned_addrs = ("93.184.216.34",)

        with patch_loopback_connect(port), \
             mock.patch("bvd.http_fetch._DEFAULT_HTTPS_CONTEXT", None), \
             mock.patch("ssl._create_default_https_context", side_effect=AssertionError("shared context should not be created")):
            with opener.open(req, timeout=5) as resp:
                body = resp.read().decode("utf-8")
            self.assertIsNone(http_fetch_mod._DEFAULT_HTTPS_CONTEXT)

        self.assertEqual(body, "#EXTM3U\n")
        self.assertEqual(wrapped_hostnames, ["cdn.example"])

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
