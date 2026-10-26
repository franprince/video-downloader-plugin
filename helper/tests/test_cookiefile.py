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
        bad = dict(SESSION, value="a\tb")
        self.assertNotIn("a\tb", write_cookie_file([bad], self.d).read_text())

    def test_yt_dlp_accepts_it(self):
        from yt_dlp.cookies import YoutubeDLCookieJar

        jar = YoutubeDLCookieJar(str(write_cookie_file([PERSISTENT, SESSION], self.d)))
        jar.load()
        self.assertEqual(sorted(c.name for c in jar), ["sid", "tok"])


if __name__ == "__main__":
    unittest.main()
