import base64
import concurrent.futures
import http.client
import http.server
import socket
import threading
import unittest
import urllib.parse
from unittest import mock

from bvd.proxy import SSRFGuardProxy, proxy_env, redact_proxy_credentials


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
             mock.patch("bvd.proxy._connect_pinned", side_effect=AssertionError("unexpected connect")):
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
        with mock.patch("bvd.proxy._connect_pinned", side_effect=AssertionError("must not connect")):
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
        with mock.patch("bvd.proxy._connect_pinned", side_effect=AssertionError("must not connect")):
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
             mock.patch("bvd.proxy._connect_pinned", side_effect=AssertionError("must not connect")):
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

        upstream = http.server.HTTPServer(("127.0.0.1", 0), UpstreamHandler)
        upstream_port = upstream.server_address[1]
        t = threading.Thread(target=upstream.serve_forever, daemon=True)
        t.start()
        self.addCleanup(upstream.shutdown)
        self.addCleanup(upstream.server_close)

        real_create_connection = socket.create_connection
        real_getaddrinfo = socket.getaddrinfo
        connected_addrs = []
        dns_calls = []

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "cdn.example":
                dns_calls.append(host)
                # Return public IP first, loopback if erroneously queried a second time.
                ip = "93.184.216.34" if len(dns_calls) == 1 else "127.0.0.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
            return real_getaddrinfo(host, port, *args, **kwargs)

        def fake_create_connection(address, *args, **kwargs):
            if address != (self.proxy.host, self.proxy.port):
                connected_addrs.append(address)
            if address == ("93.184.216.34", upstream_port):
                return real_create_connection(("127.0.0.1", upstream_port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        auth = _auth_header(self.proxy.url)
        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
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
        real_getaddrinfo = socket.getaddrinfo
        connected_addrs = []
        dns_calls = []

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "tunnel.example":
                dns_calls.append(host)
                ip = "93.184.216.34" if len(dns_calls) == 1 else "127.0.0.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
            return real_getaddrinfo(host, port, *args, **kwargs)

        def fake_create_connection(address, *args, **kwargs):
            if address != (self.proxy.host, self.proxy.port):
                connected_addrs.append(address)
            if address == ("93.184.216.34", echo_port):
                return real_create_connection(("127.0.0.1", echo_port), *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        auth = _auth_header(self.proxy.url)
        with mock.patch("bvd.netguard.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             mock.patch("bvd.proxy.socket.create_connection", side_effect=fake_create_connection):
            with socket.create_connection((self.proxy.host, self.proxy.port), timeout=5) as sock:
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

        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ConcurrentHandler)
        upstream_port = upstream.server_address[1]
        t = threading.Thread(target=upstream.serve_forever, daemon=True)
        t.start()
        self.addCleanup(upstream.shutdown)
        self.addCleanup(upstream.server_close)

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

        with mock.patch("bvd.proxy.socket.create_connection", side_effect=fake_create_connection):
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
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
        self._sock.close()
        self._thread.join(timeout=2)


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
               f"Proxy-Authorization: {self.auth}\r\n\r\n").encode("ascii")
        return _raw_proxy_request(self.proxy.host, self.proxy.port, req)

    def test_request_body_split_across_tcp_segments_is_forwarded_whole(self):
        upstream = self.upstream(
            lambda conn, _req: conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"), body_length=10)
        head = (f"POST http://media.example:{upstream.port}/api HTTP/1.1\r\nHost: media.example\r\n"
                f"Content-Length: 10\r\nProxy-Authorization: {self.auth}\r\n\r\n").encode("ascii")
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
        try:
            self.assertEqual(idle.recv(1), b"")
        except ConnectionError:
            pass  # a reset is an equally clear close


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


if __name__ == "__main__":
    unittest.main()
