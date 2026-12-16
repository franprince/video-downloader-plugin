import http.server
import socket
import threading
import unittest
from unittest import mock

from bvd.hls import fetch_text, hls_summary
from bvd.netguard import validate_public_url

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


if __name__ == "__main__":
    unittest.main()
