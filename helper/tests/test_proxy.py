import base64
import concurrent.futures
import contextlib
import errno
import http.client
import http.server
import os
import socket
import threading
import time
import unittest
import urllib.parse
from unittest import mock

from bvd import netguard, proxy as proxy_mod
from bvd.proxy import (
    SSRFGuardProxy,
    proxy_env,
    redact_proxy_credentials,
)
from tests._http_harness import StalledConnectSocket, patch_dns, start_http_server, start_tracking_server


def _auth_header(proxy_url: str) -> str:
    parsed = urllib.parse.urlsplit(proxy_url)
    raw = f"{parsed.username}:{parsed.password}".encode("ascii")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _raw_proxy_request(host: str, port: int, request_bytes: bytes) -> bytes:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(5)
        sock.connect((host, port))
        sock.sendall(request_bytes)
        chunks = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)


class SSRFGuardProxyTest(unittest.TestCase):
    def setUp(self):
        netguard.clear_dns_cache()
        netguard.clear_failed_addr_cache()
        self.addCleanup(netguard.clear_dns_cache)
        self.addCleanup(netguard.clear_failed_addr_cache)
        self.proxy = SSRFGuardProxy()
        self.addCleanup(self.proxy.close)

    def test_binds_loopback_ephemeral_port_with_random_auth(self):
        parsed = urllib.parse.urlsplit(self.proxy.url)
        self.assertEqual(parsed.scheme, "http")
        self.assertEqual(parsed.hostname, "127.0.0.1")
        self.assertEqual(parsed.port, self.proxy.port)
        self.assertGreater(self.proxy.port, 0)
        self.assertEqual(parsed.username, "bvd")
        self.assertTrue(parsed.password and len(parsed.password) >= 32)
        with SSRFGuardProxy() as other:
            self.assertNotEqual(other.url, self.proxy.url)
            self.assertNotEqual(urllib.parse.urlsplit(other.url).password, parsed.password)

    def test_requires_proxy_authorization_for_http_and_connect(self):
        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")), \
             mock.patch("bvd.netguard.connect_pinned_with_addr", side_effect=AssertionError("unexpected connect")):
            for req in (
                b"GET http://example.com/video.m3u8 HTTP/1.1\r\nHost: example.com\r\n\r\n",
                b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n",
                b"GET http://example.com/video.m3u8 HTTP/1.1\r\nHost: example.com\r\nProxy-Authorization: Basic d3Jvbmc6dG9rZW4=\r\n\r\n",
                b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\nProxy-Authorization: Bearer nope\r\n\r\n",
            ):
                with self.subTest(req=req.splitlines()[0]):
                    resp = _raw_proxy_request(self.proxy.host, self.proxy.port, req)
                    self.assertTrue(resp.startswith(b"HTTP/1.1 407 "), resp[:80])
                    self.assertIn(b"Proxy-Authenticate: Basic", resp)

    def test_rejects_non_public_http_targets_without_connecting(self):
        auth = _auth_header(self.proxy.url)
        targets = (
            "http://127.0.0.1/secret.m3u8",
            "http://127.0.0.1:8080/secret.m3u8",
            "http://[::1]/secret.m3u8",
            "http://[::ffff:127.0.0.1]/secret.m3u8",
            "http://[::ffff:169.254.169.254]/latest/meta-data/",
            "http://[::ffff:10.0.0.1]/internal",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/stream.m3u8",
            "http://172.16.0.1/stream.m3u8",
            "http://192.168.1.1/stream.m3u8",
            "http://[fc00::1]/stream.m3u8",
            "http://[fe80::1]/stream.m3u8",
            "file:///etc/passwd",
            "ftp://example.com/video.mp4",
        )
        with mock.patch("bvd.netguard.connect_pinned_with_addr", side_effect=AssertionError("must not connect")):
            for url in targets:
                with self.subTest(url=url):
                    req = f"GET {url} HTTP/1.1\r\nHost: target\r\nProxy-Authorization: {auth}\r\n\r\n".encode("ascii")
                    resp = _raw_proxy_request(self.proxy.host, self.proxy.port, req)
                    self.assertTrue(resp.startswith(b"HTTP/1.1 403 "), f"{url}: {resp[:120]!r}")

    def test_rejects_non_public_connect_targets_without_connecting(self):
        auth = _auth_header(self.proxy.url)
        authorities = (
            "127.0.0.1:443",
            "127.0.0.1:8080",
            "[::1]:443",
            "[::ffff:127.0.0.1]:443",
            "[::ffff:169.254.169.254]:443",
            "[::ffff:192.168.1.1]:443",
            "169.254.169.254:80",
            "10.0.0.1:443",
            "172.16.0.1:443",
            "192.168.1.1:443",
            "[fc00::1]:443",
            "[fe80::1]:443",
        )
        with mock.patch("bvd.netguard.connect_pinned_with_addr", side_effect=AssertionError("must not connect")):
            for authority in authorities:
                with self.subTest(authority=authority):
                    req = (
                        f"CONNECT {authority} HTTP/1.1\r\n"
                        f"Host: {authority}\r\n"
                        f"Proxy-Authorization: {auth}\r\n\r\n"
                    ).encode("ascii")
                    resp = _raw_proxy_request(self.proxy.host, self.proxy.port, req)
                    self.assertTrue(resp.startswith(b"HTTP/1.1 403 "), f"{authority}: {resp[:120]!r}")

    def test_rejects_hostname_resolving_to_private_or_mixed_ips(self):
        auth = _auth_header(self.proxy.url)
        mixed = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ]
        with mock.patch("bvd.netguard.socket.getaddrinfo", return_value=mixed), \
             mock.patch("bvd.netguard.connect_pinned_with_addr", side_effect=AssertionError("must not connect")):
            http_req = (
                f"GET http://rebind.example/stream.m3u8 HTTP/1.1\r\n"
                f"Host: rebind.example\r\n"
                f"Proxy-Authorization: {auth}\r\n\r\n"
            ).encode("ascii")
            self.assertTrue(_raw_proxy_request(self.proxy.host, self.proxy.port, http_req).startswith(b"HTTP/1.1 403 "))

            connect_req = (
                f"CONNECT rebind.example:443 HTTP/1.1\r\n"
                f"Host: rebind.example:443\r\n"
                f"Proxy-Authorization: {auth}\r\n\r\n"
            ).encode("ascii")
            self.assertTrue(_raw_proxy_request(self.proxy.host, self.proxy.port, connect_req).startswith(b"HTTP/1.1 403 "))

    def test_http_pins_validated_ip_strips_proxy_auth_and_preserves_host(self):
        seen_requests = []

        class UpstreamHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen_requests.append({
                    "path": self.path,
                    "host": self.headers.get("Host"),
                    "proxy_auth": self.headers.get("Proxy-Authorization"),
                    "x_custom": self.headers.get("X-Custom"),
                })
                body = b"#EXTM3U\n#EXT-X-ENDLIST\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        upstream_port = start_http_server(self, UpstreamHandler)

        real_create_connection = socket.create_connection
        connected_addrs = []
        dns_calls = []

        def fake_create_connection(address, *args, **kwargs):
            if address != (self.proxy.host, self.proxy.port):
                connected_addrs.append(address)
            if address == ("93.184.216.34", upstream_port):
                return real_create_connection(("127.0.0.1", upstream_port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        auth = _auth_header(self.proxy.url)
        # Return public IP first, loopback if erroneously queried a second time.
        with patch_dns({"cdn.example": ["93.184.216.34", "127.0.0.1"]}, recorded_hosts=dns_calls), \
             mock.patch("bvd.proxy.socket.create_connection", side_effect=fake_create_connection):
            conn = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
            try:
                conn.request(
                    "GET",
                    f"http://cdn.example:{upstream_port}/media.m3u8?tok=1",
                    headers={
                        "Host": f"cdn.example:{upstream_port}",
                        "Proxy-Authorization": auth,
                        "X-Custom": "ok",
                    },
                )
                resp = conn.getresponse()
                body = resp.read()
            finally:
                conn.close()

        self.assertEqual(resp.status, 200)
        self.assertEqual(body, b"#EXTM3U\n#EXT-X-ENDLIST\n")
        self.assertEqual(dns_calls, ["cdn.example"])
        self.assertEqual(connected_addrs, [("93.184.216.34", upstream_port)])
        self.assertEqual(seen_requests, [{
            "path": "/media.m3u8?tok=1",
            "host": f"cdn.example:{upstream_port}",
            "proxy_auth": None,
            "x_custom": "ok",
        }])

    def test_connect_pins_validated_ip_and_relays_bidirectional_tunnel(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        echo_port = srv.getsockname()[1]
        self.addCleanup(srv.close)

        def echo_server():
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                data = conn.recv(4096)
                conn.sendall(b"ECHO:" + data)

        t = threading.Thread(target=echo_server, daemon=True)
        t.start()

        real_create_connection = socket.create_connection
        connected_addrs = []
        dns_calls = []

        def fake_create_connection(address, *args, **kwargs):
            if address != (self.proxy.host, self.proxy.port):
                connected_addrs.append(address)
            if address == ("93.184.216.34", echo_port):
                return real_create_connection(("127.0.0.1", echo_port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        auth = _auth_header(self.proxy.url)
        with (
            patch_dns({"tunnel.example": ["93.184.216.34", "127.0.0.1"]}, recorded_hosts=dns_calls),
            mock.patch("bvd.proxy.socket.create_connection", side_effect=fake_create_connection),
            socket.create_connection((self.proxy.host, self.proxy.port), timeout=5) as sock,
        ):
            sock.sendall(
                f"CONNECT tunnel.example:{echo_port} HTTP/1.1\r\n"
                f"Host: tunnel.example:{echo_port}\r\n"
                f"Proxy-Authorization: {auth}\r\n\r\n".encode("ascii")
            )
            header_buf = b""
            while b"\r\n\r\n" not in header_buf:
                chunk = sock.recv(4096)
                self.assertTrue(chunk)
                header_buf += chunk
            self.assertTrue(header_buf.startswith(b"HTTP/1.1 200 "))
            sock.sendall(b"hello-tls")
            sock.shutdown(socket.SHUT_WR)
            reply = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                reply += chunk

        self.assertEqual(reply, b"ECHO:hello-tls")
        self.assertEqual(dns_calls, ["tunnel.example"])
        self.assertEqual(connected_addrs, [("93.184.216.34", echo_port)])

    def test_connect_forwards_pipelined_payload_in_order(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        echo_port = srv.getsockname()[1]
        self.addCleanup(srv.close)

        def echo_server():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    conn.settimeout(5)
                    received = []
                    while True:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        received.append(chunk)
                    conn.sendall(b"ECHO:" + b"".join(received))

        t = threading.Thread(target=echo_server, daemon=True)
        t.start()

        auth = _auth_header(self.proxy.url)
        connect_head = (
            f"CONNECT tunnel.example:{echo_port} HTTP/1.1\r\n"
            f"Host: tunnel.example:{echo_port}\r\n"
            f"Proxy-Authorization: {auth}\r\n\r\n"
        ).encode("ascii")

        cases = [
            ("small-pipelined-and-half-close", b"pipelined-client-hello", b""),
            # Exceeds 8 KiB BufferedReader buffer so payload spans rfile buffer and kernel socket buffer.
            ("large-pipelined-spanning-buffer", bytes(range(256)) * 64, b"-trailing-bytes"),
        ]

        with mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)):
            for label, pipelined, follow_up in cases:
                with self.subTest(case=label):
                    with socket.create_connection((self.proxy.host, self.proxy.port), timeout=5) as sock:
                        sock.sendall(connect_head + pipelined)
                        if not follow_up:
                            sock.shutdown(socket.SHUT_WR)
                        header_buf = b""
                        while b"\r\n\r\n" not in header_buf:
                            chunk = sock.recv(4096)
                            self.assertTrue(chunk)
                            header_buf += chunk
                        head, _, rest = header_buf.partition(b"\r\n\r\n")
                        self.assertTrue(head.startswith(b"HTTP/1.1 200 "), head)
                        if follow_up:
                            sock.sendall(follow_up)
                            sock.shutdown(socket.SHUT_WR)
                        reply_chunks = [rest] if rest else []
                        while True:
                            chunk = sock.recv(4096)
                            if not chunk:
                                break
                            reply_chunks.append(chunk)
                    self.assertEqual(b"".join(reply_chunks), b"ECHO:" + pipelined + follow_up)

    def test_supports_concurrent_requests_without_serializing(self):
        barrier = threading.Barrier(4)

        class ConcurrentHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                barrier.wait(timeout=5)
                body = self.path.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        upstream_port = start_http_server(self, ConcurrentHandler, server_cls=http.server.ThreadingHTTPServer)

        real_create_connection = socket.create_connection

        def fake_create_connection(address, *args, **kwargs):
            if address == ("93.184.216.34", upstream_port):
                return real_create_connection(("127.0.0.1", upstream_port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        auth = _auth_header(self.proxy.url)

        def fetch(i):
            conn = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
            try:
                conn.request(
                    "GET",
                    f"http://93.184.216.34:{upstream_port}/frag-{i}.ts",
                    headers={"Proxy-Authorization": auth},
                )
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

        with (
            mock.patch("bvd.proxy.socket.create_connection", side_effect=fake_create_connection),
            concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool,
        ):
            results = list(pool.map(fetch, range(4)))

        self.assertEqual(results, [(200, f"/frag-{i}.ts".encode()) for i in range(4)])

    def test_close_stops_listener_and_thread(self):
        proxy = SSRFGuardProxy()
        port = proxy.port
        proxy.close()
        proxy.close()  # idempotent
        self.assertFalse(proxy._thread.is_alive())
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1)

    def test_bounds_concurrent_idle_connections_and_recovers_after_close(self):
        # Saturate a 64-connection proxy with 100 idle sockets (the production cap is larger).
        with mock.patch("bvd.proxy._MAX_CONCURRENT_CONNECTIONS", 64):
            self.proxy = SSRFGuardProxy()
        self.addCleanup(self.proxy.close)
        cap = 64
        baseline_threads = threading.active_count()
        sockets: list[socket.socket] = []
        try:
            for _ in range(100):
                sock = socket.create_connection((self.proxy.host, self.proxy.port), timeout=5)
                sock.settimeout(1.0)
                sockets.append(sock)

            # Give the accept loop a moment to process the burst of connections.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with self.proxy._server._sockets_lock:
                    if len(self.proxy._server._active_sockets) >= cap:
                        break
                time.sleep(0.01)

            spawned = threading.active_count() - baseline_threads
            self.assertLessEqual(spawned, cap + 2)
            self.assertLess(spawned, 100)

            # An additional connection while saturated should receive 503 immediately without spawning a thread.
            req = (
                f"GET http://example.com/ HTTP/1.1\r\n"
                f"Host: example.com\r\n"
                f"Proxy-Authorization: {_auth_header(self.proxy.url)}\r\n\r\n"
            ).encode("ascii")
            resp = _raw_proxy_request(self.proxy.host, self.proxy.port, req)
            self.assertTrue(resp.startswith(b"HTTP/1.1 503 "), resp[:120])
        finally:
            for sock in sockets:
                with contextlib.suppress(OSError):
                    sock.close()

        # Wait for the closed idle handlers to release their semaphore slots.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with self.proxy._server._sockets_lock:
                if not self.proxy._server._active_sockets:
                    break
            time.sleep(0.01)

        # Subsequent normal request must succeed once slots are released.
        unauth_req = b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n"
        resp = _raw_proxy_request(self.proxy.host, self.proxy.port, unauth_req)
        self.assertTrue(resp.startswith(b"HTTP/1.1 407 "), resp[:120])

    def test_releases_concurrency_semaphore_when_thread_start_fails(self):
        with mock.patch("bvd.proxy._MAX_CONCURRENT_CONNECTIONS", 1):
            proxy = SSRFGuardProxy()
            self.addCleanup(proxy.close)

            real_start = threading.Thread.start
            fail_once = [True]

            def flaky_start(thread_self):
                # Only fail the proxy's own request thread: other threads (left over from
                # earlier tests) may start while this patch is active.
                if fail_once[0] and getattr(thread_self, "_target", None) == proxy._server.process_request_thread:
                    fail_once[0] = False
                    raise RuntimeError("simulated thread exhaustion")
                return real_start(thread_self)

            with mock.patch.object(threading.Thread, "start", flaky_start), \
                 mock.patch.object(proxy._server, "handle_error") as mock_handle_error:
                with socket.create_connection((proxy.host, proxy.port), timeout=5) as sock:
                    sock.settimeout(2.0)
                    with contextlib.suppress(ConnectionError):
                        self.assertEqual(sock.recv(1024), b"")
                mock_handle_error.assert_called_once()

            # The single semaphore slot must have been released so the next request succeeds.
            unauth_req = b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n"
            resp = _raw_proxy_request(proxy.host, proxy.port, unauth_req)
            self.assertTrue(resp.startswith(b"HTTP/1.1 407 "), resp[:120])


class _ScriptedUpstream:
    """A loopback TCP server that reads one request and then runs `respond(conn, request_bytes)`."""

    def __init__(self, respond, body_length=0):
        self._respond = respond
        self._body_length = body_length
        self.requests: list[bytes] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                data = b""
                try:
                    while b"\r\n\r\n" not in data:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    head, _, body = data.partition(b"\r\n\r\n")
                    while len(body) < self._body_length:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        body += chunk
                    self.requests.append(head + b"\r\n\r\n" + body)
                    self._respond(conn, head + b"\r\n\r\n" + body)
                except OSError:
                    pass

    def close(self):
        # On Linux, close alone leaves the server thread blocked in accept().
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()
        self._thread.join(timeout=2)
        if self._thread.is_alive():
            raise AssertionError("scripted upstream did not stop")


class PlainHttpRelayTest(unittest.TestCase):
    """The plain-HTTP path re-frames requests and responses itself, so its framing needs its own checks."""

    def setUp(self):
        self.proxy = SSRFGuardProxy()
        self.addCleanup(self.proxy.close)
        patcher = mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.auth = _auth_header(self.proxy.url)

    def upstream(self, respond, body_length=0):
        server = _ScriptedUpstream(respond, body_length)
        self.addCleanup(server.close)
        return server

    def get(self, port, path="/video"):
        req = (f"GET http://media.example:{port}{path} HTTP/1.1\r\nHost: media.example:{port}\r\n"
               f"Proxy-Authorization: {self.auth}\r\nConnection: close\r\n\r\n").encode("ascii")
        return _raw_proxy_request(self.proxy.host, self.proxy.port, req)

    def test_request_body_split_across_tcp_segments_is_forwarded_whole(self):
        upstream = self.upstream(
            lambda conn, _req: conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"), body_length=10)
        head = (f"POST http://media.example:{upstream.port}/api HTTP/1.1\r\nHost: media.example\r\n"
                f"Content-Length: 10\r\nProxy-Authorization: {self.auth}\r\nConnection: close\r\n\r\n").encode("ascii")
        with socket.create_connection((self.proxy.host, self.proxy.port), timeout=5) as sock:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.sendall(head + b"01234")
            threading.Event().wait(0.3)
            sock.sendall(b"56789")
            resp = b""
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                resp += data
        self.assertTrue(resp.startswith(b"HTTP/1.1 200 "), resp[:120])
        self.assertTrue(resp.endswith(b"\r\n\r\nok"), resp[-40:])
        self.assertTrue(upstream.requests[0].endswith(b"\r\n\r\n0123456789"), upstream.requests[0][-40:])

    def test_chunked_post_request_with_multiple_chunks_and_trailers(self):
        expected_body = b"hello brave world!"
        upstream = self.upstream(
            lambda conn, _req: conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"),
            body_length=len(expected_body),
        )
        req = (
            f"POST http://media.example:{upstream.port}/upload HTTP/1.1\r\n"
            f"Host: media.example:{upstream.port}\r\n"
            f"Proxy-Authorization: {self.auth}\r\n"
            f"Connection: close\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Trailer: X-Checksum, X-Extra\r\n"
            f"\r\n"
            f"5\r\nhello\r\n"
            f"7;ext=1\r\n brave \r\n"
            f"6\r\nworld!\r\n"
            f"0\r\n"
            f"X-Checksum: sha256=deadbeef\r\n"
            f"X-Extra: trailing-value\r\n"
            f"\r\n"
        ).encode("ascii")
        resp = _raw_proxy_request(self.proxy.host, self.proxy.port, req)
        self.assertTrue(resp.startswith(b"HTTP/1.1 200 "), resp[:120])
        self.assertTrue(resp.endswith(b"\r\n\r\nok"), resp[-40:])
        self.assertEqual(len(upstream.requests), 1)
        up_head, _, up_body = upstream.requests[0].partition(b"\r\n\r\n")
        self.assertIn(f"content-length: {len(expected_body)}".encode("ascii"), up_head.lower())
        self.assertEqual(up_body, expected_body)

    def test_request_reads_are_buffered_not_one_byte_per_syscall(self):
        upstream = self.upstream(
            lambda conn, _req: conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"),
        )
        # Build a ~1 KB request with multiple headers.
        filler_headers = "".join(f"X-Pad-{i:02d}: {'a' * 60}\r\n" for i in range(12))
        req = (
            f"GET http://media.example:{upstream.port}/segment.ts HTTP/1.1\r\n"
            f"Host: media.example:{upstream.port}\r\n"
            f"Proxy-Authorization: {self.auth}\r\n"
            f"Connection: close\r\n"
            f"{filler_headers}\r\n"
        ).encode("ascii")
        self.assertGreaterEqual(len(req), 950)

        read_sizes: list[int] = []
        orig_readinto = socket.SocketIO.readinto
        proxy_addr = (self.proxy.host, self.proxy.port)

        def counting_readinto(sock_io, buf):
            try:
                is_proxy_client = sock_io._sock.getsockname() == proxy_addr
            except OSError:
                is_proxy_client = False
            if is_proxy_client:
                read_sizes.append(len(buf))
            return orig_readinto(sock_io, buf)

        with mock.patch.object(socket.SocketIO, "readinto", counting_readinto):
            resp = _raw_proxy_request(self.proxy.host, self.proxy.port, req)

        self.assertTrue(resp.startswith(b"HTTP/1.1 200 "), resp[:120])
        self.assertGreater(len(read_sizes), 0)
        self.assertLessEqual(len(read_sizes), 4, f"expected buffered reads, got {len(read_sizes)} calls: {read_sizes[:10]}")
        self.assertTrue(all(size > 1 for size in read_sizes), f"unexpected 1-byte readinto calls: {read_sizes[:10]}")

    def test_complete_chunked_upstream_is_relayed_chunked_with_terminator(self):
        upstream = self.upstream(lambda conn, _req: conn.sendall(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"))
        resp = self.get(upstream.port)
        head, _, body = resp.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 200 "), head[:120])
        self.assertIn(b"transfer-encoding: chunked", head.lower())
        self.assertTrue(body.endswith(b"0\r\n\r\n"), body[-40:])
        conn = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", f"http://media.example:{upstream.port}/video", headers={"Proxy-Authorization": self.auth})
        self.assertEqual(conn.getresponse().read(), b"hello world")

    def test_truncated_chunked_upstream_is_not_relayed_as_a_complete_body(self):
        upstream = self.upstream(lambda conn, _req: conn.sendall(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n"))
        try:
            resp = self.get(upstream.port)
        except OSError:
            return  # reset mid-body: the client sees the failure
        _head, _, body = resp.partition(b"\r\n\r\n")
        self.assertFalse(body.endswith(b"0\r\n\r\n"), "truncated upstream body was terminated as if complete")
        conn = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", f"http://media.example:{upstream.port}/video", headers={"Proxy-Authorization": self.auth})
        with self.assertRaises((http.client.HTTPException, OSError)):
            conn.getresponse().read()

    def test_short_content_length_upstream_is_detectable(self):
        upstream = self.upstream(lambda conn, _req: conn.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nonly-part"))
        conn = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", f"http://media.example:{upstream.port}/video", headers={"Proxy-Authorization": self.auth})
        with self.assertRaises((http.client.HTTPException, OSError)):
            conn.getresponse().read()

    def test_malformed_upstream_reply_becomes_502(self):
        upstream = self.upstream(lambda conn, _req: conn.sendall(b"this is not http\r\n\r\n"))
        resp = self.get(upstream.port)
        self.assertTrue(resp.startswith(b"HTTP/1.1 502 "), resp[:120])

    def test_close_drops_idle_unauthenticated_connections(self):
        proxy = SSRFGuardProxy()
        idle = socket.create_connection((proxy.host, proxy.port), timeout=5)
        self.addCleanup(idle.close)
        threading.Event().wait(0.2)  # let the handler thread pick the connection up
        proxy.close()
        with contextlib.suppress(ConnectionError):  # a reset is an equally clear close
            self.assertEqual(idle.recv(1), b"")

    def test_rejects_oversized_content_length_with_413_before_reading_body(self):
        upstream = self.upstream(
            lambda conn, _req: conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"),
        )
        # Declare 12 MiB Content-Length without sending any body bytes; proxy must reject immediately.
        oversized_len = 12 * 1024 * 1024
        req = (
            f"POST http://media.example:{upstream.port}/upload HTTP/1.1\r\n"
            f"Host: media.example:{upstream.port}\r\n"
            f"Proxy-Authorization: {self.auth}\r\n"
            f"Content-Length: {oversized_len}\r\n\r\n"
        ).encode("ascii")
        resp = _raw_proxy_request(self.proxy.host, self.proxy.port, req)
        self.assertTrue(resp.startswith(b"HTTP/1.1 413 "), resp[:120])
        self.assertEqual(upstream.requests, [])

    def test_allows_content_length_at_limit_and_rejects_one_byte_over(self):
        upstream = self.upstream(
            lambda conn, _req: conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"),
            body_length=16,
        )
        with mock.patch("bvd.proxy._MAX_REQUEST_BODY_BYTES", 16):
            ok_req = (
                f"POST http://media.example:{upstream.port}/upload HTTP/1.1\r\n"
                f"Host: media.example:{upstream.port}\r\n"
                f"Proxy-Authorization: {self.auth}\r\n"
                f"Connection: close\r\n"
                f"Content-Length: 16\r\n\r\n"
                f"{'a' * 16}"
            ).encode("ascii")
            ok_resp = _raw_proxy_request(self.proxy.host, self.proxy.port, ok_req)
            self.assertTrue(ok_resp.startswith(b"HTTP/1.1 200 "), ok_resp[:120])

            too_big_req = (
                f"POST http://media.example:{upstream.port}/upload HTTP/1.1\r\n"
                f"Host: media.example:{upstream.port}\r\n"
                f"Proxy-Authorization: {self.auth}\r\n"
                f"Content-Length: 17\r\n\r\n"
            ).encode("ascii")
            too_big_resp = _raw_proxy_request(self.proxy.host, self.proxy.port, too_big_req)
            self.assertTrue(too_big_resp.startswith(b"HTTP/1.1 413 "), too_big_resp[:120])
        self.assertEqual(len(upstream.requests), 1)

    def test_rejects_oversized_chunked_single_chunk_and_cumulative_body_with_413(self):
        upstream = self.upstream(
            lambda conn, _req: conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"),
            body_length=10,
        )
        # Single huge chunk header (16 MiB) without sending chunk data must abort immediately with 413.
        huge_chunk_req = (
            f"POST http://media.example:{upstream.port}/upload HTTP/1.1\r\n"
            f"Host: media.example:{upstream.port}\r\n"
            f"Proxy-Authorization: {self.auth}\r\n"
            f"Transfer-Encoding: chunked\r\n\r\n"
            f"1000000\r\n"
        ).encode("ascii")
        resp = _raw_proxy_request(self.proxy.host, self.proxy.port, huge_chunk_req)
        self.assertTrue(resp.startswith(b"HTTP/1.1 413 "), resp[:120])
        self.assertEqual(upstream.requests, [])

        with mock.patch("bvd.proxy._MAX_REQUEST_BODY_BYTES", 10):
            # Cumulative chunks totaling 11 bytes (> 10) must be rejected with 413.
            cumulative_over_req = (
                f"POST http://media.example:{upstream.port}/upload HTTP/1.1\r\n"
                f"Host: media.example:{upstream.port}\r\n"
                f"Proxy-Authorization: {self.auth}\r\n"
                f"Transfer-Encoding: chunked\r\n\r\n"
                f"6\r\n123456\r\n"
                f"5\r\n78901\r\n"
                f"0\r\n\r\n"
            ).encode("ascii")
            over_resp = _raw_proxy_request(self.proxy.host, self.proxy.port, cumulative_over_req)
            self.assertTrue(over_resp.startswith(b"HTTP/1.1 413 "), over_resp[:120])
            self.assertEqual(upstream.requests, [])

            # Cumulative chunks totaling exactly 10 bytes must succeed.
            cumulative_ok_req = (
                f"POST http://media.example:{upstream.port}/upload HTTP/1.1\r\n"
                f"Host: media.example:{upstream.port}\r\n"
                f"Proxy-Authorization: {self.auth}\r\n"
                f"Connection: close\r\n"
                f"Transfer-Encoding: chunked\r\n\r\n"
                f"6\r\n123456\r\n"
                f"4\r\n7890\r\n"
                f"0\r\n\r\n"
            ).encode("ascii")
            ok_resp = _raw_proxy_request(self.proxy.host, self.proxy.port, cumulative_ok_req)
            self.assertTrue(ok_resp.startswith(b"HTTP/1.1 200 "), ok_resp[:120])
            self.assertEqual(len(upstream.requests), 1)


class PlainHttpKeepAliveTest(unittest.TestCase):
    """Verify HTTP/1.1 keep-alive and upstream pooling behavior for plain-HTTP requests."""

    def setUp(self):
        netguard.clear_dns_cache()
        netguard.clear_failed_addr_cache()
        self.addCleanup(netguard.clear_dns_cache)
        self.addCleanup(netguard.clear_failed_addr_cache)
        self.proxy = SSRFGuardProxy()
        self.addCleanup(self.proxy.close)
        self.auth = _auth_header(self.proxy.url)

    def _start_keepalive_upstream(self, handler_cls=None):
        if handler_cls is None:
            class DefaultHandler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"
                disable_nagle_algorithm = True

                def do_GET(self):
                    body = f"reply:{self.path}".encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_HEAD(self):
                    self.send_response(200)
                    self.send_header("Content-Length", "1234")
                    self.end_headers()

                def log_message(self, *args):
                    pass

            handler_cls = DefaultHandler

        return start_tracking_server(self, handler_cls, threaded=True)

    def test_reuses_single_client_and_upstream_tcp_connection_across_requests(self):
        upstream = self._start_keepalive_upstream()
        up_port = upstream.server_address[1]

        proxy_accepted = [0]
        orig_get_request = self.proxy._server.get_request

        def counting_get_request():
            sock, addr = orig_get_request()
            proxy_accepted[0] += 1
            return sock, addr

        self.proxy._server.get_request = counting_get_request

        with mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)):
            conn = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
            self.addCleanup(conn.close)
            for i in range(10):
                conn.request(
                    "GET",
                    f"http://cdn.example:{up_port}/seg-{i}.ts",
                    headers={"Host": f"cdn.example:{up_port}", "Proxy-Authorization": self.auth},
                )
                resp = conn.getresponse()
                body = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Connection"), "keep-alive")
                self.assertEqual(body, f"reply:/seg-{i}.ts".encode())

            # HEAD responses with Content-Length should also preserve both connections.
            conn.request(
                "HEAD",
                f"http://cdn.example:{up_port}/seg-head.ts",
                headers={"Host": f"cdn.example:{up_port}", "Proxy-Authorization": self.auth},
            )
            head_resp = conn.getresponse()
            self.assertEqual(head_resp.status, 200)
            self.assertEqual(head_resp.read(), b"")
            self.assertEqual(head_resp.getheader("Connection"), "keep-alive")

        self.assertEqual(proxy_accepted[0], 1)
        self.assertEqual(upstream.accepted_connections, 1)

    def test_retries_stale_pooled_socket_for_idempotent_get_but_not_post(self):
        # Upstream handles one request on a socket, then accepts a second request on that same
        # socket and immediately closes without replying (simulating a keep-alive close race).
        accepted = [0]
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        up_port = srv.getsockname()[1]
        self.addCleanup(srv.close)

        def read_http_request(conn):
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return b""
                data += chunk
            return data

        def serve():
            while True:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                accepted[0] += 1
                conn_num = accepted[0]
                with c:
                    c.settimeout(5)
                    req1 = read_http_request(c)
                    if not req1:
                        continue
                    body = f"conn-{conn_num}".encode("ascii")
                    c.sendall(
                        f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n".encode("ascii")
                        + body
                    )
                    # Wait for a second request on the reused socket, then drop it without a response.
                    read_http_request(c)

        threading.Thread(target=serve, daemon=True).start()

        with mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)):
            client = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
            self.addCleanup(client.close)

            # 1st GET populates the upstream pool (conn #1).
            client.request(
                "GET",
                f"http://retry.example:{up_port}/a",
                headers={"Host": f"retry.example:{up_port}", "Proxy-Authorization": self.auth},
            )
            r1 = client.getresponse()
            self.assertEqual((r1.status, r1.read()), (200, b"conn-1"))

            # 2nd GET reuses conn #1, gets dropped before response headers, and retries on conn #2.
            client.request(
                "GET",
                f"http://retry.example:{up_port}/b",
                headers={"Host": f"retry.example:{up_port}", "Proxy-Authorization": self.auth},
            )
            r2 = client.getresponse()
            self.assertEqual((r2.status, r2.read()), (200, b"conn-2"))
            self.assertEqual(accepted[0], 2)

            # POST reuses conn #2, gets dropped, and must NOT retry (returns 502 and closes client).
            client.request(
                "POST",
                f"http://retry.example:{up_port}/submit",
                body=b"data",
                headers={
                    "Host": f"retry.example:{up_port}",
                    "Proxy-Authorization": self.auth,
                    "Content-Length": "4",
                },
            )
            r3 = client.getresponse()
            r3.read()
            self.assertEqual(r3.status, 502)
            self.assertEqual(r3.getheader("Connection"), "close")
            self.assertEqual(accepted[0], 2)

    def test_evicts_pooled_upstream_socket_when_dns_changes(self):
        upstream = self._start_keepalive_upstream()
        up_port = upstream.server_address[1]
        real_create_connection = socket.create_connection
        connected_ips: list[str] = []

        def fake_create_connection(address, *args, **kwargs):
            if address != (self.proxy.host, self.proxy.port):
                connected_ips.append(address[0])
                if address[0] in ("93.184.216.34", "93.184.216.35") and address[1] == up_port:
                    return real_create_connection(("127.0.0.1", up_port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        dns_results = iter([("93.184.216.34",), ("93.184.216.35",)])

        with mock.patch("bvd.proxy.netguard.validate_public_url", side_effect=lambda _url: next(dns_results)), \
             mock.patch("bvd.proxy.socket.create_connection", side_effect=fake_create_connection):
            client = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
            self.addCleanup(client.close)

            client.request(
                "GET",
                f"http://cdn.example:{up_port}/one",
                headers={"Host": f"cdn.example:{up_port}", "Proxy-Authorization": self.auth},
            )
            r1 = client.getresponse()
            self.assertEqual((r1.status, r1.read()), (200, b"reply:/one"))

            client.request(
                "GET",
                f"http://cdn.example:{up_port}/two",
                headers={"Host": f"cdn.example:{up_port}", "Proxy-Authorization": self.auth},
            )
            r2 = client.getresponse()
            self.assertEqual((r2.status, r2.read()), (200, b"reply:/two"))

        self.assertEqual(connected_ips, ["93.184.216.34", "93.184.216.35"])
        self.assertEqual(upstream.accepted_connections, 2)

    def test_http10_close_delimited_response_forces_connection_close(self):
        upstream = _ScriptedUpstream(
            lambda conn, _req: conn.sendall(b"HTTP/1.0 200 OK\r\n\r\nclose-delimited-body")
        )
        self.addCleanup(upstream.close)

        req = (
            f"GET http://media.example:{upstream.port}/legacy HTTP/1.0\r\n"
            f"Host: media.example:{upstream.port}\r\n"
            f"Proxy-Authorization: {self.auth}\r\n"
            f"Connection: keep-alive\r\n\r\n"
        ).encode("ascii")

        with mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)):
            resp = _raw_proxy_request(self.proxy.host, self.proxy.port, req)

        head, _, body = resp.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 200 "), head[:120])
        self.assertIn(b"connection: close", head.lower())
        self.assertEqual(body, b"close-delimited-body")

    def test_upstream_connection_close_keeps_client_alive_and_reopens_upstream(self):
        class CloseUpstreamHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                body = self.path.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

            def log_message(self, *args):
                pass

        upstream = self._start_keepalive_upstream(CloseUpstreamHandler)
        up_port = upstream.server_address[1]
        proxy_accepted = [0]
        orig_get_request = self.proxy._server.get_request

        def counting_get_request():
            sock, addr = orig_get_request()
            proxy_accepted[0] += 1
            return sock, addr

        self.proxy._server.get_request = counting_get_request

        with mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)):
            client = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
            self.addCleanup(client.close)
            for path in ("/first", "/second"):
                client.request(
                    "GET",
                    f"http://cdn.example:{up_port}{path}",
                    headers={"Host": f"cdn.example:{up_port}", "Proxy-Authorization": self.auth},
                )
                r = client.getresponse()
                self.assertEqual((r.status, r.read()), (200, path.encode("utf-8")))
                self.assertEqual(r.getheader("Connection"), "keep-alive")

        self.assertEqual(proxy_accepted[0], 1)
        self.assertEqual(upstream.accepted_connections, 2)

    def test_proxy_close_aborts_idle_pooled_upstream_sockets(self):
        upstream = self._start_keepalive_upstream()
        up_port = upstream.server_address[1]
        proxy = SSRFGuardProxy()
        auth = _auth_header(proxy.url)

        with mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)):
            client = http.client.HTTPConnection(proxy.host, proxy.port, timeout=5)
            client.request(
                "GET",
                f"http://cdn.example:{up_port}/keep",
                headers={"Host": f"cdn.example:{up_port}", "Proxy-Authorization": auth},
            )
            r = client.getresponse()
            self.assertEqual(r.status, 200)
            r.read()
            client.close()

        # The handler pools the upstream after it has written the response, so wait for it.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with proxy._server._sockets_lock:
                if proxy._server._upstream_pool._pool:
                    break
            time.sleep(0.01)
        with proxy._server._sockets_lock:
            pooled = [e.conn.sock for b in proxy._server._upstream_pool._pool.values() for e in b]
            self.assertEqual(len(pooled), 1)
            pooled_sock = pooled[0]
            self.assertIn(pooled_sock, proxy._server._active_sockets)

        proxy.close()
        self.assertEqual(pooled_sock.fileno(), -1)
        with proxy._server._sockets_lock:
            self.assertEqual(len(proxy._server._upstream_pool._pool), 0)
            self.assertEqual(len(proxy._server._active_sockets), 0)


class UpstreamResponseFramingTest(unittest.TestCase):
    """Verify RFC 9112 upstream HTTP response framing validation and keep-alive desync protection."""

    def setUp(self):
        netguard.clear_dns_cache()
        netguard.clear_failed_addr_cache()
        self.addCleanup(netguard.clear_dns_cache)
        self.addCleanup(netguard.clear_failed_addr_cache)
        self.proxy = SSRFGuardProxy()
        self.addCleanup(self.proxy.close)
        self.auth = _auth_header(self.proxy.url)

    def _raw_get(self, port: int, host: str = "media.example", path: str = "/test", method: str = "GET") -> bytes:
        req = (
            f"{method} http://{host}:{port}{path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Proxy-Authorization: {self.auth}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        with mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)):
            return _raw_proxy_request(self.proxy.host, self.proxy.port, req)

    def test_rejects_conflicting_te_and_cl_preventing_keepalive_smuggling(self):
        first_body = b"A" * 64
        smuggled_resp = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Length: 15\r\n"
            b"\r\n"
            b"SMUGGLED_MARKER"
        )
        cl_te_payload = (
            b"HTTP/1.1 200 OK\r\n"
            + f"Content-Length: {len(first_body)}\r\n".encode("ascii")
            + b"Transfer-Encoding: chunked\r\n\r\n"
            + f"{len(first_body):x}\r\n".encode("ascii") + first_body + b"\r\n"
            + f"{len(smuggled_resp):x}\r\n".encode("ascii") + smuggled_resp + b"\r\n"
            + b"0\r\n\r\n"
        )
        origin_a = _ScriptedUpstream(lambda conn, _req: conn.sendall(cl_te_payload))
        self.addCleanup(origin_a.close)
        origin_b = _ScriptedUpstream(
            lambda conn, _req: conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 14\r\n\r\nlegit-origin-b")
        )
        self.addCleanup(origin_b.close)

        req1 = (
            f"GET http://origin-a.example:{origin_a.port}/first HTTP/1.1\r\n"
            f"Host: origin-a.example:{origin_a.port}\r\n"
            f"Proxy-Authorization: {self.auth}\r\n"
            f"Connection: keep-alive\r\n\r\n"
        ).encode("ascii")
        req2 = (
            f"GET http://origin-b.example:{origin_b.port}/second HTTP/1.1\r\n"
            f"Host: origin-b.example:{origin_b.port}\r\n"
            f"Proxy-Authorization: {self.auth}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")

        with (
            mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)),
            socket.create_connection((self.proxy.host, self.proxy.port), timeout=5) as sock,
        ):
            sock.settimeout(5)
            sock.sendall(req1 + req2)
            raw = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw += chunk

        head, _, _body = raw.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 502 "), head[:120])
        self.assertIn(b"connection: close", head.lower())
        self.assertNotIn(b"SMUGGLED_MARKER", raw)

        # A subsequent request on a clean connection still reaches origin-b normally.
        resp_b = self._raw_get(origin_b.port, host="origin-b.example", path="/second")
        self.assertTrue(resp_b.startswith(b"HTTP/1.1 200 "), resp_b[:120])
        self.assertTrue(resp_b.endswith(b"\r\n\r\nlegit-origin-b"), resp_b[-40:])

    def test_rejects_conflicting_content_length_headers(self):
        cases = [
            b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nContent-Length: 10\r\n\r\nhello12345",
            b"HTTP/1.1 200 OK\r\nContent-Length: 5, 10\r\n\r\nhello12345",
            b"HTTP/1.1 200 OK\r\nContent-Length: 5, 5\r\nContent-Length: 6\r\n\r\nhello!",
        ]
        current = [b""]
        upstream = _ScriptedUpstream(lambda conn, _req: conn.sendall(current[0]))
        self.addCleanup(upstream.close)
        for payload in cases:
            with self.subTest(payload=payload[:60]):
                current[0] = payload
                resp = self._raw_get(upstream.port)
                head, _, _ = resp.partition(b"\r\n\r\n")
                self.assertTrue(head.startswith(b"HTTP/1.1 502 "), head[:120])
                self.assertIn(b"connection: close", head.lower())

    def test_rejects_non_numeric_and_invalid_content_length_headers(self):
        invalid_values = [
            b"abc",
            b"-5",
            b"+5",
            b"",
            b"   ",
            b"5, ",
            b", 5",
            "５".encode(),  # full-width Unicode digit
        ]
        current = [b""]
        upstream = _ScriptedUpstream(lambda conn, _req: conn.sendall(current[0]))
        self.addCleanup(upstream.close)
        for cl_val in invalid_values:
            with self.subTest(cl_val=cl_val):
                current[0] = b"HTTP/1.1 200 OK\r\nContent-Length: " + cl_val + b"\r\n\r\nhello"
                resp = self._raw_get(upstream.port)
                head, _, _ = resp.partition(b"\r\n\r\n")
                self.assertTrue(head.startswith(b"HTTP/1.1 502 "), head[:120])
                self.assertIn(b"connection: close", head.lower())

    def test_normalizes_duplicate_identical_content_length_over_keepalive(self):
        cases = [
            ("repeated", b"Content-Length: 5\r\nContent-Length: 5\r\n"),
            ("comma_separated", b"Content-Length: 5, 5\r\n"),
            ("mixed", b"Content-Length: 5, 5\r\nContent-Length: 5\r\n"),
        ]
        responses: list[bytes] = []
        upstream = _ScriptedUpstream(lambda conn, _req: conn.sendall(responses.pop(0)))
        self.addCleanup(upstream.close)

        for label, cl_headers in cases:
            with self.subTest(case=label):
                responses[:] = [
                    b"HTTP/1.1 200 OK\r\n" + cl_headers + b"Connection: keep-alive\r\n\r\nhello",
                    b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nworld",
                ]
                with mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)):
                    client = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
                    self.addCleanup(client.close)

                    client.request(
                        "GET",
                        f"http://media.example:{upstream.port}/first",
                        headers={"Host": f"media.example:{upstream.port}", "Proxy-Authorization": self.auth},
                    )
                    r1 = client.getresponse()
                    b1 = r1.read()
                    self.assertEqual(r1.status, 200)
                    self.assertEqual(b1, b"hello")
                    self.assertEqual(r1.headers.get_all("Content-Length"), ["5"])
                    self.assertIsNone(r1.getheader("Transfer-Encoding"))
                    self.assertEqual(r1.getheader("Connection"), "keep-alive")

                    # Same keep-alive client socket must remain synchronized for request 2.
                    client.request(
                        "GET",
                        f"http://media.example:{upstream.port}/second",
                        headers={"Host": f"media.example:{upstream.port}", "Proxy-Authorization": self.auth},
                    )
                    r2 = client.getresponse()
                    b2 = r2.read()
                    self.assertEqual(r2.status, 200)
                    self.assertEqual(b2, b"world")
                    self.assertEqual(r2.headers.get_all("Content-Length"), ["5"])

    def test_no_body_responses_preserve_framing_without_rechunking(self):
        routes = {
            b"/asset": b"HTTP/1.1 200 OK\r\nContent-Length: 1234, 1234\r\nConnection: close\r\n\r\n",
            b"/cached": b"HTTP/1.1 304 Not Modified\r\nContent-Length: 567\r\nConnection: close\r\n\r\n",
            b"/empty": b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            b"/hints": b"HTTP/1.1 103 Early Hints\r\nLink: </style.css>; rel=preload\r\n\r\n",
        }

        def serve_route(conn, req):
            path = req.split(b" ", 2)[1]
            conn.sendall(routes[path])

        upstream = _ScriptedUpstream(serve_route)
        self.addCleanup(upstream.close)

        with mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)):
            client = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
            self.addCleanup(client.close)

            client.request(
                "HEAD",
                f"http://media.example:{upstream.port}/asset",
                headers={"Host": f"media.example:{upstream.port}", "Proxy-Authorization": self.auth},
            )
            r_head = client.getresponse()
            self.assertEqual(r_head.status, 200)
            self.assertEqual(r_head.read(), b"")
            self.assertEqual(r_head.headers.get_all("Content-Length"), ["1234"])
            self.assertIsNone(r_head.getheader("Transfer-Encoding"))
            self.assertEqual(r_head.getheader("Connection"), "keep-alive")

            client.request(
                "GET",
                f"http://media.example:{upstream.port}/cached",
                headers={"Host": f"media.example:{upstream.port}", "Proxy-Authorization": self.auth},
            )
            r_304 = client.getresponse()
            self.assertEqual(r_304.status, 304)
            self.assertEqual(r_304.read(), b"")
            self.assertEqual(r_304.headers.get_all("Content-Length"), ["567"])
            self.assertIsNone(r_304.getheader("Transfer-Encoding"))
            self.assertEqual(r_304.getheader("Connection"), "keep-alive")

            client.request(
                "GET",
                f"http://media.example:{upstream.port}/empty",
                headers={"Host": f"media.example:{upstream.port}", "Proxy-Authorization": self.auth},
            )
            r_204 = client.getresponse()
            self.assertEqual(r_204.status, 204)
            self.assertEqual(r_204.read(), b"")
            self.assertIsNone(r_204.getheader("Content-Length"))
            self.assertIsNone(r_204.getheader("Transfer-Encoding"))
            self.assertEqual(r_204.getheader("Connection"), "keep-alive")

        raw_103 = self._raw_get(upstream.port, path="/hints")
        head_103, _, body_103 = raw_103.partition(b"\r\n\r\n")
        self.assertTrue(head_103.startswith(b"HTTP/1.1 103 "), head_103[:120])
        self.assertNotIn(b"content-length:", head_103.lower())
        self.assertNotIn(b"transfer-encoding:", head_103.lower())
        self.assertIn(b"connection: close", head_103.lower())
        self.assertEqual(body_103, b"")

    def test_aborts_client_when_comma_separated_content_length_body_is_short(self):
        upstream = _ScriptedUpstream(
            lambda conn, _req: conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10, 10\r\n\r\nonly")
        )
        self.addCleanup(upstream.close)
        with mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)):
            client = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
            self.addCleanup(client.close)
            client.request(
                "GET",
                f"http://media.example:{upstream.port}/short",
                headers={"Host": f"media.example:{upstream.port}", "Proxy-Authorization": self.auth},
            )
            with self.assertRaises((http.client.HTTPException, OSError)):
                client.getresponse().read()

    def test_aborts_client_when_upstream_body_exceeds_valid_length(self):
        # Simulate a response whose read() yields more bytes than valid_length.
        upstream = _ScriptedUpstream(
            lambda conn, _req: conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n1234")
        )
        self.addCleanup(upstream.close)

        orig_read = http.client.HTTPResponse.read

        def overlong_read(resp_self, amt=None):
            data = orig_read(resp_self, amt)
            return data + b"EXTRA" if data else b""

        with mock.patch("bvd.proxy.netguard.validate_public_url", return_value=("127.0.0.1",)), \
             mock.patch.object(http.client.HTTPResponse, "read", overlong_read):
            client = http.client.HTTPConnection(self.proxy.host, self.proxy.port, timeout=5)
            self.addCleanup(client.close)
            client.request(
                "GET",
                f"http://media.example:{upstream.port}/overlong",
                headers={"Host": f"media.example:{upstream.port}", "Proxy-Authorization": self.auth},
            )
            with self.assertRaises((http.client.HTTPException, OSError)):
                client.getresponse().read()


class ProxyConnectionCapTest(unittest.TestCase):
    def test_cap_leaves_room_for_many_parallel_downloads(self):
        # Probes and downloads share one proxy; each download uses up to 8 connections (-N 8).
        self.assertGreaterEqual(proxy_mod._MAX_CONCURRENT_CONNECTIONS, 8 * 24)


class ProxyHelpersTest(unittest.TestCase):
    def test_proxy_env_sets_proxy_vars_and_clears_no_proxy(self):
        env = proxy_env(
            "http://bvd:secret@127.0.0.1:4321",
            base_env={"PATH": "/usr/bin", "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "*"},
        )
        self.assertEqual(env["HTTP_PROXY"], "http://bvd:secret@127.0.0.1:4321")
        self.assertEqual(env["HTTPS_PROXY"], "http://bvd:secret@127.0.0.1:4321")
        self.assertEqual(env["http_proxy"], "http://bvd:secret@127.0.0.1:4321")
        self.assertEqual(env["https_proxy"], "http://bvd:secret@127.0.0.1:4321")
        self.assertEqual(env["NO_PROXY"], "")
        self.assertEqual(env["no_proxy"], "")
        self.assertEqual(env["PATH"], "/usr/bin")

    def test_redact_proxy_credentials(self):
        proxy_url = "http://bvd:supersecret123@127.0.0.1:9999"
        msg = f"ProxyError: cannot connect via {proxy_url} (token supersecret123)"
        redacted = redact_proxy_credentials(msg, proxy_url)
        self.assertNotIn("supersecret123", redacted)
        self.assertIn("127.0.0.1:9999", redacted)


class NetguardDnsCacheTest(unittest.TestCase):
    def setUp(self):
        netguard.clear_dns_cache()
        self.addCleanup(netguard.clear_dns_cache)

    def test_dns_cache_hit_normalizes_hostname_and_reuses_result(self):
        calls = []

        with patch_dns(default_ip="93.184.216.34", recorded_hosts=calls):
            first = netguard.validate_public_url("http://CDN.Example/seg1.ts")
            second = netguard.validate_public_url("https://cdn.example:8443/seg2.ts")

        self.assertEqual(first, ("93.184.216.34",))
        self.assertEqual(second, ("93.184.216.34",))
        self.assertEqual(len(calls), 1)

    def test_dns_cache_expires_after_ttl(self):
        now = [1000.0]
        calls = []

        with mock.patch("bvd.netguard.time.monotonic", side_effect=lambda: now[0]), \
             patch_dns({"ttl.example": ["93.184.216.34", "93.184.216.35"]}, recorded_hosts=calls):
            self.assertEqual(netguard.validate_public_url("https://ttl.example/a"), ("93.184.216.34",))
            now[0] += netguard._DNS_CACHE_TTL - 0.5
            self.assertEqual(netguard.validate_public_url("https://ttl.example/b"), ("93.184.216.34",))
            self.assertEqual(len(calls), 1)
            now[0] += 1.0
            self.assertEqual(netguard.validate_public_url("https://ttl.example/c"), ("93.184.216.35",))
            self.assertEqual(len(calls), 2)

    def test_dns_cache_coalesces_concurrent_misses(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []
        calls_lock = threading.Lock()

        def slow_getaddrinfo(host, port, *_args, **_kwargs):
            with calls_lock:
                calls.append(host)
            entered.set()
            release.wait(timeout=5.0)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        with (
            mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=slow_getaddrinfo),
            concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool,
        ):
            futures = [pool.submit(netguard.validate_public_url, f"https://coalesce.example/frag-{i}.ts") for i in range(8)]
            self.assertTrue(entered.wait(timeout=2.0))
            time.sleep(0.05)
            release.set()
            results = [f.result(timeout=5.0) for f in futures]

        self.assertEqual(results, [("93.184.216.34",)] * 8)
        self.assertEqual(calls, ["coalesce.example"])

    def test_dns_cache_never_caches_private_mixed_empty_or_failed_lookups(self):
        cases = [
            ("private.example", [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]),
            ("mixed.example", [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443)),
            ]),
            ("empty.example", []),
        ]
        for host, return_value in cases:
            with self.subTest(host=host):
                calls = []

                with patch_dns({host: return_value}, recorded_hosts=calls):
                    with self.assertRaises(ValueError):
                        netguard.validate_public_url(f"https://{host}/a")
                    with self.assertRaises(ValueError):
                        netguard.validate_public_url(f"https://{host}/b")
                self.assertEqual(len(calls), 2)

        error_calls = []

        def failing_getaddrinfo(h, *_args, **_kwargs):
            error_calls.append(h)
            raise socket.gaierror("temporary failure")

        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=failing_getaddrinfo):
            with self.assertRaises(ValueError):
                netguard.validate_public_url("https://err.example/a")
            with self.assertRaises(ValueError):
                netguard.validate_public_url("https://err.example/b")
        self.assertEqual(len(error_calls), 2)

    def test_dns_cache_bypasses_ip_literals_and_validates_port_before_hit(self):
        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")):
            self.assertEqual(netguard.validate_public_url("http://93.184.216.34/a"), ("93.184.216.34",))
            with self.assertRaises(ValueError):
                netguard.validate_public_url("http://127.0.0.1/a")
        self.assertEqual(len(netguard._DNS_CACHE), 0)

        with mock.patch(
            "bvd.netguard.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))],
        ):
            self.assertEqual(netguard.validate_public_url("http://portcheck.example/a"), ("93.184.216.34",))
            with self.assertRaises(ValueError):
                netguard.validate_public_url("http://portcheck.example:99999/a")

    def test_dns_cache_sweeps_expired_evicts_lru_and_updates_in_place_at_capacity(self):
        now = [1000.0]
        ips = {
            "a.example": "93.184.216.1",
            "b.example": "93.184.216.2",
            "c.example": "93.184.216.3",
            "d.example": "93.184.216.4",
        }

        with mock.patch("bvd.netguard._DNS_CACHE_MAX_ENTRIES", 2), \
             mock.patch("bvd.netguard.time.monotonic", side_effect=lambda: now[0]), \
             patch_dns(ips):
            netguard.validate_public_url("https://a.example/1")
            now[0] = 1005.0
            netguard.validate_public_url("https://b.example/1")
            # Hit on a.example refreshes its LRU position ahead of b.example.
            now[0] = 1006.0
            self.assertEqual(netguard.validate_public_url("https://a.example/2"), ("93.184.216.1",))
            # Inserting c.example at capacity evicts least-recently-used b.example.
            now[0] = 1007.0
            netguard.validate_public_url("https://c.example/1")
            self.assertEqual(list(netguard._DNS_CACHE), ["a.example", "c.example"])

            # Updating an existing key at capacity refreshes it without evicting c.example.
            now[0] = 1008.0
            netguard._store_dns_cache("a.example", ("93.184.216.99",), netguard._DNS_CACHE_GENERATION)
            self.assertEqual(list(netguard._DNS_CACHE), ["c.example", "a.example"])

            # Once c.example expires, inserting d.example sweeps c.example and keeps a.example.
            now[0] = 1007.0 + netguard._DNS_CACHE_TTL
            netguard.validate_public_url("https://d.example/1")
            self.assertEqual(list(netguard._DNS_CACHE), ["a.example", "d.example"])

    def test_store_dns_cache_skips_write_after_generation_change(self):
        generation = netguard._DNS_CACHE_GENERATION
        netguard.clear_dns_cache()
        netguard._store_dns_cache("stale.example", ("93.184.216.34",), generation)
        self.assertEqual(len(netguard._DNS_CACHE), 0)


def _fake_connect_socket(family: int, connect_result: int) -> socket.socket:
    """A real non-blocking TCP socket whose connect_ex reports connect_result without connecting."""

    class _Sock(socket.socket):
        def connect_ex(self, _address):
            return connect_result

    sock = _Sock(family, socket.SOCK_STREAM)
    sock.setblocking(False)
    return sock


class ConnectPinnedRacingTest(unittest.TestCase):
    def setUp(self):
        netguard.clear_failed_addr_cache()
        self.addCleanup(netguard.clear_failed_addr_cache)
        self._cleanup_sockets: list[socket.socket] = []
        self.addCleanup(self._close_cleanup_sockets)

    def _close_cleanup_sockets(self):
        for s in self._cleanup_sockets:
            with contextlib.suppress(OSError):
                s.close()
        self._cleanup_sockets.clear()

    def _start_loopback_listener(self) -> tuple[socket.socket, int]:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(64)
        self._cleanup_sockets.append(srv)
        return srv, srv.getsockname()[1]

    def _closed_loopback_port(self) -> int:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.close()
        return port

    def test_interleaves_ipv6_and_ipv4_and_demotes_recently_failed(self):
        addrs = ("93.184.216.34", "93.184.216.35", "2606:2800:220:1::1", "2606:2800:220:1::2")
        self.assertEqual(
            netguard._order_connect_candidates(addrs, 443),
            ["2606:2800:220:1::1", "93.184.216.34", "2606:2800:220:1::2", "93.184.216.35"],
        )

    def test_staggered_multi_ip_fallback_and_late_socket_cleanup(self):
        _srv, ok_port = self._start_loopback_listener()
        real_create = netguard._create_nonblocking_socket
        stalled_socks: list[StalledConnectSocket] = []
        attempts: list[tuple[str, int]] = []

        def fake_create(addr, port, source_address=None):
            attempts.append((addr, port))
            if addr == "198.51.100.1":
                stalled = StalledConnectSocket(self._cleanup_sockets)
                stalled_socks.append(stalled)
                return stalled, (addr, port)
            if addr == "198.51.100.2":
                return real_create("127.0.0.1", ok_port, source_address)
            raise AssertionError(f"unexpected address {(addr, port)}")

        with mock.patch("bvd.netguard._CONNECT_STAGGER_DELAY", 0.08), \
             mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_create):
            started = time.monotonic()
            sock = netguard.connect_pinned(("198.51.100.1", "198.51.100.2"), 443, timeout=3.0)
            elapsed = time.monotonic() - started
        self.addCleanup(sock.close)

        self.assertGreaterEqual(elapsed, 0.06)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(sock.getpeername(), ("127.0.0.1", ok_port))
        self.assertNotEqual(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY), 0)
        self.assertEqual(sock.gettimeout(), 3.0)
        self.assertEqual(attempts, [("198.51.100.1", 443), ("198.51.100.2", 443)])

        # The losing stalled socket must be closed immediately before returning.
        self.assertEqual(len(stalled_socks), 1)
        self.assertTrue(stalled_socks[0].closed)
        self.assertEqual(stalled_socks[0].fileno(), -1)

    def test_demotes_unreachable_ip_across_consecutive_requests(self):
        _srv, ok_port = self._start_loopback_listener()
        real_create = netguard._create_nonblocking_socket
        attempts: list[tuple[str, int]] = []

        def fake_create(addr, port, source_address=None):
            attempts.append((addr, port))
            if addr == "198.51.100.10":
                return StalledConnectSocket(self._cleanup_sockets), (addr, port)
            return real_create("127.0.0.1", ok_port, source_address)

        with mock.patch("bvd.netguard._CONNECT_STAGGER_DELAY", 0.08), \
             mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_create):
            # First request hits dead IP first, then falls back after stagger delay.
            sock1 = netguard.connect_pinned(("198.51.100.10", "198.51.100.11"), 443, timeout=3.0)
            self.addCleanup(sock1.close)
            self.assertEqual(attempts, [("198.51.100.10", 443), ("198.51.100.11", 443)])

            # Second request tries the healthy IP immediately without stalling on the dead IP.
            attempts.clear()
            started = time.monotonic()
            sock2 = netguard.connect_pinned(("198.51.100.10", "198.51.100.11"), 443, timeout=3.0)
            elapsed = time.monotonic() - started
            self.addCleanup(sock2.close)

        self.assertLess(elapsed, 0.05)
        self.assertEqual(attempts, [("198.51.100.11", 443)])

    def test_fast_failure_launches_next_ip_immediately_and_all_failed_raises(self):
        _srv, ok_port = self._start_loopback_listener()
        closed_port = self._closed_loopback_port()
        real_create = netguard._create_nonblocking_socket

        def refuse_first(addr, _port, source_address=None):
            if addr == "198.51.100.20":
                return real_create("127.0.0.1", closed_port, source_address)
            return real_create("127.0.0.1", ok_port, source_address)

        with mock.patch("bvd.netguard._CONNECT_STAGGER_DELAY", 1.0), \
             mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=refuse_first):
            started = time.monotonic()
            sock = netguard.connect_pinned(("198.51.100.20", "198.51.100.21"), 443, timeout=3.0)
            elapsed = time.monotonic() - started
        self.addCleanup(sock.close)

        self.assertEqual(sock.getpeername(), ("127.0.0.1", ok_port))
        self.assertLess(elapsed, 0.2)

        def refuse_all(_addr, _port, source_address=None):
            return real_create("127.0.0.1", closed_port, source_address)

        with (
            mock.patch("bvd.netguard._CONNECT_STAGGER_DELAY", 0.05),
            mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=refuse_all),
            self.assertRaises(ConnectionRefusedError),
        ):
            netguard.connect_pinned(("198.51.100.30", "198.51.100.31"), 443, timeout=1.0)

    def test_concurrent_fallback_and_cancelled_connects_leave_no_threads_or_fds(self):
        _srv, ok_port = self._start_loopback_listener()
        real_create = netguard._create_nonblocking_socket
        peers_lock = threading.Lock()
        stalled_sockets: list[StalledConnectSocket] = []
        peer_sockets: list[socket.socket] = []

        def count_fds() -> int | None:
            if os.path.isdir("/proc/self/fd"):
                return len(os.listdir("/proc/self/fd"))
            return None

        def connect_threads() -> list[str]:
            return [t.name for t in threading.enumerate() if t.name.startswith("bvd-connect")]

        def fake_fallback_create(addr, port, source_address=None):
            if addr == "2606:2800:220:1::dead":
                local_peers: list[socket.socket] = []
                stalled = StalledConnectSocket(local_peers)
                with peers_lock:
                    stalled_sockets.append(stalled)
                    peer_sockets.extend(local_peers)
                return stalled, (addr, port)
            return real_create("127.0.0.1", ok_port, source_address)

        # 1. Concurrent dual-IP fallback connects.
        fd_before = count_fds()
        observed_connect_threads: list[str] = []

        def run_fallback(i: int) -> None:
            sock, winning_addr = netguard.connect_pinned_with_addr(
                ("2606:2800:220:1::dead", f"198.51.100.{i + 1}"),
                443,
                timeout=3.0,
                stagger_delay=0.05,
            )
            observed_connect_threads.extend(connect_threads())
            self.assertEqual(winning_addr, f"198.51.100.{i + 1}")
            sock.close()

        with (
            mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_fallback_create),
            concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool,
        ):
            list(pool.map(run_fallback, range(16)))

        self.assertEqual(observed_connect_threads, [])
        self.assertEqual(connect_threads(), [])
        self.assertEqual(len(stalled_sockets), 16)
        self.assertTrue(all(s.closed and s.fileno() == -1 for s in stalled_sockets))
        for p in peer_sockets:
            p.close()
        peer_sockets.clear()
        stalled_sockets.clear()
        if fd_before is not None:
            self.assertEqual(count_fds(), fd_before)

        # 2. Concurrent cancelled connects.
        netguard.clear_failed_addr_cache()
        entered_count = 0
        all_entered = threading.Event()
        cancel_event = threading.Event()
        num_cancel = 12

        def fake_stalled_create(addr, port, _source_address=None):
            nonlocal entered_count
            local_peers: list[socket.socket] = []
            stalled = StalledConnectSocket(local_peers)
            with peers_lock:
                stalled_sockets.append(stalled)
                peer_sockets.extend(local_peers)
                entered_count += 1
                if entered_count >= num_cancel:
                    all_entered.set()
            return stalled, (addr, port)

        def run_cancelled(_i: int) -> str:
            try:
                netguard.connect_pinned_with_addr(
                    ("2606:2800:220:1::dead", "198.51.100.99"),
                    443,
                    timeout=15.0,
                    cancel_event=cancel_event,
                    stagger_delay=1.0,
                )
            except netguard.ConnectCancelled:
                return "cancelled"
            return "unexpected"

        fd_before_cancel = count_fds()
        with (
            mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_stalled_create),
            concurrent.futures.ThreadPoolExecutor(max_workers=num_cancel) as pool,
        ):
            futures = [pool.submit(run_cancelled, i) for i in range(num_cancel)]
            self.assertTrue(all_entered.wait(timeout=2.0))
            self.assertEqual(connect_threads(), [])
            cancel_event.set()
            outcomes = [f.result(timeout=2.0) for f in futures]

        self.assertEqual(outcomes, ["cancelled"] * num_cancel)
        self.assertEqual(connect_threads(), [])
        self.assertEqual(len(netguard._FAILED_ADDRS), 0)
        self.assertTrue(all(s.closed and s.fileno() == -1 for s in stalled_sockets))
        for p in peer_sockets:
            p.close()
        if fd_before_cancel is not None:
            self.assertEqual(count_fds(), fd_before_cancel)

    def test_wakeable_cancel_fd_interrupts_stalled_connect_quickly(self):
        cancel_r, cancel_w = socket.socketpair()
        self._cleanup_sockets.extend([cancel_r, cancel_w])
        entered = threading.Event()
        stalled_socks: list[StalledConnectSocket] = []

        def fake_create(addr, port, _source_address=None):
            stalled = StalledConnectSocket(self._cleanup_sockets)
            stalled_socks.append(stalled)
            entered.set()
            return stalled, (addr, port)

        outcome: dict[str, BaseException] = {}

        def worker():
            try:
                netguard.connect_pinned_with_addr(
                    ("2606:2800:220:1::dead", "198.51.100.1"),
                    443,
                    timeout=15.0,
                    stagger_delay=5.0,
                    cancel_fd=cancel_r,
                )
            except BaseException as exc:
                outcome["exc"] = exc

        with mock.patch("bvd.netguard._CANCEL_POLL_INTERVAL", 5.0), \
             mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_create):
            t = threading.Thread(target=worker)
            t.start()
            self.assertTrue(entered.wait(timeout=2.0))
            started = time.monotonic()
            cancel_w.send(b"x")
            t.join(timeout=2.0)
            elapsed = time.monotonic() - started

        self.assertFalse(t.is_alive())
        self.assertIsInstance(outcome.get("exc"), netguard.ConnectCancelled)
        self.assertLess(elapsed, 0.05)
        self.assertEqual(len(netguard._FAILED_ADDRS), 0)
        self.assertEqual(len(stalled_socks), 1)
        self.assertTrue(stalled_socks[0].closed)
        self.assertEqual(stalled_socks[0].fileno(), -1)

    def test_win32_select_exceptfds_wakes_failed_connect_immediately(self):
        _srv, ok_port = self._start_loopback_listener()
        real_create = netguard._create_nonblocking_socket
        attempts: list[str] = []

        class _Win32RefusedSocket:
            def __init__(self):
                self.closed = False

            def connect_ex(self, _address):
                return 10035  # WSAEWOULDBLOCK

            def getsockopt(self, level, optname):
                if level == socket.SOL_SOCKET and optname == socket.SO_ERROR:
                    return errno.ECONNREFUSED
                return 0

            def shutdown(self, _how):
                pass

            def close(self):
                self.closed = True

        first_sock = _Win32RefusedSocket()

        def fake_create(addr, port, source_address=None):
            attempts.append(addr)
            if addr == "198.51.100.40":
                return first_sock, (addr, port)
            return real_create("127.0.0.1", ok_port, source_address)

        def fake_select(_rlist, wlist, xlist, _timeout):
            if first_sock in xlist:
                return ([], [], [first_sock])
            return ([], list(wlist), [])

        with mock.patch("bvd.netguard.sys.platform", "win32"), \
             mock.patch("bvd.netguard.select.select", side_effect=fake_select), \
             mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_create):
            started = time.monotonic()
            sock, winning_addr = netguard.connect_pinned_with_addr(
                ("198.51.100.40", "198.51.100.41"),
                443,
                timeout=5.0,
                stagger_delay=2.0,
            )
            elapsed = time.monotonic() - started
        self.addCleanup(sock.close)

        self.assertEqual(winning_addr, "198.51.100.41")
        self.assertEqual(attempts, ["198.51.100.40", "198.51.100.41"])
        self.assertTrue(first_sock.closed)
        self.assertLess(elapsed, 0.2)

    def test_eagain_from_connect_is_a_failure_not_an_unconnected_winner(self):
        # On Linux, EAGAIN from a non-blocking connect means no local port was free. The socket is
        # unconnected yet polls writable with SO_ERROR 0, so it must never be returned as a winner.
        _srv, ok_port = self._start_loopback_listener()
        real_create = netguard._create_nonblocking_socket
        unconnected: list[socket.socket] = []

        def fake_create(addr, port, source_address=None):
            if addr == "198.51.100.50":
                sock = _fake_connect_socket(socket.AF_INET, errno.EAGAIN)
                unconnected.append(sock)
                return sock, (addr, port)
            return real_create("127.0.0.1", ok_port, source_address)

        with mock.patch("bvd.netguard.sys.platform", "linux"), \
             mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_create):
            sock, winning_addr = netguard.connect_pinned_with_addr(
                ("198.51.100.50", "198.51.100.51"), 443, timeout=5.0, stagger_delay=2.0,
            )
        self.addCleanup(sock.close)
        self.assertEqual(winning_addr, "198.51.100.51")
        sock.getpeername()  # really connected
        self.assertEqual(unconnected[0].fileno(), -1)
        self.assertIn(("198.51.100.50", 443), netguard._FAILED_ADDRS)

    def test_writable_socket_without_peer_is_not_returned_as_winner(self):
        _srv, ok_port = self._start_loopback_listener()
        real_create = netguard._create_nonblocking_socket

        def fake_create(addr, port, source_address=None):
            if addr == "198.51.100.60":
                # Reports "connected" without ever connecting.
                return _fake_connect_socket(socket.AF_INET, 0), (addr, port)
            return real_create("127.0.0.1", ok_port, source_address)

        with mock.patch("bvd.netguard._create_nonblocking_socket", side_effect=fake_create):
            sock, winning_addr = netguard.connect_pinned_with_addr(
                ("198.51.100.60", "198.51.100.61"), 443, timeout=5.0, stagger_delay=2.0,
            )
        self.addCleanup(sock.close)
        self.assertEqual(winning_addr, "198.51.100.61")

    def test_failed_addr_cache_sweeps_expired_evicts_lru_and_updates_in_place_at_capacity(self):
        now = [2000.0]
        with mock.patch("bvd.netguard._FAILED_ADDR_MAX_ENTRIES", 2), \
             mock.patch("bvd.netguard.time.monotonic", side_effect=lambda: now[0]):
            netguard._record_connect_failure("198.51.100.1", 443)
            now[0] = 2005.0
            netguard._record_connect_failure("198.51.100.2", 443)

            # Updating an existing key at capacity refreshes recency without evicting other entries.
            now[0] = 2006.0
            netguard._record_connect_failure("198.51.100.1", 443)
            self.assertEqual(list(netguard._FAILED_ADDRS), [("198.51.100.2", 443), ("198.51.100.1", 443)])

            # Inserting a new key at capacity with no expired entries evicts the oldest entry.
            now[0] = 2007.0
            netguard._record_connect_failure("198.51.100.3", 443)
            self.assertEqual(list(netguard._FAILED_ADDRS), [("198.51.100.1", 443), ("198.51.100.3", 443)])

            # Once .1 expires, inserting .4 sweeps .1 and retains unexpired .3.
            now[0] = 2006.0 + netguard._FAILED_ADDR_TTL
            netguard._record_connect_failure("198.51.100.4", 443)
            self.assertEqual(list(netguard._FAILED_ADDRS), [("198.51.100.3", 443), ("198.51.100.4", 443)])

    def test_order_connect_candidates_expires_stale_entries_without_reordering_failed_cache(self):
        now = [3000.0]
        with mock.patch("bvd.netguard.time.monotonic", side_effect=lambda: now[0]):
            netguard._record_connect_failure("198.51.100.1", 443)
            now[0] = 3010.0
            netguard._record_connect_failure("198.51.100.2", 443)

            # Reading an active failed entry demotes it without touching its LRU position.
            now[0] = 3020.0
            self.assertEqual(
                netguard._order_connect_candidates(("198.51.100.1", "198.51.100.3"), 443),
                ["198.51.100.3", "198.51.100.1"],
            )
            self.assertEqual(list(netguard._FAILED_ADDRS), [("198.51.100.1", 443), ("198.51.100.2", 443)])

            # Reading an expired entry treats it as healthy and deletes it from the cache.
            now[0] = 3000.0 + netguard._FAILED_ADDR_TTL
            self.assertEqual(
                netguard._order_connect_candidates(("198.51.100.1", "198.51.100.2"), 443),
                ["198.51.100.1", "198.51.100.2"],
            )
            self.assertEqual(list(netguard._FAILED_ADDRS), [("198.51.100.2", 443)])


class NetguardLocalPrivateHostTest(unittest.TestCase):
    def test_rejects_empty_localhost_and_non_public_hosts(self):
        for host in (
            "",
            ".",
            "...",
            "localhost",
            "LOCALHOST",
            "localhost.",
            "LocalHost.",
            "sub.localhost",
            "Sub.LocalHost",
            "sub.localhost.",
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "::1",
            "::",
            "fc00::1",
            "fe80::1",
            "fe80::1%eth0",
            "::1%lo0",
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.1",
            "::ffff:169.254.169.254",
            "2130706433",
            "127.1",
            "0x7f000001",
            "10.1",
            "0",
        ):
            with self.subTest(host=host):
                self.assertTrue(netguard.is_local_or_private_host(host))

    def test_allows_public_ips_shorthand_and_domains(self):
        for host in (
            "93.184.216.34",
            "2606:2800:220:1:248:1893:25c8:1946",
            "2606:2800:220:1:248:1893:25c8:1946%eth0",
            "::ffff:93.184.216.34",
            "1572395042",
            "93.184.55330",
            "example.com",
            "example.com.",
            "notlocalhost.example",
            "例え.jp",
            "münchen.de",
        ):
            with self.subTest(host=host):
                self.assertFalse(netguard.is_local_or_private_host(host))


if __name__ == "__main__":
    unittest.main()
