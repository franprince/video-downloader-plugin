import http.cookiejar
import http.server
import math
import tempfile
import unittest
import urllib.request
from pathlib import Path

from bvd.cookiefile import build_cookie_jar, write_cookie_file
from bvd.http_fetch import PinnedConnectionPool, fetch_pooled_get
from tests._http_harness import patch_dns, patch_loopback_connect, start_http_server

PERSISTENT = {"name": "sid", "value": "abc", "domain": ".bitfan.net", "path": "/", "secure": True,
              "httpOnly": True, "hostOnly": False, "expirationDate": 1798761600.5}
SESSION = {"name": "tok", "value": "x1", "domain": "bitfan.net", "path": "/live", "secure": False,
           "httpOnly": False, "hostOnly": True}


class CookieFileTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_lines(self):
        text = write_cookie_file([PERSISTENT, SESSION], self.d).read_text()
        self.assertTrue(text.startswith("# Netscape HTTP Cookie File\n"))
        self.assertIn("#HttpOnly_.bitfan.net\tTRUE\t/\tTRUE\t1798761600\tsid\tabc\n", text)
        self.assertIn("bitfan.net\tFALSE\t/live\tFALSE\t0\ttok\tx1\n", text)

    def test_mode_0600(self):
        self.assertEqual(write_cookie_file([SESSION], self.d).stat().st_mode & 0o777, 0o600)

    def test_skips_values_that_break_format(self):
        for field in ("domain", "path", "name", "value"):
            for char in ("\t", "\r", "\n", "\x00"):
                with self.subTest(field=field, char=repr(char)):
                    bad = dict(SESSION, **{field: f"a{char}b"})
                    text = write_cookie_file([bad, PERSISTENT], self.d).read_text()
                    lines = text.splitlines()
                    self.assertEqual(len(lines), 2)
                    self.assertEqual(lines[0], "# Netscape HTTP Cookie File")
                    self.assertIn("#HttpOnly_.bitfan.net\tTRUE\t/\tTRUE\t1798761600\tsid\tabc", lines[1])

    def test_skips_empty_or_whitespace_domains(self):
        for domain in ("", ".", "...", "   ", ".   ", ".. \t "):
            with self.subTest(domain=repr(domain)):
                bad = dict(SESSION, domain=domain)
                text = write_cookie_file([bad], self.d).read_text()
                self.assertEqual(text, "# Netscape HTTP Cookie File\n")

    def test_skips_missing_or_non_string_fields(self):
        malformed = [
            {"value": "v", "domain": "example.com"},
            {"name": "k", "domain": "example.com"},
            {"name": "k", "value": "v"},
            dict(SESSION, name=123),
            dict(SESSION, value=None),
            dict(SESSION, domain=None),
            dict(SESSION, domain=42),
            dict(SESSION, path=123),
            dict(SESSION, path=["/"]),
        ]
        text = write_cookie_file(malformed + [SESSION], self.d).read_text()
        self.assertEqual(
            text,
            "# Netscape HTTP Cookie File\nbitfan.net\tFALSE\t/live\tFALSE\t0\ttok\tx1\n",
        )

    def test_empty_or_missing_path_defaults_to_root(self):
        missing = {k: v for k, v in SESSION.items() if k != "path"}
        none_path = dict(SESSION, path=None)
        empty_path = dict(SESSION, path="")
        for cookie in (missing, none_path, empty_path):
            text = write_cookie_file([cookie], self.d).read_text()
            self.assertEqual(
                text,
                "# Netscape HTTP Cookie File\nbitfan.net\tFALSE\t/\tFALSE\t0\ttok\tx1\n",
            )

    def test_rejects_domain_and_path_line_injection(self):
        injected = [
            {
                "name": "k", "value": "v", "domain": "example.com",
                "path": "/a\tFALSE\t0\torig\t1\n.other.example\tTRUE\t/", "hostOnly": True,
            },
            {
                "name": "k2", "value": "v2",
                "domain": "example.com\tFALSE\t/\tFALSE\t0\tx\ty\ndomain-inj.example",
                "path": "/", "hostOnly": True,
            },
        ]
        cookie_path = write_cookie_file(injected, self.d)
        self.assertEqual(cookie_path.read_text(), "# Netscape HTTP Cookie File\n")
        jar = http.cookiejar.MozillaCookieJar(str(cookie_path))
        jar.load(ignore_discard=True, ignore_expires=True)
        self.assertEqual(list(jar), [])

    def test_yt_dlp_accepts_it(self):
        from yt_dlp.cookies import YoutubeDLCookieJar

        jar = YoutubeDLCookieJar(str(write_cookie_file([PERSISTENT, SESSION], self.d)))
        jar.load()
        self.assertEqual(sorted(c.name for c in jar), ["sid", "tok"])

    def _cookie_header(self, jar: http.cookiejar.CookieJar, url: str) -> str | None:
        req = urllib.request.Request(url)
        jar.add_cookie_header(req)
        return req.get_header("Cookie")

    def test_build_cookie_jar_matches_yt_dlp_headers_across_scenarios(self):
        from yt_dlp.cookies import YoutubeDLCookieJar

        future = 4102444800.5  # 2100-01-01
        cookies = [
            {"name": "sid", "value": "sec-sub", "domain": ".bitfan.net", "path": "/", "secure": True,
             "httpOnly": True, "hostOnly": False, "expirationDate": future},
            {"name": "tok", "value": "host-sess", "domain": "bitfan.net", "path": "/live", "secure": False,
             "httpOnly": False, "hostOnly": True},
            {"name": "wwwonly", "value": "exact", "domain": "www.bitfan.net", "path": "/", "secure": False,
             "httpOnly": False, "hostOnly": True, "expirationDate": future},
            {"name": "zero", "value": "sess0", "domain": "bitfan.net", "path": "", "secure": False,
             "httpOnly": True, "hostOnly": False, "expirationDate": 0},
            {"name": "old", "value": "expired", "domain": ".bitfan.net", "path": "/", "secure": False,
             "httpOnly": False, "hostOnly": False, "expirationDate": 1},
            {"name": "", "value": "bareval", "domain": ".bitfan.net", "path": "/", "secure": False,
             "httpOnly": False, "hostOnly": False, "expirationDate": future},
            {"name": "other", "value": "x", "domain": ".other.example", "path": "/", "secure": False,
             "httpOnly": False, "hostOnly": False, "expirationDate": future},
            # Malformed cookies that both paths must ignore:
            {"name": "bad\tname", "value": "v", "domain": "bitfan.net", "path": "/", "hostOnly": True},
            {"name": "badpath", "value": "v", "domain": "bitfan.net", "path": "/a\nb", "hostOnly": True},
            {"name": "empty", "value": "v", "domain": "...", "path": "/", "hostOnly": True},
            {"name": 123, "value": "v", "domain": "bitfan.net", "path": "/", "hostOnly": True},
        ]

        mem_jar = build_cookie_jar(cookies)
        disk_jar = YoutubeDLCookieJar(str(write_cookie_file(cookies, self.d)))
        disk_jar.load()
        disk_jar.set_policy(
            http.cookiejar.DefaultCookiePolicy(
                strict_ns_domain=http.cookiejar.DefaultCookiePolicy.DomainStrictNonDomain,
            )
        )

        urls = (
            "https://bitfan.net/live/stream.m3u8",
            "http://bitfan.net/live/stream.m3u8",
            "https://www.bitfan.net/live/stream.m3u8",
            "https://sub.www.bitfan.net/live/stream.m3u8",
            "https://cdn.bitfan.net/live/stream.m3u8",
            "http://cdn.bitfan.net/other/stream.m3u8",
            "https://other.example/live/stream.m3u8",
            "https://unrelated.example/",
        )
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self._cookie_header(mem_jar, url), self._cookie_header(disk_jar, url))

        # Verify HttpOnly metadata, hostOnly domain flags, session discard flag, and expired exclusion explicitly.
        by_name = {c.name: c for c in mem_jar}
        self.assertTrue(by_name["sid"].has_nonstandard_attr("HttpOnly"))
        self.assertTrue(by_name["zero"].has_nonstandard_attr("HttpOnly"))
        self.assertFalse(by_name["tok"].has_nonstandard_attr("HttpOnly"))
        self.assertEqual(by_name["tok"].domain, "bitfan.net")
        self.assertFalse(by_name["tok"].domain_specified)
        self.assertFalse(by_name["tok"].domain_initial_dot)
        self.assertEqual(by_name["sid"].domain, ".bitfan.net")
        self.assertTrue(by_name["sid"].domain_specified)
        self.assertTrue(by_name["sid"].domain_initial_dot)
        self.assertTrue(by_name["tok"].discard)
        self.assertIsNone(by_name["tok"].expires)
        self.assertTrue(by_name["zero"].discard)
        self.assertIsNone(by_name["zero"].expires)
        self.assertNotIn("old=expired", self._cookie_header(mem_jar, "https://bitfan.net/live/stream.m3u8") or "")
        self.assertNotIn("sid=sec-sub", self._cookie_header(mem_jar, "http://bitfan.net/live/stream.m3u8") or "")
        self.assertIn("sid=sec-sub", self._cookie_header(mem_jar, "https://cdn.bitfan.net/live/stream.m3u8") or "")
        self.assertIn("tok=host-sess", self._cookie_header(mem_jar, "https://bitfan.net/live/stream.m3u8") or "")
        self.assertNotIn("tok=host-sess", self._cookie_header(mem_jar, "https://www.bitfan.net/live/stream.m3u8") or "")
        self.assertNotIn("tok=host-sess", self._cookie_header(mem_jar, "https://cdn.bitfan.net/live/stream.m3u8") or "")
        self.assertIn("wwwonly=exact", self._cookie_header(mem_jar, "https://www.bitfan.net/live/stream.m3u8") or "")
        self.assertNotIn("wwwonly=exact", self._cookie_header(mem_jar, "https://cdn.bitfan.net/live/stream.m3u8") or "")
        self.assertNotIn("wwwonly=exact", self._cookie_header(mem_jar, "https://sub.www.bitfan.net/live/stream.m3u8") or "")

    def test_host_only_and_host_prefix_cookies_do_not_leak_to_subdomains(self):
        future = 4102444800.5  # 2100-01-01
        cookies = [
            {"name": "__Host-sid", "value": "root-secret", "domain": "example.com", "path": "/",
             "secure": True, "httpOnly": True, "hostOnly": True, "expirationDate": future},
            {"name": "host_sess", "value": "root-only", "domain": "example.com", "path": "/",
             "secure": False, "httpOnly": True, "hostOnly": True},
            {"name": "www_only", "value": "www-secret", "domain": "www.example.com", "path": "/",
             "secure": True, "httpOnly": False, "hostOnly": True, "expirationDate": future},
            {"name": "dom_sess", "value": "shared", "domain": ".example.com", "path": "/",
             "secure": True, "httpOnly": True, "hostOnly": False, "expirationDate": future},
        ]
        jar = build_cookie_jar(cookies)

        root_hdr = self._cookie_header(jar, "https://example.com/master.m3u8") or ""
        self.assertIn("__Host-sid=root-secret", root_hdr)
        self.assertIn("host_sess=root-only", root_hdr)
        self.assertIn("dom_sess=shared", root_hdr)
        self.assertNotIn("www_only=www-secret", root_hdr)

        cdn_hdr = self._cookie_header(jar, "https://cdn.example.com/variant.m3u8") or ""
        self.assertIn("dom_sess=shared", cdn_hdr)
        self.assertNotIn("__Host-sid=", cdn_hdr)
        self.assertNotIn("host_sess=", cdn_hdr)
        self.assertNotIn("www_only=", cdn_hdr)

        www_hdr = self._cookie_header(jar, "https://www.example.com/master.m3u8") or ""
        self.assertIn("www_only=www-secret", www_hdr)
        self.assertIn("dom_sess=shared", www_hdr)
        self.assertNotIn("__Host-sid=", www_hdr)
        self.assertNotIn("host_sess=", www_hdr)

        nested_hdr = self._cookie_header(jar, "https://sub.www.example.com/variant.m3u8") or ""
        self.assertIn("dom_sess=shared", nested_hdr)
        self.assertNotIn("__Host-sid=", nested_hdr)
        self.assertNotIn("host_sess=", nested_hdr)
        self.assertNotIn("www_only=", nested_hdr)

    def test_host_only_exact_match_for_ipv4_literals_and_mixed_case_domains(self):
        cookies = [
            {"name": "ip_tok", "value": "v4", "domain": "93.184.216.34", "path": "/",
             "secure": True, "httpOnly": True, "hostOnly": True},
            {"name": "mixed_host", "value": "mc", "domain": "Example.COM", "path": "/",
             "secure": True, "httpOnly": False, "hostOnly": True},
            {"name": "mixed_dom", "value": "md", "domain": ".Example.COM", "path": "/",
             "secure": True, "httpOnly": False, "hostOnly": False},
        ]
        jar = build_cookie_jar(cookies)

        self.assertEqual(self._cookie_header(jar, "https://93.184.216.34/live.m3u8"), "ip_tok=v4")
        self.assertIsNone(self._cookie_header(jar, "https://93.184.216.35/live.m3u8"))
        self.assertIsNone(self._cookie_header(jar, "https://sub.93.184.216.34.example/live.m3u8"))

        lower_hdr = self._cookie_header(jar, "https://example.com/live.m3u8") or ""
        self.assertIn("mixed_host=mc", lower_hdr)
        self.assertIn("mixed_dom=md", lower_hdr)

        upper_hdr = self._cookie_header(jar, "https://EXAMPLE.COM/live.m3u8") or ""
        self.assertIn("mixed_host=mc", upper_hdr)
        self.assertIn("mixed_dom=md", upper_hdr)

        sub_hdr = self._cookie_header(jar, "https://sub.Example.COM/live.m3u8") or ""
        self.assertNotIn("mixed_host=", sub_hdr)
        self.assertIn("mixed_dom=md", sub_hdr)

    def test_redirect_hop_isolates_initial_and_extracted_host_only_cookies(self):
        seen: list[tuple[str, str | None, str | None]] = []

        class RedirectCookieHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                seen.append((self.path, self.headers.get("Host"), self.headers.get("Cookie")))
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", f"http://sub.example.com:{port}/dest")
                    self.send_header("Set-Cookie", "resp_host=origin-only; Path=/")
                    self.send_header("Set-Cookie", "resp_dom=sub-ok; Domain=example.com; Path=/")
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

        port = start_http_server(
            self,
            RedirectCookieHandler,
            server_cls=http.server.ThreadingHTTPServer,
        )
        jar = build_cookie_jar([
            {"name": "init_host", "value": "h1", "domain": "example.com", "path": "/",
             "secure": False, "httpOnly": True, "hostOnly": True},
            {"name": "init_dom", "value": "d1", "domain": ".example.com", "path": "/",
             "secure": False, "httpOnly": True, "hostOnly": False},
        ])
        pool = PinnedConnectionPool()
        self.addCleanup(pool.close_all)

        with patch_loopback_connect(port), patch_dns(
            {"example.com": "93.184.216.34", "sub.example.com": "93.184.216.34"}
        ):
            body, final_url = fetch_pooled_get(
                f"http://example.com:{port}/start",
                pool=pool,
                timeout=5.0,
                max_redirects=3,
                cookie_jar=jar,
                consume=lambda resp, url, _: (resp.read(), url),
                pinned_addrs=("93.184.216.34",),
            )
            self.assertEqual(body, b"ok")
            self.assertEqual(final_url, f"http://sub.example.com:{port}/dest")

            # Follow-up request to origin host confirms extracted host-only cookie is still sent there.
            fetch_pooled_get(
                f"http://example.com:{port}/after",
                pool=pool,
                timeout=5.0,
                max_redirects=3,
                cookie_jar=jar,
                consume=lambda resp, url, _: (resp.read(), url),
                pinned_addrs=("93.184.216.34",),
            )

        self.assertEqual(len(seen), 3)
        # Initial hop to example.com gets both host-only and domain-scoped cookies.
        self.assertIn("init_host=h1", seen[0][2] or "")
        self.assertIn("init_dom=d1", seen[0][2] or "")
        # Redirect hop to sub.example.com drops both pre-existing and Set-Cookie host-only cookies.
        sub_cookie = seen[1][2] or ""
        self.assertNotIn("init_host=", sub_cookie)
        self.assertNotIn("resp_host=", sub_cookie)
        self.assertIn("init_dom=d1", sub_cookie)
        self.assertIn("resp_dom=sub-ok", sub_cookie)
        # Origin host still receives its extracted host-only cookie.
        after_cookie = seen[2][2] or ""
        self.assertIn("init_host=h1", after_cookie)
        self.assertIn("resp_host=origin-only", after_cookie)
        self.assertIn("resp_dom=sub-ok", after_cookie)

    def test_netscape_cookie_file_format_preserves_host_only_and_domain_flags(self):
        future = 4102444800.5
        cookies = [
            {"name": "__Host-sid", "value": "s1", "domain": "example.com", "path": "/",
             "secure": True, "httpOnly": True, "hostOnly": True, "expirationDate": future},
            {"name": "dom_tok", "value": "d1", "domain": "example.com", "path": "/v",
             "secure": False, "httpOnly": False, "hostOnly": False, "expirationDate": future},
        ]
        path = write_cookie_file(cookies, self.d)
        text = path.read_text()
        self.assertEqual(
            text,
            "# Netscape HTTP Cookie File\n"
            "#HttpOnly_example.com\tFALSE\t/\tTRUE\t4102444800\t__Host-sid\ts1\n"
            ".example.com\tTRUE\t/v\tFALSE\t4102444800\tdom_tok\td1\n",
        )
        mozilla_jar = http.cookiejar.MozillaCookieJar(str(path))
        mozilla_jar.load(ignore_discard=True, ignore_expires=True)
        by_name = {c.name: c for c in mozilla_jar}
        self.assertEqual(by_name["__Host-sid"].domain, "example.com")
        self.assertFalse(by_name["__Host-sid"].domain_specified)
        self.assertFalse(by_name["__Host-sid"].domain_initial_dot)
        self.assertEqual(by_name["dom_tok"].domain, ".example.com")
        self.assertTrue(by_name["dom_tok"].domain_specified)
        self.assertTrue(by_name["dom_tok"].domain_initial_dot)

    def test_build_cookie_jar_skips_malformed_expiry_and_non_dicts(self):
        bad = [
            "not-a-dict",
            dict(SESSION, expirationDate="not-a-number"),
            dict(SESSION, expirationDate=True),
            dict(SESSION, expirationDate=math.nan),
            dict(SESSION, expirationDate=math.inf),
            dict(SESSION, expirationDate=None),
        ]
        jar = build_cookie_jar(bad)
        self.assertEqual([c.name for c in jar], ["tok"])
        self.assertIsNone(list(jar)[0].expires)
        self.assertTrue(list(jar)[0].discard)


if __name__ == "__main__":
    unittest.main()
