import http.cookiejar
import math
import tempfile
import unittest
import urllib.request
from pathlib import Path

from bvd.cookiefile import build_cookie_jar, write_cookie_file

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

        urls = (
            "https://bitfan.net/live/stream.m3u8",
            "http://bitfan.net/live/stream.m3u8",
            "https://www.bitfan.net/live/stream.m3u8",
            "https://cdn.bitfan.net/live/stream.m3u8",
            "http://cdn.bitfan.net/other/stream.m3u8",
            "https://other.example/live/stream.m3u8",
            "https://unrelated.example/",
        )
        subdomain_live_urls = {
            "https://www.bitfan.net/live/stream.m3u8",
            "https://cdn.bitfan.net/live/stream.m3u8",
        }
        for url in urls:
            with self.subTest(url=url):
                mem_header = self._cookie_header(mem_jar, url)
                disk_header = self._cookie_header(disk_jar, url)
                if url in subdomain_live_urls:
                    # YoutubeDLCookieJar uses DomainLiberal and leaks parent hostOnly cookies
                    # to subdomains; build_cookie_jar enforces DomainStrictNonDomain.
                    self.assertNotIn("tok=host-sess", mem_header or "")
                    disk_without_leaked_tok = "; ".join(
                        part for part in (disk_header or "").split("; ")
                        if part and part != "tok=host-sess"
                    ) or None
                    self.assertEqual(mem_header, disk_without_leaked_tok)
                else:
                    self.assertEqual(mem_header, disk_header)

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

    def test_build_cookie_jar_enforces_host_only_isolation_on_subdomains(self):
        cookies = [
            {"name": "__Host-session", "value": "inert-canary", "domain": "example.com",
             "path": "/", "secure": True, "httpOnly": True, "hostOnly": True},
            {"name": "host_upper", "value": "upper-canary", "domain": "EXAMPLE.COM",
             "path": "/", "secure": True, "httpOnly": False, "hostOnly": True},
            {"name": "sub_ok", "value": "inert-domain", "domain": ".example.com",
             "path": "/", "secure": True, "httpOnly": False, "hostOnly": False},
            {"name": "sub_upper", "value": "upper-domain", "domain": ".EXAMPLE.COM",
             "path": "/", "secure": True, "httpOnly": False, "hostOnly": False},
        ]
        jar = build_cookie_jar(cookies)

        for parent_url in ("https://example.com/variant.m3u8", "https://EXAMPLE.COM/variant.m3u8"):
            with self.subTest(url=parent_url):
                header = self._cookie_header(jar, parent_url) or ""
                self.assertIn("__Host-session=inert-canary", header)
                self.assertIn("host_upper=upper-canary", header)
                self.assertIn("sub_ok=inert-domain", header)
                self.assertIn("sub_upper=upper-domain", header)

        for sub_url in ("https://sub.example.com/variant.m3u8", "https://untrusted.example.com/variant.m3u8"):
            with self.subTest(url=sub_url):
                header = self._cookie_header(jar, sub_url) or ""
                self.assertNotIn("__Host-session=inert-canary", header)
                self.assertNotIn("host_upper=upper-canary", header)
                self.assertIn("sub_ok=inert-domain", header)
                self.assertIn("sub_upper=upper-domain", header)

        host_only_jar = build_cookie_jar([cookies[0]])
        self.assertEqual(
            self._cookie_header(host_only_jar, "https://example.com/variant.m3u8"),
            "__Host-session=inert-canary",
        )
        self.assertIsNone(self._cookie_header(host_only_jar, "https://sub.example.com/variant.m3u8"))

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
