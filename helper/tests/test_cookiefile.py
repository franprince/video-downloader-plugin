import http.cookiejar
import tempfile
import unittest
from pathlib import Path

from bvd.cookiefile import write_cookie_file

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


if __name__ == "__main__":
    unittest.main()
