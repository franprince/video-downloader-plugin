import base64
import http.server
import os
import pathlib
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from bvd import http_fetch, thumbnail
from bvd.netguard import clear_dns_cache, clear_failed_addr_cache
from bvd.thumbnail import (
    MAX_REDIRECTS,
    MAX_THUMBNAIL_BYTES,
    _ThumbnailConnectionPool,
    close_thumbnail_pool,
    fetch_thumbnail,
)

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _start_server(handler_cls):
    server = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


class FetchThumbnailTest(unittest.TestCase):
    def setUp(self):
        clear_dns_cache()
        clear_failed_addr_cache()
        close_thumbnail_pool()
        self.addCleanup(clear_dns_cache)
        self.addCleanup(clear_failed_addr_cache)
        self.addCleanup(close_thumbnail_pool)

    def _route_public_ip_to_local(self, port_map: dict[tuple[str, int], int]):
        real_create_connection = socket.create_connection

        def fake_create_connection(address, *args, **kwargs):
            if address in port_map:
                return real_create_connection(("127.0.0.1", port_map[address]), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        return fake_create_connection

    def test_fetches_valid_image_types_and_returns_data_uri(self):
        cases = (
            ("image/png", "image/png"),
            ("image/jpeg; charset=binary", "image/jpeg"),
            ("image/jpg", "image/jpeg"),
            ("image/webp", "image/webp"),
            ("image/gif", "image/gif"),
        )
        state = {"ct": "image/png"}
        seen_headers = []

        class ImageHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen_headers.append(dict(self.headers.items()))
                self.send_response(200)
                self.send_header("Content-Type", state["ct"])
                self.send_header("Content-Length", str(len(PNG_1X1)))
                self.end_headers()
                self.wfile.write(PNG_1X1)

            def log_message(self, *args):
                pass

        server, port = _start_server(ImageHandler)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        with mock.patch(
            "bvd.netguard.socket.create_connection",
            side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
        ):
            for header_ct, expected_ct in cases:
                state["ct"] = header_ct
                with self.subTest(content_type=header_ct):
                    data_url = fetch_thumbnail(
                        f"http://cdn.example:{port}/thumb.img",
                        pinned_addrs=("93.184.216.34",),
                    )
                    self.assertEqual(
                        data_url,
                        f"data:{expected_ct};base64,{base64.b64encode(PNG_1X1).decode('ascii')}",
                    )

        for hdrs in seen_headers:
            lower = {k.lower(): v for k, v in hdrs.items()}
            self.assertNotIn("cookie", lower)
            self.assertNotIn("authorization", lower)
            self.assertNotIn("referer", lower)
            self.assertEqual(lower.get("host"), f"cdn.example:{port}")

    def test_rejects_disallowed_content_types_including_svg(self):
        state = {"ct": "image/svg+xml"}

        class BadTypeHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                if state["ct"] is not None:
                    self.send_header("Content-Type", state["ct"])
                self.end_headers()
                self.wfile.write(b"<svg xmlns='http://www.w3.org/2000/svg'/>")

            def log_message(self, *args):
                pass

        server, port = _start_server(BadTypeHandler)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        with mock.patch(
            "bvd.netguard.socket.create_connection",
            side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
        ):
            for bad_ct in ("image/svg+xml", "text/html", "application/octet-stream", "text/plain", "", None):
                state["ct"] = bad_ct
                with self.subTest(content_type=bad_ct), self.assertRaises(ValueError):
                    fetch_thumbnail(
                        f"http://cdn.example:{port}/bad",
                        pinned_addrs=("93.184.216.34",),
                    )

    def test_enforces_size_cap_and_rejects_empty_body(self):
        state = {"mode": "declared-large"}

        class SizeHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                if state["mode"] == "declared-large":
                    self.send_header("Content-Length", str(MAX_THUMBNAIL_BYTES + 1))
                    self.end_headers()
                elif state["mode"] == "streamed-large":
                    self.end_headers()
                    self.wfile.write(b"x" * 2048)
                elif state["mode"] == "empty":
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def log_message(self, *args):
                pass

        server, port = _start_server(SizeHandler)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        with mock.patch(
            "bvd.netguard.socket.create_connection",
            side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
        ):
            state["mode"] = "declared-large"
            with self.assertRaises(ValueError):
                fetch_thumbnail(f"http://cdn.example:{port}/big", pinned_addrs=("93.184.216.34",))

            state["mode"] = "streamed-large"
            with self.assertRaises(ValueError):
                fetch_thumbnail(f"http://cdn.example:{port}/stream", max_bytes=1024, pinned_addrs=("93.184.216.34",))

            state["mode"] = "empty"
            with self.assertRaises(ValueError):
                fetch_thumbnail(f"http://cdn.example:{port}/empty", pinned_addrs=("93.184.216.34",))

    def test_pins_validated_ip_against_dns_rebinding(self):
        class OkHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(PNG_1X1)

            def log_message(self, *args):
                pass

        server, port = _start_server(OkHandler)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        real_getaddrinfo = socket.getaddrinfo
        getaddrinfo_calls = []

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "rebind.example":
                getaddrinfo_calls.append(host)
                ip = "93.184.216.34" if len(getaddrinfo_calls) == 1 else "127.0.0.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             mock.patch(
                 "bvd.netguard.socket.create_connection",
                 side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
             ):
            data_url = fetch_thumbnail(f"http://rebind.example:{port}/thumb.png")

        self.assertTrue(data_url.startswith("data:image/png;base64,"))
        self.assertEqual(getaddrinfo_calls, ["rebind.example"])

    def test_blocks_non_public_dns_and_literals_without_connecting(self):
        connect_calls = []

        def fail_connect(*args, **kwargs):
            connect_calls.append(args)
            raise AssertionError("socket.create_connection must not be called")

        with mock.patch("bvd.netguard.socket.create_connection", side_effect=fail_connect):
            for bad_url in (
                "http://127.0.0.1/canary.png",
                "http://169.254.169.254/latest/meta-data/",
                "http://10.0.0.1/canary.png",
                "http://192.168.1.1/canary.png",
                "http://[::1]/canary.png",
                "http://[::7f00:1]/canary.png",
                "http://[fec0::1]/canary.png",
                "file:///etc/passwd",
            ):
                with self.subTest(url=bad_url), self.assertRaises(ValueError):
                    fetch_thumbnail(bad_url)

            for resolved_ip in ("127.0.0.1", "169.254.169.254", "10.0.0.5", "192.168.1.5", "::1", "::7f00:1"):
                with self.subTest(resolved_ip=resolved_ip):
                    family = socket.AF_INET6 if ":" in resolved_ip else socket.AF_INET
                    sockaddr = (resolved_ip, 80, 0, 0) if family == socket.AF_INET6 else (resolved_ip, 80)
                    with mock.patch(
                        "bvd.netguard.socket.getaddrinfo",
                        return_value=[(family, socket.SOCK_STREAM, 6, "", sockaddr)],
                    ):
                        with self.assertRaises(ValueError):
                            fetch_thumbnail("http://evil-dns.example/thumb.png")

        self.assertEqual(connect_calls, [])

    def test_blocks_redirects_to_loopback_and_never_forwards_cookies(self):
        canary_hits = []

        class CanaryHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                canary_hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(PNG_1X1)

            def log_message(self, *args):
                pass

        canary, canary_port = _start_server(CanaryHandler)
        self.addCleanup(canary.shutdown)
        self.addCleanup(canary.server_close)

        status_holder = {"code": 302}

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status_holder["code"])
                self.send_header("Set-Cookie", "session=secret; Path=/")
                self.send_header("Location", f"http://127.0.0.1:{canary_port}/internal-canary")
                self.end_headers()

            def log_message(self, *args):
                pass

        redirector, redir_port = _start_server(RedirectHandler)
        self.addCleanup(redirector.shutdown)
        self.addCleanup(redirector.server_close)

        with mock.patch(
            "bvd.netguard.socket.create_connection",
            side_effect=self._route_public_ip_to_local({("93.184.216.34", redir_port): redir_port}),
        ):
            for code in (301, 302, 307, 308):
                status_holder["code"] = code
                with self.subTest(status=code), self.assertRaises(ValueError):
                    fetch_thumbnail(
                        f"http://public.example:{redir_port}/thumb-redirect.png",
                        pinned_addrs=("93.184.216.34",),
                    )

        self.assertEqual(canary_hits, [])

    def test_enforces_redirect_hop_limit_and_drops_set_cookie(self):
        seen_cookies = []

        class ChainHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen_cookies.append(self.headers.get("Cookie"))
                step = int(self.path.rsplit("/", 1)[-1])
                if step > 0:
                    self.send_response(302)
                    self.send_header("Set-Cookie", f"hop={step}; Path=/")
                    self.send_header("Location", f"http://public.example:{port}/{step - 1}")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(PNG_1X1)

            def log_message(self, *args):
                pass

        server, port = _start_server(ChainHandler)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "public.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             mock.patch(
                 "bvd.netguard.socket.create_connection",
                 side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
             ):
            # Exactly MAX_REDIRECTS (3) hops succeeds without carrying cookies.
            data_url = fetch_thumbnail(f"http://public.example:{port}/{MAX_REDIRECTS}")
            self.assertTrue(data_url.startswith("data:image/png;base64,"))
            self.assertEqual(seen_cookies, [None] * (MAX_REDIRECTS + 1))

            # MAX_REDIRECTS + 1 (4) hops is rejected.
            with self.assertRaises(ValueError):
                fetch_thumbnail(f"http://public.example:{port}/{MAX_REDIRECTS + 1}")

    def test_enforces_short_timeout(self):
        release = threading.Event()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def stall():
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                release.wait(timeout=5.0)

        threading.Thread(target=stall, daemon=True).start()
        self.addCleanup(release.set)
        self.addCleanup(srv.close)

        with mock.patch(
            "bvd.netguard.socket.create_connection",
            side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
        ):
            with self.assertRaises(OSError):
                fetch_thumbnail(
                    f"http://slow.example:{port}/thumb.png",
                    timeout=0.15,
                    pinned_addrs=("93.184.216.34",),
                )

    def test_https_reuses_shared_ssl_context_across_redirects_and_requests(self):
        class ChainHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                step = int(self.path.rsplit("/", 1)[-1])
                if step > 0:
                    self.send_response(302)
                    self.send_header("Location", f"https://public.example:{port}/{step - 1}")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(PNG_1X1)

            def log_message(self, *args):
                pass

        server, port = _start_server(ChainHandler)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        real_getaddrinfo = socket.getaddrinfo
        wrapped_hostnames = []

        class FakeSSLContext:
            post_handshake_auth = None

            def set_alpn_protocols(self, protocols):
                pass

            def wrap_socket(self, sock, *, server_hostname=None):
                wrapped_hostnames.append(server_hostname)
                return sock

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "public.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             mock.patch(
                 "bvd.netguard.socket.create_connection",
                 side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
             ), \
             mock.patch("bvd.http_fetch._DEFAULT_HTTPS_CONTEXT", None), \
             mock.patch("ssl._create_default_https_context", return_value=FakeSSLContext()) as create_ctx:
            data_url_1 = fetch_thumbnail(f"https://public.example:{port}/2")
            data_url_2 = fetch_thumbnail(f"https://public.example:{port}/0")

        expected = f"data:image/png;base64,{base64.b64encode(PNG_1X1).decode('ascii')}"
        self.assertEqual(data_url_1, expected)
        self.assertEqual(data_url_2, expected)
        self.assertEqual(create_ctx.call_count, 1)
        self.assertEqual(wrapped_hostnames, ["public.example"] * 4)

    def test_keep_alive_reuses_single_tcp_connection_across_six_requests(self):
        accepted = []
        seen_conn_headers = []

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
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(PNG_1X1)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(PNG_1X1)

            def log_message(self, *args):
                pass

        server = CountingServer(("127.0.0.1", 0), KeepAliveHandler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(close_thumbnail_pool)

        expected = f"data:image/png;base64,{base64.b64encode(PNG_1X1).decode('ascii')}"
        with mock.patch(
            "bvd.netguard.socket.create_connection",
            side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
        ):
            for i in range(6):
                data_url = fetch_thumbnail(f"http://93.184.216.34:{port}/thumb-{i}.png")
                self.assertEqual(data_url, expected)

        self.assertEqual(len(accepted), 1)
        self.assertEqual([h.lower() for h in seen_conn_headers], ["keep-alive"] * 6)

    def test_stale_pooled_socket_closed_between_requests_retries_and_succeeds(self):
        accepted = []
        server_sockets = []
        drop_on_second_request = {"armed": False}

        class TrackingServer(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def get_request(self):
                sock, addr = super().get_request()
                accepted.append(addr)
                server_sockets.append(sock)
                return sock, addr

        class FlakyKeepAliveHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_GET(self):
                if drop_on_second_request["armed"]:
                    # Simulate a race where the peer closes right after receiving the request.
                    drop_on_second_request["armed"] = False
                    self.close_connection = True
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(PNG_1X1)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(PNG_1X1)

            def log_message(self, *args):
                pass

        server = TrackingServer(("127.0.0.1", 0), FlakyKeepAliveHandler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(close_thumbnail_pool)

        expected = f"data:image/png;base64,{base64.b64encode(PNG_1X1).decode('ascii')}"
        with mock.patch(
            "bvd.netguard.socket.create_connection",
            side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
        ):
            # 1. Populate the pool with one keep-alive connection.
            self.assertEqual(
                fetch_thumbnail(f"http://cdn.example:{port}/a.png", pinned_addrs=("93.184.216.34",)),
                expected,
            )
            self.assertEqual(len(accepted), 1)

            # 2. Close the server-side socket while idle; liveness check discards it and opens a fresh one.
            try:
                server_sockets[0].shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            server_sockets[0].close()

            self.assertEqual(
                fetch_thumbnail(f"http://cdn.example:{port}/b.png", pinned_addrs=("93.184.216.34",)),
                expected,
            )
            self.assertEqual(len(accepted), 2)

            # 3. Also verify mid-request stale retry: server drops reused socket without replying.
            drop_on_second_request["armed"] = True
            self.assertEqual(
                fetch_thumbnail(f"http://cdn.example:{port}/c.png", pinned_addrs=("93.184.216.34",)),
                expected,
            )
            self.assertEqual(len(accepted), 3)

    def test_discards_pooled_connection_when_pinned_addrs_change(self):
        accepted = []

        class CountingServer(http.server.HTTPServer):
            def get_request(self):
                sock, addr = super().get_request()
                accepted.append(addr)
                return sock, addr

        class KeepAliveHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(PNG_1X1)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(PNG_1X1)

            def log_message(self, *args):
                pass

        server = CountingServer(("127.0.0.1", 0), KeepAliveHandler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(close_thumbnail_pool)

        expected = f"data:image/png;base64,{base64.b64encode(PNG_1X1).decode('ascii')}"
        port_map = {
            ("93.184.216.34", port): port,
            ("93.184.216.35", port): port,
        }
        with mock.patch(
            "bvd.netguard.socket.create_connection",
            side_effect=self._route_public_ip_to_local(port_map),
        ):
            self.assertEqual(
                fetch_thumbnail(f"http://cdn.example:{port}/1.png", pinned_addrs=("93.184.216.34",)),
                expected,
            )
            self.assertEqual(len(accepted), 1)

            # Same host/port but different pinned IP must discard the pooled socket and reconnect.
            self.assertEqual(
                fetch_thumbnail(f"http://cdn.example:{port}/2.png", pinned_addrs=("93.184.216.35",)),
                expected,
            )
            self.assertEqual(len(accepted), 2)

            # Subsequent request matching the new pinned IP reuses connection 2.
            self.assertEqual(
                fetch_thumbnail(f"http://cdn.example:{port}/3.png", pinned_addrs=("93.184.216.35",)),
                expected,
            )
            self.assertEqual(len(accepted), 2)

    def test_redirect_location_with_spaces_and_non_ascii_is_quoted_like_urllib(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                seen.append(self.path)
                if self.path == "/start.png":
                    self.send_response(302)
                    # Raw, unquoted Location, as some servers send it (latin-1 on the wire).
                    self.send_header("Location", "/im\u00e1gen file.png")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/im%E1gen%20file.png":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(PNG_1X1)))
                    self.end_headers()
                    self.wfile.write(PNG_1X1)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(close_thumbnail_pool)

        expected = f"data:image/png;base64,{base64.b64encode(PNG_1X1).decode('ascii')}"
        with mock.patch(
            "bvd.netguard.socket.create_connection",
            side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
        ):
            result = fetch_thumbnail(f"http://93.184.216.34:{port}/start.png", pinned_addrs=("93.184.216.34",))
        self.assertEqual(result, expected)
        self.assertEqual(seen, ["/start.png", "/im%E1gen%20file.png"])

    def test_follows_relative_and_303_redirects_and_closes_pool_cleanly(self):
        accepted = []

        class CountingServer(http.server.HTTPServer):
            def get_request(self):
                sock, addr = super().get_request()
                accepted.append(addr)
                return sock, addr

        class RelativeRedirectHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_GET(self):
                if self.path == "/start/old.png":
                    self.send_response(303)
                    self.send_header("Location", "../final/thumb.png?v=1")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    return
                if self.path == "/final/thumb.png?v=1":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(PNG_1X1)))
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    self.wfile.write(PNG_1X1)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = CountingServer(("127.0.0.1", 0), RelativeRedirectHandler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(close_thumbnail_pool)

        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, p, *args, **kwargs):
            if host == "public.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        expected = f"data:image/png;base64,{base64.b64encode(PNG_1X1).decode('ascii')}"
        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             mock.patch(
                 "bvd.netguard.socket.create_connection",
                 side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
             ):
            self.assertEqual(fetch_thumbnail(f"http://public.example:{port}/start/old.png"), expected)
            self.assertEqual(len(accepted), 1)

            # Closing the pool drops the idle socket, forcing a new TCP connection on the next fetch.
            close_thumbnail_pool()
            self.assertEqual(fetch_thumbnail(f"http://public.example:{port}/final/thumb.png?v=1"), expected)
            self.assertEqual(len(accepted), 2)

    @unittest.skipUnless(shutil.which("openssl"), "openssl CLI required for loopback TLS test")
    def test_https_keep_alive_reuses_tls_socket_and_separates_ssl_contexts(self):
        accepted = []

        with tempfile.TemporaryDirectory() as tmpdir:
            cert_path = os.path.join(tmpdir, "cert.pem")
            key_path = os.path.join(tmpdir, "key.pem")
            subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048",
                    "-keyout", key_path, "-out", cert_path,
                    "-days", "1", "-nodes",
                    "-subj", "/CN=cdn.example",
                    "-addext", "subjectAltName=DNS:cdn.example",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
            client_ctx_1 = ssl.create_default_context(cafile=cert_path)
            client_ctx_2 = ssl.create_default_context(cafile=cert_path)

            class TLSServer(http.server.ThreadingHTTPServer):
                daemon_threads = True

                def get_request(self):
                    sock, addr = super().get_request()
                    accepted.append(addr)
                    return server_ctx.wrap_socket(sock, server_side=True), addr

            class KeepAliveHandler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"
                disable_nagle_algorithm = True

                def do_GET(self):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(PNG_1X1)))
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    self.wfile.write(PNG_1X1)

                def log_message(self, *args):
                    pass

            server = TLSServer(("127.0.0.1", 0), KeepAliveHandler)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            self.addCleanup(close_thumbnail_pool)

            expected = f"data:image/png;base64,{base64.b64encode(PNG_1X1).decode('ascii')}"
            with mock.patch(
                "bvd.netguard.socket.create_connection",
                side_effect=self._route_public_ip_to_local({("93.184.216.34", port): port}),
            ):
                with mock.patch.object(http_fetch, "_DEFAULT_HTTPS_CONTEXT", client_ctx_1):
                    for i in range(4):
                        self.assertEqual(
                            fetch_thumbnail(
                                f"https://cdn.example:{port}/img-{i}.png",
                                pinned_addrs=("93.184.216.34",),
                            ),
                            expected,
                        )
                    self.assertEqual(len(accepted), 1)

                # Switching SSLContext must not reuse the socket pooled under client_ctx_1.
                with mock.patch.object(http_fetch, "_DEFAULT_HTTPS_CONTEXT", client_ctx_2):
                    self.assertEqual(
                        fetch_thumbnail(
                            f"https://cdn.example:{port}/img-other-ctx.png",
                            pinned_addrs=("93.184.216.34",),
                        ),
                        expected,
                    )
                    self.assertEqual(len(accepted), 2)

    def test_pool_enforces_per_host_total_and_ttl_limits(self):
        pool = _ThumbnailConnectionPool(max_per_host=2, max_total=3, idle_timeout=10.0)

        def make_fake_conn(addr="93.184.216.34"):
            conn = mock.Mock()
            conn.sock = mock.Mock()
            conn.connected_addr = addr
            return conn

        c1, c2, c3, c4 = (make_fake_conn() for _ in range(4))
        with mock.patch("bvd.thumbnail._is_idle_socket_alive", return_value=True):
            # Per-host cap of 2 evicts c1 when c3 is released.
            pool.release("https", "a.example", 443, None, c1)
            pool.release("https", "a.example", 443, None, c2)
            pool.release("https", "a.example", 443, None, c3)
            c1.close.assert_called_once()
            c2.close.assert_not_called()

            # Total cap of 3: adding b.example (c4) fits; adding c.example evicts LRU host (a.example's c2).
            pool.release("https", "b.example", 443, None, c4)
            c5 = make_fake_conn()
            pool.release("https", "c.example", 443, None, c5)
            c2.close.assert_called_once()

            # Expired entries are purged on acquire.
            with mock.patch("bvd.thumbnail.time.monotonic", return_value=1e12):
                self.assertIsNone(pool.acquire("https", "c.example", 443, None, ("93.184.216.34",)))
            c5.close.assert_called_once()

            pool.close_all()
            c3.close.assert_called_once()
            c4.close.assert_called_once()


class ThumbnailUserAgentTest(unittest.TestCase):
    def setUp(self):
        close_thumbnail_pool()
        self.addCleanup(close_thumbnail_pool)

    def test_fetcher_sends_a_browser_user_agent(self):
        agents = [value for name, value in thumbnail._get_request_headers() if name.lower() == "user-agent"]
        self.assertEqual(len(agents), 1)
        self.assertTrue(agents[0].startswith("Mozilla/"))
        self.assertNotIn("Python-urllib", agents[0])

        seen_user_agents = []

        class UAHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_GET(self):
                seen_user_agents.append(self.headers.get("User-Agent"))
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(PNG_1X1)))
                self.end_headers()
                self.wfile.write(PNG_1X1)

            def log_message(self, *args):
                pass

        server, port = _start_server(UAHandler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(close_thumbnail_pool)

        real_create_connection = socket.create_connection

        def route_local(address, *args, **kwargs):
            if address == ("93.184.216.34", port):
                return real_create_connection(("127.0.0.1", port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        with mock.patch("bvd.netguard.socket.create_connection", side_effect=route_local):
            fetch_thumbnail(f"http://cdn.example:{port}/ua.png", pinned_addrs=("93.184.216.34",))

        self.assertEqual(len(seen_user_agents), 1)
        self.assertTrue(seen_user_agents[0].startswith("Mozilla/"))
        self.assertNotIn("Python-urllib", seen_user_agents[0])

    def test_user_agent_uses_yt_dlp_header_and_falls_back_on_errors(self):
        fake_yt_dlp = types.ModuleType("yt_dlp")
        fake_utils = types.ModuleType("yt_dlp.utils")
        fake_networking = types.ModuleType("yt_dlp.utils.networking")
        fake_networking.std_headers = {"User-Agent": "Mozilla/5.0 TestAgent"}
        fake_modules = {
            "yt_dlp": fake_yt_dlp,
            "yt_dlp.utils": fake_utils,
            "yt_dlp.utils.networking": fake_networking,
        }
        with mock.patch.dict(sys.modules, fake_modules):
            self.assertEqual(thumbnail._user_agent(), "Mozilla/5.0 TestAgent")

        fake_networking_missing_key = types.ModuleType("yt_dlp.utils.networking")
        fake_networking_missing_key.std_headers = {}
        with mock.patch.dict(sys.modules, {**fake_modules, "yt_dlp.utils.networking": fake_networking_missing_key}):
            self.assertEqual(thumbnail._user_agent(), "Mozilla/5.0")

        with mock.patch.dict(sys.modules, {"yt_dlp": None, "yt_dlp.utils": None, "yt_dlp.utils.networking": None}):
            self.assertEqual(thumbnail._user_agent(), "Mozilla/5.0")

    def test_importing_host_does_not_eagerly_import_yt_dlp(self):
        helper_dir = str(pathlib.Path(__file__).resolve().parents[1])
        with tempfile.TemporaryDirectory() as stub_dir:
            pkg_dir = pathlib.Path(stub_dir) / "yt_dlp"
            (pkg_dir / "utils").mkdir(parents=True)
            (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
            (pkg_dir / "utils" / "__init__.py").write_text("", encoding="utf-8")
            (pkg_dir / "utils" / "networking.py").write_text(
                'std_headers = {"User-Agent": "Mozilla/5.0 Stub"}\n',
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["PYTHONPATH"] = os.pathsep.join([helper_dir, stub_dir])
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import sys, bvd.host, bvd.thumbnail; "
                        "loaded = [m for m in sys.modules if m == 'yt_dlp' or m.startswith('yt_dlp.')]; "
                        "assert loaded == [], f'unexpected yt_dlp imports: {loaded}'; "
                        "assert bvd.thumbnail._REQUEST_HEADERS is None"
                    ),
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_get_request_headers_is_thread_safe_and_builds_once(self):
        worker_count = 8
        barrier = threading.Barrier(worker_count)
        results: list[object] = []
        results_lock = threading.Lock()
        real_build = thumbnail._request_headers

        def slow_build():
            return real_build()

        with mock.patch.object(thumbnail, "_REQUEST_HEADERS", None), \
             mock.patch.object(thumbnail, "_request_headers", side_effect=slow_build) as build_mock:
            def worker():
                barrier.wait(timeout=5.0)
                headers = thumbnail._get_request_headers()
                with results_lock:
                    results.append(headers)

            threads = [threading.Thread(target=worker) for _ in range(worker_count)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

        self.assertEqual(build_mock.call_count, 1)
        self.assertEqual(len(results), worker_count)
        self.assertEqual(len({id(r) for r in results}), 1)

    def test_get_request_headers_retries_after_build_failure(self):
        real_headers = thumbnail._request_headers()
        with mock.patch.object(thumbnail, "_REQUEST_HEADERS", None), \
             mock.patch.object(
                 thumbnail,
                 "_request_headers",
                 side_effect=[RuntimeError("transient failure"), real_headers],
             ) as build_mock:
            with self.assertRaises(RuntimeError):
                thumbnail._get_request_headers()
            self.assertIsNone(thumbnail._REQUEST_HEADERS)
            self.assertIs(thumbnail._get_request_headers(), real_headers)
            self.assertEqual(build_mock.call_count, 2)


if __name__ == "__main__":
    unittest.main()


class ThumbnailStartupTest(unittest.TestCase):
    def test_importing_the_host_does_not_load_yt_dlp(self):
        # yt-dlp is only needed for the User-Agent, built on the first fetch; helper startup must not
        # pay for importing it (this replaces #111's lazy-opener check).
        helper_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            "import sys; import bvd.host, bvd.thumbnail; "
            "assert not any(m == 'yt_dlp' or m.startswith('yt_dlp.') for m in sys.modules)"
        )
        result = subprocess.run([sys.executable, "-c", code], cwd=helper_dir, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
