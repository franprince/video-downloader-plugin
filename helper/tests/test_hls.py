import errno
import http.cookiejar
import http.server
import socket
import sys
import threading
import time
import unittest
import urllib.error
from unittest import mock

from bvd.cookiefile import build_cookie_jar
from bvd.hls import (
    FetchCancelled,
    close_hls_pool,
    fetch_text,
    fetch_text_with_url,
    hls_summary,
    parse_master_playlist,
    probe_hls,
)
from bvd.probe import is_same_site
from bvd.netguard import (
    _FAILED_ADDRS,
    UnresolvableHostError,
    clear_dns_cache,
    clear_failed_addr_cache,
    validate_public_url,
)
from tests._http_harness import patch_loopback_connect, start_http_server, start_route_server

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
        close_hls_pool()
        self.addCleanup(clear_dns_cache)
        self.addCleanup(clear_failed_addr_cache)
        self.addCleanup(close_hls_pool)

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

        canary_port = start_http_server(self, CanaryHandler)

        status_holder = {"code": 302}

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status_holder["code"])
                self.send_header("Location", f"http://127.0.0.1:{canary_port}/ssrf-canary")
                self.end_headers()

            def log_message(self, *args):
                pass

        redir_port = start_http_server(self, RedirectHandler)

        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "public.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
            return real_getaddrinfo(host, port, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             patch_loopback_connect(redir_port):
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

        port = start_http_server(self, OkHandler)

        real_getaddrinfo = socket.getaddrinfo
        connected_addrs = []
        getaddrinfo_calls = []

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "cdn.example":
                getaddrinfo_calls.append(host)
                # Simulate DNS rebinding if called a second time: first call returns public IP, second returns loopback.
                ip = "93.184.216.34" if len(getaddrinfo_calls) == 1 else "127.0.0.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             patch_loopback_connect(port, recorded_addrs=connected_addrs):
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

        port = start_http_server(self, OkHandler)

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

        getaddrinfo_calls = []

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "cdn.example":
                getaddrinfo_calls.append(host)
                ip = "93.184.216.34" if len(getaddrinfo_calls) == 1 else "127.0.0.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             patch_loopback_connect(port, recorded_addrs=connected_addrs), \
             mock.patch("bvd.http_fetch._DEFAULT_HTTPS_CONTEXT", None), \
             mock.patch("ssl._create_default_https_context", return_value=FakeSSLContext()):
            body = fetch_text(f"https://cdn.example:{port}/media.m3u8", {}, None)

        self.assertEqual(body, "#EXTM3U\n#EXT-X-ENDLIST\n")
        self.assertEqual(getaddrinfo_calls, ["cdn.example"])
        self.assertEqual(connected_addrs, [("93.184.216.34", port)])
        self.assertEqual(wrapped_hostnames, ["cdn.example"])
        self.assertEqual(seen_hosts, [f"cdn.example:{port}"])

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

        port = start_http_server(self, OkHandler)

        real_getaddrinfo = socket.getaddrinfo
        connected_addrs = []
        hostname_lookups = []

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "cdn.example":
                hostname_lookups.append(host)
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             patch_loopback_connect(port, recorded_addrs=connected_addrs):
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

        port = start_http_server(self, OkHandler)

        with mock.patch("bvd.http_fetch.urllib.request.OpenerDirector") as opener_cls, \
             patch_loopback_connect(port):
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

        canary_port = start_http_server(self, CanaryHandler)

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{canary_port}/ssrf")
                self.end_headers()

            def log_message(self, *args):
                pass

        redir_port = start_http_server(self, RedirectHandler)

        with patch_loopback_connect(redir_port):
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

                with patch_loopback_connect(port):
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

        port = start_http_server(self, OkHandler)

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


class ParseMasterPlaylistTest(unittest.TestCase):
    def test_extracts_unique_descending_heights_resolved_urls_and_best_variant(self):
        master = (
            "#EXTM3U\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,NAME="RESOLUTION=9999x9999"\n'
            "360/index.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\n"
            "1080/index.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720\n"
            "/abs/720.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=5200000,RESOLUTION=1920x1080\n"
            "https://other.example/1080-alt.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=128000\n"
            "audio.m3u8\n"
        )
        parsed = parse_master_playlist(master, "https://cdn.example/v2/master.m3u8")
        self.assertEqual(parsed["heights"], [1080, 720, 360])
        self.assertEqual(
            parsed["childUrls"],
            [
                "https://cdn.example/v2/360/index.m3u8",
                "https://cdn.example/v2/1080/index.m3u8",
                "https://cdn.example/abs/720.m3u8",
                "https://other.example/1080-alt.m3u8",
                "https://cdn.example/v2/audio.m3u8",
            ],
        )
        self.assertEqual(parsed["bestUrl"], "https://cdn.example/v2/1080/index.m3u8")
        self.assertFalse(parsed["drm"])

    def test_heightless_master_selects_first_child(self):
        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=128000\n"
            "first.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=256000\n"
            "second.m3u8\n"
        )
        parsed = parse_master_playlist(master, "https://cdn.example/live/master.m3u8")
        self.assertEqual(parsed["heights"], [])
        self.assertEqual(
            parsed["childUrls"],
            ["https://cdn.example/live/first.m3u8", "https://cdn.example/live/second.m3u8"],
        )
        self.assertEqual(parsed["bestUrl"], "https://cdn.example/live/first.m3u8")

    def test_session_key_drm_detection(self):
        fairplay = (
            "#EXTM3U\n"
            '#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="skd://drm",KEYFORMAT="com.apple.streamingkeydelivery"\n'
            "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            "720.m3u8\n"
        )
        self.assertTrue(parse_master_playlist(fairplay, "https://cdn.example/m.m3u8")["drm"])

        aes128 = (
            "#EXTM3U\n"
            '#EXT-X-SESSION-KEY:METHOD=AES-128,URI="https://cdn.example/key.bin"\n'
            "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            "720.m3u8\n"
        )
        self.assertFalse(parse_master_playlist(aes128, "https://cdn.example/m.m3u8")["drm"])

    def test_audio_and_video_renditions_are_children_but_not_variants(self):
        master = (
            "#EXTM3U\n"
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",URI="a1/prog.m3u8"\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Commentary",DEFAULT=NO\n'
            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="sub",NAME="TYPE=AUDIO",URI="s1/prog.m3u8"\n'
            '#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="cam",NAME="Angle 2",URI="https://alt.example/cam2.m3u8"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720,AUDIO="aud"\n'
            "v720/prog.m3u8\n"
        )
        parsed = parse_master_playlist(master, "https://cdn.example/m/master.m3u8")
        self.assertEqual(parsed["childUrls"], [
            "https://cdn.example/m/v720/prog.m3u8",
            "https://cdn.example/m/a1/prog.m3u8",
            "https://alt.example/cam2.m3u8",
        ])
        self.assertEqual(parsed["heights"], [720])
        self.assertEqual(parsed["bestUrl"], "https://cdn.example/m/v720/prog.m3u8")

        audio_only = '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="x",URI="a.m3u8"\n'
        self.assertIsNone(parse_master_playlist(audio_only, "https://cdn.example/m.m3u8")["bestUrl"])

    def test_master_without_variant_uri_returns_none_best_url(self):
        master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
        parsed = parse_master_playlist(master, "https://cdn.example/m.m3u8")
        self.assertIsNone(parsed["bestUrl"])
        self.assertEqual(parsed["childUrls"], [])


class ProbeHlsTest(unittest.TestCase):
    def setUp(self):
        clear_dns_cache()
        clear_failed_addr_cache()
        close_hls_pool()
        self.addCleanup(clear_dns_cache)
        self.addCleanup(clear_failed_addr_cache)
        self.addCleanup(close_hls_pool)

    def test_fetch_text_with_url_returns_final_post_redirect_url(self):
        routes: dict[str, tuple[int, dict[str, str], bytes]] = {
            "/v2/master.m3u8": (200, {}, b"#EXTM3U\n#EXT-X-ENDLIST\n"),
        }
        port, hits = start_route_server(self, routes)
        routes["/start.m3u8"] = (302, {"Location": f"http://93.184.216.35:{port}/v2/master.m3u8"}, b"")

        with patch_loopback_connect(port):
            text, final_url = fetch_text_with_url(
                f"http://93.184.216.34:{port}/start.m3u8",
                {},
                None,
                pinned_addrs=("93.184.216.34",),
            )
        self.assertEqual(text, "#EXTM3U\n#EXT-X-ENDLIST\n")
        self.assertEqual(final_url, f"http://93.184.216.35:{port}/v2/master.m3u8")
        self.assertEqual(hits, ["/start.m3u8", "/v2/master.m3u8"])

    def test_direct_media_playlist_single_request(self):
        routes = {"/media.m3u8": (200, {}, (MEDIA + "#EXT-X-ENDLIST\n").encode())}
        port, hits = start_route_server(self, routes)
        url = f"http://93.184.216.34:{port}/media.m3u8"
        with patch_loopback_connect(port):
            res = probe_hls(url, {}, None, pinned_addrs=("93.184.216.34",))
        self.assertEqual(res, {
            "live": False,
            "duration": 22.5,
            "drm": False,
            "heights": [],
            "childUrls": [url],
        })
        self.assertEqual(hits, ["/media.m3u8"])

    def test_master_playlist_resolves_after_redirect_and_fetches_highest_variant(self):
        master_body = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            "720.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=3000,RESOLUTION=1920x1080\n"
            "1080.m3u8\n"
        ).encode()
        routes = {}
        port, hits = start_route_server(self, routes)
        routes["/redir.m3u8"] = (302, {"Location": f"http://93.184.216.35:{port}/v2/master.m3u8"}, b"")
        routes["/v2/master.m3u8"] = (200, {}, master_body)
        routes["/v2/1080.m3u8"] = (200, {}, MEDIA.encode())

        url = f"http://93.184.216.34:{port}/redir.m3u8"
        with patch_loopback_connect(port):
            res = probe_hls(url, {}, None, pinned_addrs=("93.184.216.34",))
        self.assertEqual(res, {
            "live": True,
            "duration": 22.5,
            "drm": False,
            "heights": [1080, 720],
            "childUrls": [
                f"http://93.184.216.35:{port}/v2/720.m3u8",
                f"http://93.184.216.35:{port}/v2/1080.m3u8",
            ],
        })
        self.assertEqual(hits, ["/redir.m3u8", "/v2/master.m3u8", "/v2/1080.m3u8"])

    def test_fallback_on_non_m3u8_http_403_and_nested_master(self):
        nested_master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\ninner.m3u8\n".encode()
        routes = {
            "/html.m3u8": (200, {}, b"<html>not a playlist</html>"),
            "/forbidden.m3u8": (403, {}, b"forbidden"),
            "/outer.m3u8": (200, {}, nested_master),
            "/inner.m3u8": (200, {}, nested_master),
        }
        port, _hits = start_route_server(self, routes)
        with patch_loopback_connect(port):
            for path in ("/html.m3u8", "/forbidden.m3u8", "/outer.m3u8"):
                with self.subTest(path=path):
                    res = probe_hls(
                        f"http://93.184.216.34:{port}{path}",
                        {},
                        None,
                        pinned_addrs=("93.184.216.34",),
                    )
                    self.assertIsNone(res)

    def test_ssrf_value_error_on_variant_propagates_without_fallback(self):
        evil_master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            "http://127.0.0.1:8080/internal.m3u8\n"
        ).encode()
        routes = {"/evil.m3u8": (200, {}, evil_master)}
        port, _hits = start_route_server(self, routes)
        with patch_loopback_connect(port):
            with self.assertRaises(ValueError) as cm:
                probe_hls(
                    f"http://93.184.216.34:{port}/evil.m3u8",
                    {},
                    None,
                    pinned_addrs=("93.184.216.34",),
                )
        self.assertNotIsInstance(cm.exception, UnresolvableHostError)

    def test_unresolvable_variant_host_falls_back_without_fetching_it(self):
        # yt-dlp only needs the master to list the stream, so a variant host that doesn't resolve
        # hands the probe to it (None) instead of failing it, as before in-process probing.
        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            "http://unresolvable.invalid/v.m3u8\n"
        ).encode()
        routes = {"/m.m3u8": (200, {}, master)}
        port, hits = start_route_server(self, routes)
        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, *args, **kwargs):
            if host == "unresolvable.invalid":
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
            return real_getaddrinfo(host, *args, **kwargs)

        with patch_loopback_connect(port), \
             mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo):
            res = probe_hls(f"http://93.184.216.34:{port}/m.m3u8", {}, None, pinned_addrs=("93.184.216.34",))
        self.assertIsNone(res)
        self.assertEqual(hits, ["/m.m3u8"])

    def test_cookie_isolation_with_same_site_callback(self):
        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            "https://93.184.216.35/720.m3u8\n"
        )
        seen_cookies = []

        def fake_fetch(url, headers, cookies, timeout=15, *, pinned_addrs=None, cancel_event=None):
            seen_cookies.append((url, cookies))
            if url.endswith("master.m3u8"):
                return master, url
            return MEDIA + "#EXT-X-ENDLIST\n", url

        jar = http.cookiejar.CookieJar()
        with mock.patch("bvd.hls.fetch_text_with_url", side_effect=fake_fetch):
            res = probe_hls(
                "https://93.184.216.34/master.m3u8",
                {},
                jar,
                pinned_addrs=("93.184.216.34",),
                same_site=lambda a, b: False,
            )
        self.assertIsNotNone(res)
        self.assertEqual(seen_cookies, [
            ("https://93.184.216.34/master.m3u8", jar),
            ("https://93.184.216.35/720.m3u8", None),
        ])

    def test_authenticated_probe_hls_without_yt_dlp_reuses_opener_and_isolates_cross_site(self):
        received: list[tuple[str, str | None]] = []
        routes: dict[str, bytes] = {}

        class CookieCaptureHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.path, self.headers.get("Cookie")))
                body = routes[self.path]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        port = start_http_server(self, CookieCaptureHandler)
        routes["/same-master.m3u8"] = (
            f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\nhttp://cdn.bitfan.net:{port}/720.m3u8\n"
        ).encode()
        routes["/cross-master.m3u8"] = (
            f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\nhttp://other.example:{port}/720.m3u8\n"
        ).encode()
        routes["/720.m3u8"] = (MEDIA + "#EXT-X-ENDLIST\n").encode()

        cookies = [
            {"name": "sub", "value": "ok", "domain": ".bitfan.net", "path": "/", "secure": False,
             "httpOnly": True, "hostOnly": False},
            {"name": "host", "value": "only", "domain": "www.bitfan.net", "path": "/", "secure": False,
             "httpOnly": False, "hostOnly": True},
            {"name": "sec", "value": "https-only", "domain": ".bitfan.net", "path": "/", "secure": True,
             "httpOnly": False, "hostOnly": False},
            {"name": "other", "value": "leak", "domain": ".other.example", "path": "/", "secure": False,
             "httpOnly": False, "hostOnly": False},
        ]

        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host in ("www.bitfan.net", "cdn.bitfan.net", "other.example"):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        blocked = {"yt_dlp": None, "yt_dlp.cookies": None}
        with mock.patch.dict(sys.modules, blocked), \
             mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             patch_loopback_connect(port):
            # Same-site master + variant with pre-built CookieJar: jar reused without rebuilding, cookies sent to both (with hostOnly isolation).
            with mock.patch("bvd.hls.build_cookie_jar", wraps=build_cookie_jar) as build_jar:
                res = probe_hls(
                    f"http://www.bitfan.net:{port}/same-master.m3u8",
                    {},
                    build_cookie_jar(cookies),
                    pinned_addrs=("93.184.216.34",),
                    same_site=is_same_site,
                )
            self.assertIsNotNone(res)
            self.assertEqual(res["heights"], [720])
            self.assertEqual(build_jar.call_count, 0)
            self.assertEqual(len(received), 2)
            self.assertIn("sub=ok", received[0][1] or "")
            self.assertIn("host=only", received[0][1] or "")
            self.assertNotIn("sec=", received[0][1] or "")
            self.assertEqual(received[1], ("/720.m3u8", "sub=ok"))

            # Cross-site variant with raw cookie list: 1 CookieJar built, cross-site variant omits Cookie header.
            received.clear()
            with mock.patch("bvd.hls.build_cookie_jar", wraps=build_cookie_jar) as build_jar:
                res = probe_hls(
                    f"http://www.bitfan.net:{port}/cross-master.m3u8",
                    {},
                    cookies,
                    pinned_addrs=("93.184.216.34",),
                    same_site=is_same_site,
                )
            self.assertIsNotNone(res)
            self.assertEqual(build_jar.call_count, 1)
            self.assertEqual(len(received), 2)
            self.assertIn("sub=ok", received[0][1] or "")
            self.assertEqual(received[1], ("/720.m3u8", None))

    def test_timeout_budget_enforced_across_both_fetches(self):
        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            "https://93.184.216.34/720.m3u8\n"
        )
        timeouts_seen = []

        def slow_first_fetch(url, headers, cookie_path, timeout=15, *, pinned_addrs=None, cancel_event=None):
            timeouts_seen.append(timeout)
            time.sleep(0.08)
            return master, url

        with mock.patch("bvd.hls.fetch_text_with_url", side_effect=slow_first_fetch):
            with self.assertRaises(TimeoutError):
                probe_hls(
                    "https://93.184.216.34/master.m3u8",
                    {},
                    None,
                    timeout=0.05,
                    pinned_addrs=("93.184.216.34",),
                )
        self.assertEqual(len(timeouts_seen), 1)

        with mock.patch("bvd.hls.fetch_text_with_url", side_effect=urllib.error.URLError(TimeoutError("timed out"))):
            with self.assertRaises(TimeoutError):
                probe_hls(
                    "https://93.184.216.34/master.m3u8",
                    {},
                    None,
                    timeout=5.0,
                    pinned_addrs=("93.184.216.34",),
                )

    def test_pre_fetch_cancellation_skips_fetch_and_variant_dns(self):
        cancel = threading.Event()
        cancel.set()
        with (
            mock.patch("bvd.hls.fetch_text_with_url", side_effect=AssertionError("should not fetch")),
            self.assertRaises(FetchCancelled),
        ):
            probe_hls(
                "https://93.184.216.34/master.m3u8",
                {},
                None,
                pinned_addrs=("93.184.216.34",),
                cancel_event=cancel,
            )

        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            "https://variant.example/720.m3u8\n"
        )
        cancel_after_master = threading.Event()
        calls: list[str] = []

        def fetch_then_cancel(url, headers, cookie_path, timeout=15, *, pinned_addrs=None, cancel_event=None):
            calls.append(url)
            cancel_after_master.set()
            return master, url

        with (
            mock.patch("bvd.hls.fetch_text_with_url", side_effect=fetch_then_cancel),
            mock.patch("bvd.hls.validate_public_url", side_effect=AssertionError("should not resolve variant")),
            self.assertRaises(FetchCancelled),
        ):
            probe_hls(
                "https://93.184.216.34/master.m3u8",
                {},
                None,
                pinned_addrs=("93.184.216.34",),
                cancel_event=cancel_after_master,
            )
        self.assertEqual(calls, ["https://93.184.216.34/master.m3u8"])

    def test_post_error_cancellation_translates_to_fetch_cancelled(self):
        cancel_initial = threading.Event()

        def fail_and_cancel_initial(url, headers, cookie_path, timeout=15, *, pinned_addrs=None, cancel_event=None):
            cancel_initial.set()
            raise OSError("connection reset")

        with (
            mock.patch("bvd.hls.fetch_text_with_url", side_effect=fail_and_cancel_initial),
            self.assertRaises(FetchCancelled),
        ):
            probe_hls(
                "https://93.184.216.34/master.m3u8",
                {},
                None,
                pinned_addrs=("93.184.216.34",),
                cancel_event=cancel_initial,
            )

        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            "https://93.184.216.35/720.m3u8\n"
        )
        cancel_variant = threading.Event()

        def fail_and_cancel_variant(url, headers, cookie_path, timeout=15, *, pinned_addrs=None, cancel_event=None):
            if url.endswith("master.m3u8"):
                return master, url
            cancel_variant.set()
            raise OSError("connection reset")

        with (
            mock.patch("bvd.hls.fetch_text_with_url", side_effect=fail_and_cancel_variant),
            self.assertRaises(FetchCancelled),
        ):
            probe_hls(
                "https://93.184.216.34/master.m3u8",
                {},
                None,
                pinned_addrs=("93.184.216.34",),
                cancel_event=cancel_variant,
            )

    def test_initial_unresolvable_host_error_propagates(self):
        with (
            mock.patch("bvd.hls.fetch_text_with_url", side_effect=UnresolvableHostError("could not resolve host")),
            self.assertRaises(UnresolvableHostError),
        ):
            probe_hls(
                "https://93.184.216.34/master.m3u8",
                {},
                None,
                pinned_addrs=("93.184.216.34",),
            )

    def test_variant_unresolvable_host_error_during_fetch_falls_back(self):
        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            "https://93.184.216.35/720.m3u8\n"
        )

        def fake_fetch(url, headers, cookie_path, timeout=15, *, pinned_addrs=None, cancel_event=None):
            if url.endswith("master.m3u8"):
                return master, url
            raise UnresolvableHostError("redirect host unresolvable")

        with (
            mock.patch("bvd.hls.fetch_text_with_url", side_effect=fake_fetch),
            self.assertLogs("bvd.hls", level="DEBUG") as logs,
        ):
            res = probe_hls(
                "https://93.184.216.34/master.m3u8",
                {},
                None,
                pinned_addrs=("93.184.216.34",),
            )
        self.assertIsNone(res)
        self.assertTrue(
            any("in-process HLS variant host unresolvable for https://93.184.216.35/720.m3u8" in m for m in logs.output)
        )


class HlsKeepAlivePoolTest(unittest.TestCase):
    def setUp(self):
        clear_dns_cache()
        clear_failed_addr_cache()
        close_hls_pool()
        self.addCleanup(clear_dns_cache)
        self.addCleanup(clear_failed_addr_cache)
        self.addCleanup(close_hls_pool)

    def test_keep_alive_reuses_connection_for_probe_hls_and_consecutive_fetch_text(self):
        accepted = []
        seen_conn_headers = []
        master_body = (
            b"#EXTM3U\n"
            b"#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            b"720.m3u8\n"
            b"#EXT-X-STREAM-INF:BANDWIDTH=3000,RESOLUTION=1920x1080\n"
            b"1080.m3u8\n"
        )
        variant_body = (MEDIA + "#EXT-X-ENDLIST\n").encode()

        class CountingServer(http.server.HTTPServer):
            def get_request(self):
                sock, addr = super().get_request()
                accepted.append(addr)
                return sock, addr

        class KeepAliveHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_GET(self):
                seen_conn_headers.append(self.headers.get("Connection"))
                body = master_body if self.path == "/master.m3u8" else variant_body
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        port = start_http_server(self, KeepAliveHandler, server_cls=CountingServer)
        self.addCleanup(close_hls_pool)
        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "cdn.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             patch_loopback_connect(port):
            # Cold probe_hls fetches master + variant over a single TCP connection.
            res = probe_hls(
                f"http://cdn.example:{port}/master.m3u8",
                {},
                None,
                pinned_addrs=("93.184.216.34",),
            )
            self.assertIsNotNone(res)
            self.assertEqual(res["heights"], [1080, 720])
            self.assertEqual(len(accepted), 1)

            # Consecutive fetch_text calls reuse the same pooled connection.
            for i in range(4):
                text = fetch_text(
                    f"http://cdn.example:{port}/v{i}.m3u8",
                    {},
                    None,
                    pinned_addrs=("93.184.216.34",),
                )
                self.assertEqual(text, MEDIA + "#EXT-X-ENDLIST\n")

        self.assertEqual(len(accepted), 1)
        self.assertEqual(len(seen_conn_headers), 6)
        for hdr in seen_conn_headers:
            self.assertIsNotNone(hdr)
            self.assertEqual(hdr.lower(), "keep-alive")
            self.assertNotIn("close", hdr.lower())

    def test_max_bytes_truncation_closes_socket_without_pooling(self):
        accepted = []
        mode = {"chunked": False}

        class CountingServer(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def get_request(self):
                sock, addr = super().get_request()
                accepted.append(addr)
                return sock, addr

        class LargeHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_GET(self):
                if self.path == "/big.m3u8":
                    payload = b"#EXTM3U\n" + (b"A" * 256)
                    self.send_response(200)
                    self.send_header("Connection", "keep-alive")
                    if mode["chunked"]:
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        try:
                            self.wfile.write(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n0\r\n\r\n")
                        except OSError:
                            pass
                    else:
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        try:
                            self.wfile.write(payload)
                        except OSError:
                            pass
                    return
                body = b"#EXTM3U\n#EXT-X-ENDLIST\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        port = start_http_server(self, LargeHandler, server_cls=CountingServer)
        self.addCleanup(close_hls_pool)

        with patch_loopback_connect(port), mock.patch("bvd.hls._MAX_BYTES", 64):
            for chunked in (False, True):
                with self.subTest(chunked=chunked):
                    close_hls_pool()
                    accepted.clear()
                    mode["chunked"] = chunked

                    truncated = fetch_text(
                        f"http://cdn.example:{port}/big.m3u8",
                        {},
                        None,
                        pinned_addrs=("93.184.216.34",),
                    )
                    self.assertEqual(len(truncated), 64)
                    self.assertEqual(len(accepted), 1)

                    # Dirty truncated socket must NOT be pooled; next fetch opens a new connection.
                    clean = fetch_text(
                        f"http://cdn.example:{port}/small.m3u8",
                        {},
                        None,
                        pinned_addrs=("93.184.216.34",),
                    )
                    self.assertEqual(clean, "#EXTM3U\n#EXT-X-ENDLIST\n")
                    self.assertEqual(len(accepted), 2)

    def test_cookies_do_not_leak_between_pooled_requests(self):
        accepted = []
        seen_cookies = []

        class CountingServer(http.server.HTTPServer):
            def get_request(self):
                sock, addr = super().get_request()
                accepted.append(addr)
                return sock, addr

        class CookieHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_GET(self):
                seen_cookies.append((self.path, self.headers.get("Cookie")))
                body = b"#EXTM3U\n#EXT-X-ENDLIST\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.send_header("Set-Cookie", "server_token=from_resp; Path=/")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        port = start_http_server(self, CookieHandler, server_cls=CountingServer)
        self.addCleanup(close_hls_pool)

        cookies = [
            {
                "name": "sid",
                "value": "secret123",
                "domain": "cdn.example",
                "path": "/",
                "secure": False,
                "httpOnly": False,
                "hostOnly": True,
                "expirationDate": 2147483647,
            }
        ]
        with patch_loopback_connect(port):
            # 1. Authenticated request with cookies sends Cookie and pools the socket.
            fetch_text(
                f"http://cdn.example:{port}/auth.m3u8",
                {},
                cookies,
                pinned_addrs=("93.184.216.34",),
            )
            # 2. Cookieless request reuses the SAME socket and must NOT send any Cookie.
            fetch_text(
                f"http://cdn.example:{port}/anon.m3u8",
                {},
                None,
                pinned_addrs=("93.184.216.34",),
            )

        self.assertEqual(len(accepted), 1)
        self.assertEqual(
            seen_cookies,
            [
                ("/auth.m3u8", "sid=secret123"),
                ("/anon.m3u8", None),
            ],
        )

    def test_stale_pooled_socket_retries_cleanly_once(self):
        accepted = []
        server_sockets = []
        drop_next = {"armed": False}

        class TrackingServer(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def get_request(self):
                sock, addr = super().get_request()
                accepted.append(addr)
                server_sockets.append(sock)
                return sock, addr

        class FlakyHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_GET(self):
                if drop_next["armed"]:
                    drop_next["armed"] = False
                    self.close_connection = True
                    return
                body = b"#EXTM3U\n#EXT-X-ENDLIST\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        port = start_http_server(self, FlakyHandler, server_cls=TrackingServer)
        self.addCleanup(close_hls_pool)

        with patch_loopback_connect(port):
            # 1. Populate pool.
            self.assertEqual(
                fetch_text(f"http://cdn.example:{port}/1.m3u8", {}, None, pinned_addrs=("93.184.216.34",)),
                "#EXTM3U\n#EXT-X-ENDLIST\n",
            )
            self.assertEqual(len(accepted), 1)

            # 2. Server closes socket while idle; acquire discards it and opens fresh connection.
            try:
                server_sockets[0].shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            server_sockets[0].close()

            self.assertEqual(
                fetch_text(f"http://cdn.example:{port}/2.m3u8", {}, None, pinned_addrs=("93.184.216.34",)),
                "#EXTM3U\n#EXT-X-ENDLIST\n",
            )
            self.assertEqual(len(accepted), 2)

            # 3. Server drops reused socket mid-request without replying; single clean retry succeeds.
            drop_next["armed"] = True
            self.assertEqual(
                fetch_text(f"http://cdn.example:{port}/3.m3u8", {}, None, pinned_addrs=("93.184.216.34",)),
                "#EXTM3U\n#EXT-X-ENDLIST\n",
            )
            self.assertEqual(len(accepted), 3)

    def test_cancel_event_aborts_reused_socket_promptly_without_poisoning_pool(self):
        accepted = []
        stalled_hit = threading.Event()
        release_stall = threading.Event()
        stall_armed = {"value": False}

        class TrackingServer(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def get_request(self):
                sock, addr = super().get_request()
                accepted.append(addr)
                return sock, addr

        class StallOnSecondHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_GET(self):
                if stall_armed["value"]:
                    stall_armed["value"] = False
                    stalled_hit.set()
                    release_stall.wait(timeout=5.0)
                    self.close_connection = True
                    return
                body = b"#EXTM3U\n#EXT-X-ENDLIST\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        port = start_http_server(self, StallOnSecondHandler, server_cls=TrackingServer)
        self.addCleanup(close_hls_pool)
        self.addCleanup(release_stall.set)

        with patch_loopback_connect(port):
            # 1. Populate pool with a keep-alive connection.
            self.assertEqual(
                fetch_text(f"http://cdn.example:{port}/warm.m3u8", {}, None, pinned_addrs=("93.184.216.34",)),
                "#EXTM3U\n#EXT-X-ENDLIST\n",
            )
            self.assertEqual(len(accepted), 1)

            # 2. Stall on the reused socket and cancel; must abort in < 200ms without retrying.
            stall_armed["value"] = True
            cancel = threading.Event()
            outcome = {}

            def run_cancelled():
                try:
                    fetch_text(
                        f"http://cdn.example:{port}/stalled.m3u8",
                        {},
                        None,
                        timeout=15.0,
                        pinned_addrs=("93.184.216.34",),
                        cancel_event=cancel,
                    )
                except BaseException as exc:
                    outcome["exc"] = exc

            worker = threading.Thread(target=run_cancelled)
            worker.start()
            self.assertTrue(stalled_hit.wait(timeout=2.0), "reused socket request did not reach server")
            started = time.monotonic()
            cancel.set()
            worker.join(timeout=2.0)
            elapsed = time.monotonic() - started
            release_stall.set()

            self.assertFalse(worker.is_alive())
            self.assertIsInstance(outcome.get("exc"), FetchCancelled)
            self.assertLess(elapsed, 0.2)
            self.assertEqual(len(accepted), 1)

            # 3. Subsequent request must open a fresh socket (aborted socket was not returned to pool).
            self.assertEqual(
                fetch_text(f"http://cdn.example:{port}/after.m3u8", {}, None, pinned_addrs=("93.184.216.34",)),
                "#EXTM3U\n#EXT-X-ENDLIST\n",
            )
            self.assertEqual(len(accepted), 2)

    def test_redirect_drains_body_strips_host_and_enforces_hop_limit(self):
        accepted = []
        seen_hosts = []

        class CountingServer(http.server.HTTPServer):
            def get_request(self):
                sock, addr = super().get_request()
                accepted.append(addr)
                return sock, addr

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_GET(self):
                seen_hosts.append((self.path, self.headers.get("Host")))
                if self.path == "/start.m3u8":
                    body = b"redirecting"
                    self.send_response(302)
                    self.send_header("Location", "/next file.m3u8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/next%20file.m3u8":
                    body = b"#EXTM3U\n#EXT-X-ENDLIST\n"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/loop":
                    self.send_response(302)
                    self.send_header("Location", "/loop")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        port = start_http_server(self, RedirectHandler, server_cls=CountingServer)
        self.addCleanup(close_hls_pool)
        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "cdn.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             patch_loopback_connect(port):
            text, final_url = fetch_text_with_url(
                f"http://cdn.example:{port}/start.m3u8",
                {"Host": "override.example"},
                None,
                pinned_addrs=("93.184.216.34",),
            )
            self.assertEqual(text, "#EXTM3U\n#EXT-X-ENDLIST\n")
            self.assertEqual(final_url, f"http://cdn.example:{port}/next%20file.m3u8")
            self.assertEqual(len(accepted), 1)
            self.assertEqual(
                seen_hosts,
                [
                    ("/start.m3u8", "override.example"),
                    ("/next%20file.m3u8", f"cdn.example:{port}"),
                ],
            )

            # An HTTPError, not a ValueError, so run_probe falls back to yt-dlp.
            with self.assertRaisesRegex(urllib.error.HTTPError, "too many redirects"):
                fetch_text_with_url(
                    f"http://cdn.example:{port}/loop",
                    {},
                    None,
                    pinned_addrs=("93.184.216.34",),
                )


if __name__ == "__main__":
    unittest.main()


class HlsPooledFetchRegressionTest(unittest.TestCase):
    """Behaviour the pooled HLS fetch must keep from the urllib opener it replaced."""

    def setUp(self):
        clear_dns_cache()
        clear_failed_addr_cache()
        close_hls_pool()
        self.addCleanup(clear_dns_cache)
        self.addCleanup(clear_failed_addr_cache)
        self.addCleanup(close_hls_pool)

    def _serve(self, handler_cls):
        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

        return start_http_server(self, handler_cls, server_cls=Server)

    def test_redirect_loop_falls_back_to_yt_dlp_instead_of_refusing_the_url(self):
        class LoopHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                n = int(self.path.rsplit("/", 1)[1].split(".")[0])
                self.send_response(302)
                self.send_header("Location", f"/loop/{n + 1}.m3u8")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        port = self._serve(LoopHandler)
        url = f"http://93.184.216.34:{port}/loop/0.m3u8"
        with patch_loopback_connect(port):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                fetch_text(url, {}, None, pinned_addrs=("93.184.216.34",))
            # run_probe reports a ValueError as a refused URL and skips the yt-dlp fallback.
            self.assertNotIsInstance(ctx.exception, ValueError)
            self.assertIsNone(probe_hls(url, {}, None, pinned_addrs=("93.184.216.34",)))

    def test_timeout_on_a_reused_socket_is_not_retried(self):
        requests = []
        release = threading.Event()
        self.addCleanup(release.set)

        class StallSecondHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                requests.append(self.path)
                if self.path == "/stall.m3u8":
                    release.wait(5)
                    return
                body = MEDIA.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        port = self._serve(StallSecondHandler)
        with patch_loopback_connect(port):
            fetch_text(f"http://93.184.216.34:{port}/ok.m3u8", {}, None, pinned_addrs=("93.184.216.34",))
            started = time.monotonic()
            with self.assertRaises(OSError):
                fetch_text(
                    f"http://93.184.216.34:{port}/stall.m3u8", {}, None, 0.5,
                    pinned_addrs=("93.184.216.34",),
                )
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.95)  # one timeout, not two
        self.assertEqual(requests, ["/ok.m3u8", "/stall.m3u8"])

    def test_sends_a_default_user_agent_unless_the_caller_sets_one(self):
        agents = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                agents.append(self.headers.get("User-Agent"))
                body = MEDIA.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        port = self._serve(Handler)
        url = f"http://93.184.216.34:{port}/a.m3u8"
        with patch_loopback_connect(port):
            fetch_text(url, {}, None, pinned_addrs=("93.184.216.34",))
            fetch_text(url, {"User-Agent": "Custom/1"}, None, pinned_addrs=("93.184.216.34",))
        self.assertEqual(agents, [f"Python-urllib/{sys.version_info[0]}.{sys.version_info[1]}", "Custom/1"])
