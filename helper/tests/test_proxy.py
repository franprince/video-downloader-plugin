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
