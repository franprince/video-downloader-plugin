"""yt-dlp keeps host-only browser cookies on their exact host (cookie_scope plugin)."""

import http.cookiejar
import http.server
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
import urllib.request
from pathlib import Path

from bvd.commands import build_probe_cmd
from bvd.cookiefile import write_cookie_file
from bvd.proxy import proxy_env
from bvd.ytdlp_plugins import load_plugins

from tests._http_harness import start_http_server

# Dotted names on purpose: http.cookiejar appends ".local" to dotless hosts such as
# "localhost", which hides the difference between host-only and domain cookies.
COOKIES = [
    {"name": "parent_host", "value": "p", "domain": "example.com", "path": "/", "hostOnly": True},
    {"name": "domain_wide", "value": "d", "domain": ".example.com", "path": "/", "hostOnly": False},
    {"name": "sub_host", "value": "s", "domain": "sub.example.com", "path": "/", "hostOnly": True},
]
EXPECTED = {
    "example.com": {"parent_host=p", "domain_wide=d"},
    "sub.example.com": {"domain_wide=d", "sub_host=s"},
}
PLAYLIST = b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nseg0.ts\n#EXT-X-ENDLIST\n"


def _cookie_names(header: str | None) -> set[str]:
    return {part for part in (header or "").split("; ") if part}


def _cookie_header(jar: http.cookiejar.CookieJar, url: str) -> str | None:
    req = urllib.request.Request(url)
    jar.add_cookie_header(req)
    return req.get_header("Cookie")


class HostOnlyCookiePluginTest(unittest.TestCase):
    def setUp(self):
        load_plugins()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cookie_path = write_cookie_file(COOKIES, Path(self._tmp.name))

    def _yt_dlp_jar(self):
        from yt_dlp.cookies import YoutubeDLCookieJar

        jar = YoutubeDLCookieJar(str(self.cookie_path))
        jar.load()
        return jar

    def test_yt_dlp_jar_scopes_host_only_cookies(self):
        jar = self._yt_dlp_jar()
        for host, expected in EXPECTED.items():
            with self.subTest(host=host):
                self.assertEqual(_cookie_names(jar.get_cookie_header(f"https://{host}/v.m3u8")), expected)

    def test_merged_yt_dlp_jar_keeps_strict_policy(self):
        # yt-dlp's load_cookies returns a fresh YoutubeDLCookieJar(), not the jar that read the file.
        from yt_dlp.cookies import load_cookies

        jar = load_cookies(str(self.cookie_path), None, None)
        self.assertEqual(_cookie_names(jar.get_cookie_header("https://sub.example.com/")),
                         EXPECTED["sub.example.com"])

    def test_requests_session_copy_scopes_host_only_cookies(self):
        # requests copies the session jar into a new RequestsCookieJar for every request and redirect.
        try:
            import requests
        except ImportError:
            self.skipTest("requests is not installed; yt-dlp then uses urllib")
        session = requests.Session()
        session.cookies = self._yt_dlp_jar()
        for host, expected in EXPECTED.items():
            with self.subTest(host=host):
                prepared = session.prepare_request(requests.Request("GET", f"https://{host}/v.m3u8"))
                self.assertEqual(_cookie_names(prepared.headers.get("Cookie")), expected)

    def test_policies_are_not_replaced(self):
        policy = http.cookiejar.DefaultCookiePolicy(blocked_domains=["blocked.example"])
        from yt_dlp.cookies import YoutubeDLCookieJar

        jar = YoutubeDLCookieJar(None, False, policy)
        self.assertIs(jar._policy, policy)
        self.assertEqual(policy.blocked_domains(), ("blocked.example",))
        self.assertTrue(policy.strict_ns_domain & http.cookiejar.DefaultCookiePolicy.DomainStrictNonDomain)
        # Only yt-dlp's and requests' jar classes are patched, not the stdlib base class.
        self.assertEqual(http.cookiejar.CookieJar()._policy.strict_ns_domain,
                         http.cookiejar.DefaultCookiePolicy.DomainLiberal)


class _RecordingProxy(http.server.BaseHTTPRequestHandler):
    """Plain-HTTP proxy that answers itself: example.com redirects to sub.example.com."""

    seen: list[tuple[str, str, str | None]]

    def _handle(self, send_body: bool):
        url = urllib.parse.urlsplit(self.path)
        self.seen.append((url.hostname or "", url.path, self.headers.get("Cookie")))
        if url.hostname == "example.com":
            self.send_response(302)
            self.send_header("Location", "http://sub.example.com/p.m3u8")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Content-Length", str(len(PLAYLIST)))
        self.end_headers()
        if send_body:
            self.wfile.write(PLAYLIST)

    def do_GET(self):
        self._handle(send_body=True)

    def do_HEAD(self):
        self._handle(send_body=False)

    def log_message(self, *args):
        pass


class YtDlpWireTest(unittest.TestCase):
    """Run the real yt-dlp probe command line and read the Cookie header each host receives."""

    def _probe_through_proxy(self, extra_args: list[str]) -> list[tuple[str, str, str | None]]:
        seen: list[tuple[str, str, str | None]] = []
        handler = type("Handler", (_RecordingProxy,), {"seen": seen})
        port = start_http_server(self, handler, server_cls=http.server.ThreadingHTTPServer)
        with tempfile.TemporaryDirectory() as tmp:
            cookie_path = write_cookie_file(COOKIES, Path(tmp))
            req = {"url": "http://example.com/start.m3u8", "kind": "stream"}
            cmd = build_probe_cmd(req, cookie_path, [sys.executable, "-m", "yt_dlp", *extra_args])
            result = subprocess.run(cmd, env=proxy_env(f"http://127.0.0.1:{port}"),
                                    capture_output=True, text=True, timeout=120)
        hosts = {host for host, _, _ in seen}
        self.assertEqual(hosts, set(EXPECTED), f"requests seen: {seen}\nstderr: {result.stderr}")
        return seen

    def _assert_scoped(self, seen):
        for host, path, cookie in seen:
            with self.subTest(host=host, path=path):
                self.assertEqual(_cookie_names(cookie), EXPECTED[host])

    def test_default_handler_keeps_host_only_cookies_on_their_host(self):
        # requests when installed, which is yt-dlp's preferred handler.
        self._assert_scoped(self._probe_through_proxy([]))

    def test_urllib_handler_keeps_host_only_cookies_on_their_host(self):
        self._assert_scoped(self._probe_through_proxy(["--compat-options", "prefer-legacy-http-handler"]))


if __name__ == "__main__":
    unittest.main()
