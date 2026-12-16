import errno
import http.cookiejar
import http.server
import socket
import threading
import time
import unittest
import urllib.request
from unittest import mock

import bvd.hls as hls_mod
from bvd.hls import (
    FetchCancelled,
    _PinnedHTTPConnection,
    _PinnedHTTPSConnection,
    _PinnedHTTPSHandler,
    _build_opener,
    _connect_pinned,
    _get_default_https_context,
    _pinned_addrs_for,
    fetch_text,
    hls_summary,
)
from bvd.netguard import _FAILED_ADDRS, clear_dns_cache, clear_failed_addr_cache, validate_public_url

MEDIA = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\na.ts\n#EXTINF:6.0,\nb.ts\n#EXTINF:6.0,\nc.ts\n#EXTINF:4.5,\nd.ts\n"


class HlsSummaryTest(unittest.TestCase):
    def test_master(self):
        self.assertEqual(hls_summary("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n720.m3u8\n"),
                         {"master": True, "live": False, "duration": None, "drm": False})

    def test_vod(self):
        self.assertEqual(hls_summary(MEDIA + "#EXT-X-ENDLIST\n"), {"master": False, "live": False, "duration": 22.5, "drm": False})

    def test_live(self):
        self.assertEqual(hls_summary(MEDIA), {"master": False, "live": True, "duration": 22.5, "drm": False})

    def test_vod_type_without_endlist(self):
        self.assertFalse(hls_summary("#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n" + MEDIA[8:])["live"])

    def test_sample_aes_is_drm(self):
        key = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://drm",KEYFORMAT="com.apple.streamingkeydelivery"\n'
        self.assertTrue(hls_summary("#EXTM3U\n" + key + MEDIA[8:] + "#EXT-X-ENDLIST\n")["drm"])

    def test_widevine_keyformat_is_drm(self):
        key = '#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:x",KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"\n'
        self.assertTrue(hls_summary("#EXTM3U\n" + key + MEDIA[8:])["drm"])

    def test_aes128_is_not_drm(self):
        key = '#EXT-X-KEY:METHOD=AES-128,URI="https://k/key.bin"\n'
        self.assertFalse(hls_summary("#EXTM3U\n" + key + MEDIA[8:])["drm"])


class FetchTextTest(unittest.TestCase):
    def setUp(self):
        clear_dns_cache()
        clear_failed_addr_cache()
        self.addCleanup(clear_dns_cache)
        self.addCleanup(clear_failed_addr_cache)

    def test_rejects_non_http_schemes(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x.m3u8", "data:text/plain,#EXTM3U"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                fetch_text(url, {}, None)

    def test_rejects_non_public_ip_literals(self):
        urls = (
            "http://127.0.0.1/",
            "http://127.0.0.1:8080/secret.m3u8",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://[::ffff:10.0.0.1]/",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/playlist.m3u8",
            "http://172.16.0.1/playlist.m3u8",
            "http://192.168.1.1/playlist.m3u8",
            "http://0.0.0.0/",
            "http://[::]/",
            "http://224.0.0.1/",
            "http://[ff02::1]/",
            "http://[fe80::1]/",
            "http://[fc00::1]/",
            "http://240.0.0.1/",
        )
        for url in urls:
            with self.subTest(url=url), self.assertRaises(ValueError):
                fetch_text(url, {}, None)

    def test_fails_closed_on_dns_error_or_empty_result(self):
        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=socket.gaierror("fail")):
            with self.assertRaises(ValueError):
                validate_public_url("http://nonexistent.invalid/x.m3u8")
        with mock.patch("bvd.netguard.socket.getaddrinfo", return_value=[]):
            with self.assertRaises(ValueError):
                validate_public_url("http://empty.invalid/x.m3u8")

    def test_rejects_hostname_with_any_non_public_address(self):
        mixed = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80)),
        ]
        with mock.patch("bvd.netguard.socket.getaddrinfo", return_value=mixed):
            with self.assertRaises(ValueError):
                fetch_text("http://dual.example/x.m3u8", {}, None)

    def test_rejects_http_redirects_to_loopback(self):
        canary_hits = []

        class CanaryHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                canary_hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"#EXTM3U\n")

            def log_message(self, *args):
                pass

        canary = http.server.HTTPServer(("127.0.0.1", 0), CanaryHandler)
        canary_port = canary.server_address[1]
        canary_thread = threading.Thread(target=canary.serve_forever, daemon=True)
        canary_thread.start()
        self.addCleanup(canary.shutdown)
        self.addCleanup(canary.server_close)

        status_holder = {"code": 302}

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status_holder["code"])
                self.send_header("Location", f"http://127.0.0.1:{canary_port}/ssrf-canary")
                self.end_headers()

            def log_message(self, *args):
                pass

        redirector = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
        redir_port = redirector.server_address[1]
        redir_thread = threading.Thread(target=redirector.serve_forever, daemon=True)
        redir_thread.start()
        self.addCleanup(redirector.shutdown)
        self.addCleanup(redirector.server_close)

        real_create_connection = socket.create_connection
        real_getaddrinfo = socket.getaddrinfo

        def fake_create_connection(address, *args, **kwargs):
            if address == ("93.184.216.34", redir_port):
                return real_create_connection(("127.0.0.1", redir_port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "public.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
            return real_getaddrinfo(host, port, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             mock.patch("bvd.hls.socket.create_connection", side_effect=fake_create_connection):
            for code in (301, 302, 307, 308):
                status_holder["code"] = code
                with self.subTest(status=code), self.assertRaises(ValueError):
                    fetch_text(f"http://public.example:{redir_port}/playlist.m3u8", {}, None)

        self.assertEqual(canary_hits, [])

    def test_pins_validated_ip_and_preserves_host_header(self):
        seen_hosts = []

        class OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen_hosts.append(self.headers.get("Host"))
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.end_headers()
                self.wfile.write(b"#EXTM3U\n#EXT-X-ENDLIST\n")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), OkHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        real_create_connection = socket.create_connection
        real_getaddrinfo = socket.getaddrinfo
        connected_addrs = []

        def fake_create_connection(address, *args, **kwargs):
            connected_addrs.append(address)
            if address == ("93.184.216.34", port):
                return real_create_connection(("127.0.0.1", port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        getaddrinfo_calls = []

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "cdn.example":
                getaddrinfo_calls.append(host)
                # Simulate DNS rebinding if called a second time: first call returns public IP, second returns loopback.
                ip = "93.184.216.34" if len(getaddrinfo_calls) == 1 else "127.0.0.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             mock.patch("bvd.hls.socket.create_connection", side_effect=fake_create_connection):
            body = fetch_text(f"http://cdn.example:{port}/media.m3u8", {}, None)

        self.assertEqual(body, "#EXTM3U\n#EXT-X-ENDLIST\n")
        self.assertEqual(getaddrinfo_calls, ["cdn.example"])
        self.assertEqual(connected_addrs, [("93.184.216.34", port)])
        self.assertEqual(seen_hosts, [f"cdn.example:{port}"])

    def test_https_pins_validated_ip_and_wraps_with_server_hostname(self):
        seen_hosts = []

        class OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen_hosts.append(self.headers.get("Host"))
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.end_headers()
                self.wfile.write(b"#EXTM3U\n#EXT-X-ENDLIST\n")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), OkHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        real_create_connection = socket.create_connection
        real_getaddrinfo = socket.getaddrinfo
        connected_addrs = []
        wrapped_hostnames = []

        class FakeSSLContext:
            post_handshake_auth = None

            def set_alpn_protocols(self, protocols):
                pass

            def wrap_socket(self, sock, *, server_hostname=None):
                wrapped_hostnames.append(server_hostname)
                return sock

        def fake_create_connection(address, *args, **kwargs):
            connected_addrs.append(address)
            if address == ("93.184.216.34", port):
                return real_create_connection(("127.0.0.1", port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        getaddrinfo_calls = []

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "cdn.example":
                getaddrinfo_calls.append(host)
                ip = "93.184.216.34" if len(getaddrinfo_calls) == 1 else "127.0.0.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             mock.patch("bvd.hls.socket.create_connection", side_effect=fake_create_connection), \
             mock.patch("bvd.hls._DEFAULT_HTTPS_CONTEXT", None), \
             mock.patch("ssl._create_default_https_context", return_value=FakeSSLContext()):
            body = fetch_text(f"https://cdn.example:{port}/media.m3u8", {}, None)

        self.assertEqual(body, "#EXTM3U\n#EXT-X-ENDLIST\n")
        self.assertEqual(getaddrinfo_calls, ["cdn.example"])
        self.assertEqual(connected_addrs, [("93.184.216.34", port)])
        self.assertEqual(wrapped_hostnames, ["cdn.example"])
        self.assertEqual(seen_hosts, [f"cdn.example:{port}"])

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
            events.append(("audit", event, args))

        def record_connect(addrs, port, timeout, source_address):
            events.append(("connect_pinned", addrs, port))
            return raw_sock

        conn = _PinnedHTTPSConnection("cdn.example", 443, context=context, pinned_addrs=("93.184.216.34",))
        with mock.patch("bvd.hls.sys.audit", side_effect=record_audit), \
             mock.patch("bvd.hls._connect_pinned", side_effect=record_connect):
            conn.connect()

        self.assertIs(conn.sock, wrapped_sock)
        self.assertEqual(events, [
            ("audit", "http.client.connect", (conn, "cdn.example", 443)),
            ("connect_pinned", ("93.184.216.34",), 443),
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
                with mock.patch("bvd.hls._connect_pinned", return_value=raw_sock):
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
                with mock.patch("bvd.hls._connect_pinned", return_value=raw_sock):
                    with self.assertRaises(OSError) as cm:
                        conn.connect()
                self.assertEqual(cm.exception.errno, errno.EINVAL)
                if scheme == "https":
                    context.wrap_socket.assert_not_called()

    def test_pinned_addrs_for_uses_attached_addrs_or_validates_url(self):
        req = urllib.request.Request("https://cdn.example/playlist.m3u8")
        req._bvd_pinned_addrs = ("93.184.216.34",)
        with mock.patch("bvd.hls.validate_public_url") as validate_mock:
            self.assertEqual(_pinned_addrs_for(req), ("93.184.216.34",))
        validate_mock.assert_not_called()

        for case, attached in (("missing", None), ("none", None), ("empty", ())):
            with self.subTest(case=case):
                fallback_req = urllib.request.Request("https://cdn.example/playlist.m3u8")
                if case != "missing":
                    fallback_req._bvd_pinned_addrs = attached
                with mock.patch("bvd.hls.validate_public_url", return_value=("93.184.216.34",)) as validate_mock:
                    self.assertEqual(_pinned_addrs_for(fallback_req), ("93.184.216.34",))
                validate_mock.assert_called_once_with("https://cdn.example/playlist.m3u8")

        private_req = urllib.request.Request("https://127.0.0.1/playlist.m3u8")
        with self.assertRaises(ValueError):
            _pinned_addrs_for(private_req)

    def test_pinned_addrs_reuses_addresses_without_dns_lookup(self):
        seen_hosts = []

        class OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen_hosts.append(self.headers.get("Host"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"#EXTM3U\n#EXT-X-ENDLIST\n")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), OkHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        real_create_connection = socket.create_connection
        real_getaddrinfo = socket.getaddrinfo
        connected_addrs = []
        hostname_lookups = []

        def fake_create_connection(address, *args, **kwargs):
            connected_addrs.append(address)
            if address == ("93.184.216.34", port):
                return real_create_connection(("127.0.0.1", port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "cdn.example":
                hostname_lookups.append(host)
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             mock.patch("bvd.hls.socket.create_connection", side_effect=fake_create_connection):
            body = fetch_text(
                f"http://cdn.example:{port}/media.m3u8",
                {},
                None,
                pinned_addrs=("93.184.216.34",),
            )

        self.assertEqual(body, "#EXTM3U\n#EXT-X-ENDLIST\n")
        self.assertEqual(hostname_lookups, [])
        self.assertEqual(connected_addrs, [("93.184.216.34", port)])
        self.assertEqual(seen_hosts, [f"cdn.example:{port}"])

    def test_pinned_addrs_rejects_invalid_empty_or_non_public_inputs(self):
        cases = (
            ("http://cdn.example/x.m3u8", ()),
            ("http://cdn.example/x.m3u8", ["93.184.216.34"]),
            ("http://cdn.example/x.m3u8", ("127.0.0.1",)),
            ("http://cdn.example/x.m3u8", ("93.184.216.34", "10.0.0.1")),
            ("http://cdn.example/x.m3u8", ("::1",)),
            ("http://cdn.example/x.m3u8", ("not-an-ip",)),
            ("file:///etc/passwd", ("93.184.216.34",)),
            ("ftp://cdn.example/x.m3u8", ("93.184.216.34",)),
        )
        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")):
            for url, addrs in cases:
                with self.subTest(url=url, addrs=addrs), self.assertRaises(ValueError):
                    fetch_text(url, {}, None, pinned_addrs=addrs)

    def test_cookieless_fetch_reuses_module_opener(self):
        class OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"#EXTM3U\n")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), OkHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        real_create_connection = socket.create_connection

        def fake_create_connection(address, *args, **kwargs):
            if address == ("93.184.216.34", port):
                return real_create_connection(("127.0.0.1", port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        with mock.patch("bvd.hls.urllib.request.OpenerDirector") as opener_cls, \
             mock.patch("bvd.hls.socket.create_connection", side_effect=fake_create_connection):
            self.assertEqual(fetch_text(f"http://cdn.example:{port}/a.m3u8", {}, None, pinned_addrs=("93.184.216.34",)), "#EXTM3U\n")
            self.assertEqual(fetch_text(f"http://cdn.example:{port}/b.m3u8", {}, None, pinned_addrs=("93.184.216.34",)), "#EXTM3U\n")

        opener_cls.assert_not_called()

    def test_redirect_validates_target_even_when_pinned_addrs_passed(self):
        canary_hits = []

        class CanaryHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                canary_hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"#EXTM3U\n")

            def log_message(self, *args):
                pass

        canary = http.server.HTTPServer(("127.0.0.1", 0), CanaryHandler)
        canary_port = canary.server_address[1]
        canary_thread = threading.Thread(target=canary.serve_forever, daemon=True)
        canary_thread.start()
        self.addCleanup(canary.shutdown)
        self.addCleanup(canary.server_close)

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{canary_port}/ssrf")
                self.end_headers()

            def log_message(self, *args):
                pass

        redirector = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
        redir_port = redirector.server_address[1]
        redir_thread = threading.Thread(target=redirector.serve_forever, daemon=True)
        redir_thread.start()
        self.addCleanup(redirector.shutdown)
        self.addCleanup(redirector.server_close)

        real_create_connection = socket.create_connection

        def fake_create_connection(address, *args, **kwargs):
            if address == ("93.184.216.34", redir_port):
                return real_create_connection(("127.0.0.1", redir_port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        with mock.patch("bvd.hls.socket.create_connection", side_effect=fake_create_connection):
            with self.assertRaises(ValueError):
                fetch_text(
                    f"http://public.example:{redir_port}/playlist.m3u8",
                    {},
                    None,
                    pinned_addrs=("93.184.216.34",),
                )

        self.assertEqual(canary_hits, [])

    def test_cancel_event_interrupts_stalled_fetch_promptly(self):
        preset = threading.Event()
        preset.set()
        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")):
            with self.assertRaises(FetchCancelled):
                fetch_text("http://cdn.example/x.m3u8", {}, None, cancel_event=preset)

        for mode in ("headers", "body"):
            with self.subTest(mode=mode):
                accepted = threading.Event()
                release = threading.Event()
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(("127.0.0.1", 0))
                srv.listen(1)
                port = srv.getsockname()[1]

                def serve():
                    try:
                        conn, _ = srv.accept()
                    except OSError:
                        return
                    with conn:
                        conn.settimeout(2.0)
                        try:
                            conn.recv(4096)
                        except OSError:
                            pass
                        if mode == "body":
                            try:
                                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1024\r\n\r\n#EXTM3U\n")
                            except OSError:
                                pass
                        accepted.set()
                        release.wait(timeout=5.0)

                srv_thread = threading.Thread(target=serve, daemon=True)
                srv_thread.start()
                self.addCleanup(release.set)
                self.addCleanup(srv.close)

                from bvd import netguard as netguard_mod
                real_create = netguard_mod._create_nonblocking_socket

                def fake_create_nonblocking(addr, target_port, source_address=None):
                    if (addr, target_port) == ("93.184.216.34", port):
                        return real_create("127.0.0.1", port, source_address)
                    return real_create(addr, target_port, source_address)

                cancel = threading.Event()
                outcome = {}

                def run_fetch():
                    try:
                        fetch_text(
                            f"http://cdn.example:{port}/stalled.m3u8",
                            {},
                            None,
                            timeout=15,
                            pinned_addrs=("93.184.216.34",),
                            cancel_event=cancel,
                        )
                    except BaseException as exc:
                        outcome["exc"] = exc

                with mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_create_nonblocking):
                    worker = threading.Thread(target=run_fetch)
                    worker.start()
                    self.assertTrue(accepted.wait(timeout=2.0), "server did not accept connection")
                    started = time.monotonic()
                    cancel.set()
                    worker.join(timeout=2.0)
                    elapsed = time.monotonic() - started
                    release.set()

                self.assertFalse(worker.is_alive())
                self.assertIsInstance(outcome.get("exc"), FetchCancelled)
                self.assertLess(elapsed, 0.2)

    def _make_stalled_socket(self, cleanup_peers: list[socket.socket]):
        a, b = socket.socketpair()
        a.setblocking(False)
        b.setblocking(False)
        a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        b.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        while True:
            try:
                a.send(b"x" * 4096)
            except BlockingIOError:
                break
        cleanup_peers.append(b)

        class _Stalled:
            def __init__(self, sock_obj):
                self._sock = sock_obj
                self.closed = False

            def fileno(self):
                return self._sock.fileno()

            def connect_ex(self, _address):
                return errno.EINPROGRESS

            def getsockopt(self, level, optname):
                return self._sock.getsockopt(level, optname)

            def setsockopt(self, *args, **kwargs):
                self._sock.setsockopt(*args, **kwargs)

            def settimeout(self, value):
                self._sock.settimeout(value)

            def shutdown(self, how):
                self._sock.shutdown(how)

            def close(self):
                self.closed = True
                self._sock.close()

        return _Stalled(a)

    def test_multi_ip_racing_staggers_past_stalled_ip_and_demotes_it(self):
        from bvd import netguard as netguard_mod

        class OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"#EXTM3U\n#EXT-X-ENDLIST\n")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), OkHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        cleanup_peers: list[socket.socket] = []
        self.addCleanup(lambda: [s.close() for s in cleanup_peers])
        real_create = netguard_mod._create_nonblocking_socket
        attempts = []

        def fake_create_nonblocking(addr, target_port, source_address=None):
            attempts.append((addr, target_port))
            if addr == "2606:2800:220:1::1":
                return self._make_stalled_socket(cleanup_peers), (addr, target_port)
            if (addr, target_port) == ("93.184.216.34", port):
                return real_create("127.0.0.1", port, source_address)
            return real_create(addr, target_port, source_address)

        addrs = ("2606:2800:220:1::1", "93.184.216.34")
        with mock.patch("bvd.netguard._CONNECT_STAGGER_DELAY", 0.08), \
             mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_create_nonblocking):
            started = time.monotonic()
            body1 = fetch_text(f"http://cdn.example:{port}/media.m3u8", {}, None, timeout=3.0, pinned_addrs=addrs)
            elapsed1 = time.monotonic() - started
            first_attempts = list(attempts)

            attempts.clear()
            started = time.monotonic()
            body2 = fetch_text(f"http://cdn.example:{port}/media.m3u8", {}, None, timeout=3.0, pinned_addrs=addrs)
            elapsed2 = time.monotonic() - started
            second_attempts = list(attempts)

        self.assertEqual(body1, "#EXTM3U\n#EXT-X-ENDLIST\n")
        self.assertEqual(body2, "#EXTM3U\n#EXT-X-ENDLIST\n")
        self.assertGreaterEqual(elapsed1, 0.06)
        self.assertLess(elapsed1, 1.0)
        self.assertEqual(first_attempts, [("2606:2800:220:1::1", port), ("93.184.216.34", port)])
        self.assertLess(elapsed2, 0.2)
        self.assertEqual(second_attempts, [("93.184.216.34", port)])

    def test_cancel_event_interrupts_stalled_connect_promptly(self):
        cases = (
            ("single_ip", ("93.184.216.34",)),
            ("multi_ip", ("2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34")),
        )
        for name, addrs in cases:
            with self.subTest(case=name):
                clear_failed_addr_cache()
                entered = threading.Event()
                cleanup_peers: list[socket.socket] = []
                self.addCleanup(lambda peers=cleanup_peers: [s.close() for s in peers])
                stalled_socks = []

                def stalled_create_nonblocking(addr, target_port, source_address=None):
                    stalled = self._make_stalled_socket(cleanup_peers)
                    stalled_socks.append(stalled)
                    entered.set()
                    return stalled, (addr, target_port)

                cancel = threading.Event()
                outcome = {}

                def run_fetch():
                    try:
                        fetch_text(
                            "http://cdn.example:80/stalled.m3u8",
                            {},
                            None,
                            timeout=15.0,
                            pinned_addrs=addrs,
                            cancel_event=cancel,
                        )
                    except BaseException as exc:
                        outcome["exc"] = exc

                with mock.patch("bvd.netguard._CONNECT_STAGGER_DELAY", 0.5), \
                     mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=stalled_create_nonblocking):
                    worker = threading.Thread(target=run_fetch)
                    worker.start()
                    self.assertTrue(entered.wait(timeout=2.0), "connect attempt did not start")
                    started = time.monotonic()
                    cancel.set()
                    worker.join(timeout=2.0)
                    elapsed = time.monotonic() - started

                self.assertFalse(worker.is_alive())
                self.assertIsInstance(outcome.get("exc"), FetchCancelled)
                self.assertLess(elapsed, 0.2)
                self.assertEqual(len(_FAILED_ADDRS), 0)
                self.assertTrue(stalled_socks)
                for sock in stalled_socks:
                    self.assertTrue(sock.closed)
                    self.assertEqual(sock.fileno(), -1)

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
                        sock = _connect_pinned(addrs, 443, timeout_arg, ("127.0.0.1", 0))
                    self.addCleanup(sock.close)

                    expected_timeout = None if timeout_arg is None else socket.getdefaulttimeout()
                    self.assertEqual(sock.gettimeout(), expected_timeout)
                    self.assertEqual(sock.getsockname()[0], "127.0.0.1")
                    self.assertNotEqual(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY), 0)
                    self.assertEqual(seen_addrs[0], (addrs[0], 443))
                    self.assertEqual(seen_source_addrs[0], ("127.0.0.1", 0))


class ValidatePublicUrlTest(unittest.TestCase):
    def test_pinned_addrs_returns_public_addresses_without_dns_lookup(self):
        cases = (
            ("http://cdn.example/x.m3u8", ("93.184.216.34",)),
            ("https://cdn.example:8443/x.m3u8", ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")),
        )
        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")):
            for url, addrs in cases:
                with self.subTest(url=url, addrs=addrs):
                    self.assertEqual(validate_public_url(url, pinned_addrs=addrs), addrs)

    def test_pinned_addrs_rejects_invalid_empty_or_non_public_inputs(self):
        cases = (
            ("http://cdn.example/x.m3u8", ()),
            ("http://cdn.example/x.m3u8", ["93.184.216.34"]),
            ("http://cdn.example/x.m3u8", (123,)),
            ("http://cdn.example/x.m3u8", (None,)),
            ("http://cdn.example/x.m3u8", ("",)),
            ("http://cdn.example/x.m3u8", ("not-an-ip",)),
            ("http://cdn.example/x.m3u8", ("127.0.0.1",)),
            ("http://cdn.example/x.m3u8", ("93.184.216.34", "10.0.0.1")),
            ("http://cdn.example/x.m3u8", ("::1",)),
            ("http://cdn.example/x.m3u8", ("::ffff:127.0.0.1",)),
            ("file:///etc/passwd", ("93.184.216.34",)),
            ("ftp://cdn.example/x.m3u8", ("93.184.216.34",)),
            ("", ("93.184.216.34",)),
            (None, ("93.184.216.34",)),
        )
        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")):
            for url, addrs in cases:
                with self.subTest(url=url, addrs=addrs), self.assertRaises(ValueError):
                    validate_public_url(url, pinned_addrs=addrs)

    def test_rejects_malformed_ports_and_missing_hostnames(self):
        bad_urls = (
            "http://cdn.example:abc/x.m3u8",
            "http://cdn.example:99999/x.m3u8",
            "http:///x.m3u8",
            "https://",
        )
        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")):
            for url in bad_urls:
                for pinned_addrs in (None, ("93.184.216.34",)):
                    with self.subTest(url=url, pinned_addrs=pinned_addrs), self.assertRaises(ValueError):
                        validate_public_url(url, pinned_addrs=pinned_addrs)


class PinnedHTTPSHandlerSSLContextTest(unittest.TestCase):
    def setUp(self):
        clear_dns_cache()
        clear_failed_addr_cache()
        self.addCleanup(clear_dns_cache)
        self.addCleanup(clear_failed_addr_cache)

    def test_handler_init_does_not_eagerly_create_ssl_context(self):
        with mock.patch("bvd.hls._DEFAULT_HTTPS_CONTEXT", None), \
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

        server = http.server.HTTPServer(("127.0.0.1", 0), RedirectAndOkHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        real_create_connection = socket.create_connection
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

        def fake_create_connection(address, *args, **kwargs):
            if address in (("93.184.216.34", port), ("93.184.216.35", port)):
                return real_create_connection(("127.0.0.1", port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "public.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
            if host == "cdn.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             mock.patch("bvd.hls.socket.create_connection", side_effect=fake_create_connection), \
             mock.patch("bvd.hls._DEFAULT_HTTPS_CONTEXT", None), \
             mock.patch("ssl._create_default_https_context", return_value=fake_ctx) as create_ctx:
            # 1. HTTPS redirect hop (public.example -> cdn.example): 2 HTTPS connections.
            body1 = fetch_text(f"https://public.example:{port}/redir", {}, None)
            # 2. Repeated cookieless HTTPS request: 1 HTTPS connection.
            body2 = fetch_text(f"https://cdn.example:{port}/media.m3u8", {}, None)
            # 3. Separate cookie-bearing opener constructing a new _PinnedHTTPSHandler: 1 HTTPS connection.
            cookie_opener = _build_opener(http.cookiejar.CookieJar())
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

        server = http.server.HTTPServer(("127.0.0.1", 0), OkHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        real_create_connection = socket.create_connection
        wrapped_hostnames = []

        class CustomSSLContext:
            def wrap_socket(self, sock, *, server_hostname=None):
                wrapped_hostnames.append(server_hostname)
                return sock

        custom_ctx = CustomSSLContext()

        def fake_create_connection(address, *args, **kwargs):
            if address == ("93.184.216.34", port):
                return real_create_connection(("127.0.0.1", port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        opener = urllib.request.OpenerDirector()
        opener.add_handler(_PinnedHTTPSHandler(context=custom_ctx))
        req = urllib.request.Request(f"https://cdn.example:{port}/media.m3u8")
        req._bvd_pinned_addrs = ("93.184.216.34",)

        with mock.patch("bvd.hls.socket.create_connection", side_effect=fake_create_connection), \
             mock.patch("bvd.hls._DEFAULT_HTTPS_CONTEXT", None), \
             mock.patch("ssl._create_default_https_context", side_effect=AssertionError("shared context should not be created")):
            with opener.open(req, timeout=5) as resp:
                body = resp.read().decode("utf-8")
            self.assertIsNone(hls_mod._DEFAULT_HTTPS_CONTEXT)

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

        with mock.patch("bvd.hls._DEFAULT_HTTPS_CONTEXT", None), \
             mock.patch("ssl._create_default_https_context", side_effect=slow_create) as create_ctx:
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(worker_count)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

        self.assertEqual(create_ctx.call_count, 1)
        self.assertEqual(len(created), 1)
        self.assertTrue(all(ctx is created[0] for ctx in results))


if __name__ == "__main__":
    unittest.main()
