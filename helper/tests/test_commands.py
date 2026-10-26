import unittest
from pathlib import Path

from bvd.commands import DONE_PRINT, PARTS_PRINT, PROGRESS_TEMPLATE, build_download_cmd, build_probe_cmd

URL = "https://vimeo.com/76979871"


def site(**kw):
    return {"url": URL, "kind": "site", "streamKind": None, "extractor": "Vimeo", "referer": None,
            "headers": {}, "height": None, **kw}


def adjacent(cmd, a, b):
    return any(cmd[i] == a and cmd[i + 1] == b for i in range(len(cmd) - 1))


class ProbeCmdTest(unittest.TestCase):
    def test_probe_site_no_cookies(self):
        cmd = build_probe_cmd(site(), None)
        self.assertEqual(cmd[:4], ["yt-dlp", "--ignore-config", "--js-runtimes", "node"])
        self.assertIn("-J", cmd)
        self.assertIn("--flat-playlist", cmd)
        self.assertIn("--no-playlist", cmd)
        self.assertEqual(cmd[-2:], ["--", URL])
        self.assertNotIn("--cookies", cmd)
        self.assertNotIn("--force-generic-extractor", cmd)

    def test_probe_stream_headers(self):
        req = site(kind="stream", streamKind="hls", url="https://cdn/master.m3u8", headers={
            "Referer": "https://bitfan.net/live/1", "Origin": "https://bitfan.net", "User-Agent": "UA"})
        cmd = build_probe_cmd(req, None)
        self.assertTrue(adjacent(cmd, "--referer", "https://bitfan.net/live/1"))
        self.assertTrue(adjacent(cmd, "--add-headers", "Origin:https://bitfan.net"))
        self.assertTrue(adjacent(cmd, "--add-headers", "User-Agent:UA"))
        self.assertIn("--force-generic-extractor", cmd)

    def test_embed_referer(self):
        cmd = build_probe_cmd(site(referer="https://blog.example/post"), None)
        self.assertTrue(adjacent(cmd, "--referer", "https://blog.example/post"))

    def test_cookies(self):
        cmd = build_probe_cmd(site(), Path("/w/c.txt"))
        self.assertTrue(adjacent(cmd, "--cookies", "/w/c.txt"))

    def test_custom_ytdlp_cmd(self):
        self.assertEqual(build_probe_cmd(site(), None, ["python3", "fake.py"])[:3],
                         ["python3", "fake.py", "--ignore-config"])


class DownloadCmdTest(unittest.TestCase):
    def cmd(self, req=None, subs=True, stem="100% real"):
        return build_download_cmd(req or site(), None, Path("/dl"), Path("/tmp/x"), stem, subs)

    def test_download_best(self):
        cmd = self.cmd()
        self.assertTrue(adjacent(cmd, "-S", "res,fps,vcodec:h264,acodec:aac"))
        self.assertTrue(adjacent(cmd, "-f", "bv*+ba/b"))
        self.assertTrue(adjacent(cmd, "--merge-output-format", "mp4"))
        self.assertTrue(adjacent(cmd, "--remux-video", "mp4"))
        self.assertTrue(adjacent(cmd, "-N", "8"))
        for flag in ("--no-overwrites", "--no-mtime", "--embed-metadata", "--no-simulate", "--newline"):
            self.assertIn(flag, cmd)
        self.assertTrue(adjacent(cmd, "-P", "home:/dl"))
        self.assertTrue(adjacent(cmd, "-P", "temp:/tmp/x"))
        self.assertTrue(adjacent(cmd, "-o", "100%% real.%(ext)s"))
        self.assertTrue(adjacent(cmd, "--progress-template", PROGRESS_TEMPLATE))
        self.assertTrue(adjacent(cmd, "--print", PARTS_PRINT))
        self.assertTrue(adjacent(cmd, "--print", DONE_PRINT))
        self.assertEqual(cmd[-2:], ["--", URL])

    def test_download_height(self):
        self.assertTrue(adjacent(self.cmd(site(height=1080)), "-S", "res:1080,fps,vcodec:h264,acodec:aac"))

    def test_download_subs_toggle(self):
        on = self.cmd(subs=True)
        self.assertIn("--embed-subs", on)
        self.assertTrue(adjacent(on, "--sub-langs", "all,-live_chat"))
        self.assertNotIn("--write-auto-subs", on)
        off = self.cmd(subs=False)
        self.assertNotIn("--embed-subs", off)
        self.assertNotIn("--sub-langs", off)


if __name__ == "__main__":
    unittest.main()
