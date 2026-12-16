import http.cookiejar
import tempfile
import unittest
import urllib.request
from pathlib import Path

from bvd.cookiefile import build_cookie_jar, write_cookie_file

PERSISTENT = {"name": "sid", "value": "abc", "domain": ".bitfan.net", "path": "/", "secure": True,
              "httpOnly": True, "hostOnly": False, "expirationDate": 1798761600.5}
SESSION = {"name": "tok", "value": "x1", "domain": "bitfan.net", "path": "/live", "secure": False,
           "httpOnly": False, "hostOnly": True}


def _cookie_header(jar: http.cookiejar.CookieJar, url: str) -> str | None:
    req = urllib.request.Request(url)
    jar.add_cookie_header(req)
    return req.get_header("Cookie")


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


class BuildCookieJarTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_cookie_headers_match_netscape_yt_dlp_jar_across_scenarios(self):
        from yt_dlp.cookies import YoutubeDLCookieJar

        future_exp = 4102444800.9  # 2100-01-01
        past_exp = 946684800.0  # 2000-01-01 (expired)
        cookies = [
            # Subdomain + secure + httpOnly + future expiry
            {"name": "sid", "value": "sec1", "domain": ".bitfan.net", "path": "/", "secure": True,
             "httpOnly": True, "hostOnly": False, "expirationDate": future_exp},
            # Host-only + non-secure + path + session (missing expirationDate)
            {"name": "tok", "value": "host1", "domain": "bitfan.net", "path": "/live", "secure": False,
             "httpOnly": False, "hostOnly": True},
            # Explicit expirationDate == 0 (session cookie) + empty path defaults to /
            {"name": "zero", "value": "sess0", "domain": "bitfan.net", "path": "", "secure": False,
             "httpOnly": True, "hostOnly": False, "expirationDate": 0},
            # Expired cookie (must not be sent)
            {"name": "old", "value": "gone", "domain": ".bitfan.net", "path": "/", "secure": False,
             "httpOnly": False, "hostOnly": False, "expirationDate": past_exp},
            # Other site cookie (must not be sent to bitfan.net)
            {"name": "other", "value": "o1", "domain": ".other.example", "path": "/", "secure": False,
             "httpOnly": False, "hostOnly": False, "expirationDate": future_exp},
            # Malformed cookies (must be skipped identically)
            {"name": "bad\tname", "value": "v", "domain": ".bitfan.net", "path": "/"},
            {"name": "bad", "value": "v\n2", "domain": ".bitfan.net", "path": "/"},
            {"name": "bad", "value": "v", "domain": "   ", "path": "/"},
            {"name": "bad", "value": None, "domain": ".bitfan.net", "path": "/"},
            {"name": "bad", "value": "v", "domain": ".bitfan.net", "path": "/", "expirationDate": "not-a-num"},
        ]

        in_mem = build_cookie_jar(cookies)
        file_jar = YoutubeDLCookieJar(str(write_cookie_file(cookies, self.d)))
        file_jar.load()

        urls = (
            "https://bitfan.net/live/1",
            "http://bitfan.net/live/1",
            "https://cdn.bitfan.net/live/1",
            "http://cdn.bitfan.net/other",
            "https://other.example/watch",
            "https://unrelated.example/watch",
        )
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(_cookie_header(in_mem, url), _cookie_header(file_jar, url))

        # Spot-check expected semantics directly as well:
        self.assertIn("sid=sec1", _cookie_header(in_mem, "https://cdn.bitfan.net/live/1") or "")
        self.assertNotIn("tok=host1", _cookie_header(in_mem, "http://cdn.bitfan.net/other") or "")
        self.assertNotIn("sid=sec1", _cookie_header(in_mem, "http://bitfan.net/live/1") or "")
        self.assertIn("tok=host1", _cookie_header(in_mem, "http://bitfan.net/live/1") or "")
        self.assertIn("zero=sess0", _cookie_header(in_mem, "http://cdn.bitfan.net/other") or "")
        self.assertNotIn("old=gone", _cookie_header(in_mem, "https://bitfan.net/live/1") or "")
        self.assertIsNone(_cookie_header(in_mem, "https://unrelated.example/watch"))

    def test_httponly_metadata_and_session_flags(self):
        jar = build_cookie_jar([
            {"name": "h", "value": "1", "domain": ".example.com", "path": "/", "httpOnly": True, "expirationDate": 0},
            {"name": "p", "value": "2", "domain": "example.com", "hostOnly": True, "expirationDate": 4102444800},
        ])
        by_name = {c.name: c for c in jar}
        self.assertTrue(by_name["h"].has_nonstandard_attr("HttpOnly"))
        self.assertIsNone(by_name["h"].expires)
        self.assertTrue(by_name["h"].discard)
        self.assertEqual(by_name["h"].domain, ".example.com")
        self.assertTrue(by_name["h"].domain_initial_dot)

        self.assertFalse(by_name["p"].has_nonstandard_attr("HttpOnly"))
        self.assertEqual(by_name["p"].expires, 4102444800)
        self.assertFalse(by_name["p"].discard)
        self.assertEqual(by_name["p"].domain, "example.com")
        self.assertFalse(by_name["p"].domain_initial_dot)
        self.assertEqual(by_name["p"].path, "/")


if __name__ == "__main__":
    unittest.main()
