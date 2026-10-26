import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bvd.probe import run_probe

FAKE = [sys.executable, str(Path(__file__).with_name("fake_ytdlp.py"))]
COOKIE = {"name": "sid", "value": "abc", "domain": ".example.com", "path": "/", "secure": True,
          "httpOnly": False, "hostOnly": False}
LIVE_PLAYLIST = "#EXTM3U\n#EXTINF:6.0,\na.ts\n"


def req(**kw):
    return {"url": "https://www.youtube.com/watch?v=abc", "kind": "site", "streamKind": None, "extractor": "Youtube",
            "referer": None, "headers": {}, "cookies": [COOKIE], "title": None, **kw}


class RunProbeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name) / "work"
        self.work.mkdir()
        self.log = Path(self._tmp.name) / "calls.log"

    def tearDown(self):
        self._tmp.cleanup()

    def run_probe(self, mode, request, **kw):
        with mock.patch.dict(os.environ, {"FAKE_YTDLP_MODE": mode, "FAKE_YTDLP_LOG": str(self.log)}):
            return run_probe(request, self.work, FAKE, **kw)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_youtube_tries_without_cookies_first(self):
        reply = self.run_probe("probe-login", req())
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["useCookies"])
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--cookies", calls[0])
        self.assertIn("--cookies", calls[1])

    def test_youtube_public_skips_cookies(self):
        reply = self.run_probe("probe-ok", req())
        self.assertFalse(reply["info"]["useCookies"])
        self.assertEqual(len(self.calls()), 1)
        self.assertNotIn("--cookies", self.calls()[0])

    def test_other_sites_use_cookies(self):
        reply = self.run_probe("probe-ok", req(extractor="Vimeo", url="https://vimeo.com/1"))
        self.assertTrue(reply["info"]["useCookies"])
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("--cookies", self.calls()[0])

    def test_cookie_file_deleted(self):
        self.run_probe("probe-login", req())
        self.run_probe("probe-ok", req(extractor="Vimeo"))
        self.assertEqual(list(self.work.glob("cookies-*")), [])

    def test_drm_error_flagged(self):
        self.assertEqual(self.run_probe("probe-drm", req(extractor="Vimeo")),
                         {"ok": False, "error": "[generic] x: This video is DRM protected", "drm": True})

    def test_probe_timeout(self):
        self.assertEqual(self.run_probe("hang", req(), timeout=1),
                         {"ok": False, "error": "Timed out while checking this video", "drm": False})

    def test_hls_live_detected(self):
        stream = req(kind="stream", streamKind="hls", extractor=None, url="https://c/master.m3u8", title="Tab")
        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            reply = self.run_probe("probe-ok", stream)
        self.assertTrue(reply["info"]["live"])
        self.assertEqual(reply["info"]["title"], "Tab")
        self.assertEqual(fetch.call_args.args[0], "https://c/720.m3u8")


if __name__ == "__main__":
    unittest.main()
