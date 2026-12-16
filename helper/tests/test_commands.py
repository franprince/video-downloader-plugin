import unittest
from pathlib import Path

from bvd.commands import DONE_PRINT, PARTS_PRINT, PROGRESS_TEMPLATE, build_download_cmd, build_probe_cmd
from bvd.ytdlp_plugins import PLUGIN_DIR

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

    def test_probe_and_download_load_the_same_compatibility_plugins(self):
        probe = build_probe_cmd(site(), None)
        download = build_download_cmd(site(), None, Path("/tmp/x"), False)
        for command in (probe, download):
            self.assertTrue(adjacent(command, "--plugin-dirs", str(PLUGIN_DIR)))


class DownloadCmdTest(unittest.TestCase):
    def cmd(self, req=None, subs=True):
        return build_download_cmd(req or site(), None, Path("/tmp/x"), subs)

    def test_output_never_contains_the_title(self):
        # yt-dlp expands $VARS and ~ in -o, and its temp names add long format ids; so the
        # title never goes to yt-dlp. Checked with yt-dlp's real filename logic.
        from yt_dlp import YoutubeDL

        cmd = build_download_cmd(site(title="$HOME ${USER} ~ 100%"), None, Path("/tmp/x"), True)
        outtmpl = cmd[cmd.index("-o") + 1]
        paths = dict(cmd[i + 1].split(":", 1) for i, a in enumerate(cmd) if a == "-P")
        with YoutubeDL({"outtmpl": outtmpl, "paths": paths, "quiet": True}) as ydl:
            name = ydl.prepare_filename({"id": "x", "ext": "mp4", "title": "$HOME"})
        self.assertEqual(name, "/tmp/x/video.mp4")

    def test_download_best(self):
        cmd = self.cmd()
        self.assertTrue(adjacent(cmd, "-S", "res,fps,vcodec:h264,acodec:aac"))
        self.assertTrue(adjacent(cmd, "-f", "bv*+ba/b"))
        self.assertTrue(adjacent(cmd, "--merge-output-format", "mp4"))
        self.assertTrue(adjacent(cmd, "--remux-video", "mp4"))
        self.assertTrue(adjacent(cmd, "-N", "8"))
        for flag in ("--no-overwrites", "--no-mtime", "--embed-metadata", "--no-simulate", "--newline"):
            self.assertIn(flag, cmd)
        self.assertTrue(adjacent(cmd, "-P", "home:/tmp/x"))
        self.assertTrue(adjacent(cmd, "-P", "temp:/tmp/x/parts"))
        self.assertTrue(adjacent(cmd, "-o", "video.%(ext)s"))
        self.assertTrue(adjacent(cmd, "--progress-template", PROGRESS_TEMPLATE))
        self.assertTrue(adjacent(cmd, "--print", PARTS_PRINT))
        self.assertTrue(adjacent(cmd, "--print", DONE_PRINT))
        self.assertEqual(cmd[-2:], ["--", URL])

    def test_download_height(self):
        self.assertTrue(adjacent(self.cmd(site(height=1080)), "-S", "res:1080,fps,vcodec:h264,acodec:aac"))

    def test_download_subs_toggle(self):
        on = self.cmd(subs=True)
        self.assertIn("--embed-subs", on)
        self.assertTrue(adjacent(on, "--sub-langs", "all,-live_chat,-danmaku"))
        self.assertNotIn("--write-auto-subs", on)
        off = self.cmd(subs=False)
        self.assertNotIn("--embed-subs", off)
        self.assertNotIn("--sub-langs", off)

    def test_bilibili_comments_are_not_embedded_as_subtitles(self):
        from yt_dlp import YoutubeDL, parse_options

        options = parse_options(self.cmd(subs=True)[1:]).ydl_opts
        subtitles = {
            "en": [{"ext": "srt", "url": "https://example.com/captions.srt"}],
            "danmaku": [{"ext": "xml", "url": "https://example.com/comments.xml"}],
        }
        with YoutubeDL(options) as ydl:
            selected = ydl.process_subtitles("bilibili", subtitles, {})
        self.assertEqual(set(selected), {"en"})


class ValidationTest(unittest.TestCase):
    def test_canonicalizes_allowlisted_headers_case_insensitively(self):
        req = site(headers={
            "referer": "https://bitfan.net/live/1",
            "ORIGIN": "https://bitfan.net",
            "user-agent": "CustomUA/1.0",
        })
        for cmd in (build_probe_cmd(req, None), build_download_cmd(req, None, Path("/tmp/x"), False)):
            self.assertTrue(adjacent(cmd, "--referer", "https://bitfan.net/live/1"))
            self.assertTrue(adjacent(cmd, "--add-headers", "Origin:https://bitfan.net"))
            self.assertTrue(adjacent(cmd, "--add-headers", "User-Agent:CustomUA/1.0"))

    def test_allows_none_or_empty_headers_and_referer(self):
        for req in (site(headers=None, referer=None), site(headers={}, referer=None)):
            cmd = build_probe_cmd(req, None)
            self.assertNotIn("--add-headers", cmd)
            self.assertNotIn("--referer", cmd)

    def test_rejects_disallowed_header_names(self):
        for bad_name in ("X-Injected", "Authorization", "Cookie", "Host", "X-Forwarded-For"):
            req = site(headers={bad_name: "val"})
            with self.subTest(header=bad_name):
                with self.assertRaises(ValueError):
                    build_probe_cmd(req, None)
                with self.assertRaises(ValueError):
                    build_download_cmd(req, None, Path("/tmp/x"), False)

    def test_rejects_control_chars_in_headers_and_referer(self):
        cases = (
            site(headers={"Origin": "https://example.com\r\nX-Extra: 1"}),
            site(headers={"Origin": "https://example.com\nX-Extra: 1"}),
            site(headers={"Origin": "https://example.com\rX-Extra: 1"}),
            site(headers={"User-Agent": "UA\x00evil"}),
            site(headers={"Referer": "https://example.com/page\r\nX-Ref: 1"}),
            site(headers={"Origin\r\n": "https://example.com"}),
            site(referer="https://example.com/page\r\nX-Ref: 1"),
            site(referer="https://example.com/page\nX-Ref: 1"),
            site(referer="https://example.com/page\x00"),
            # Malformed referer is still rejected even when headers supplies a valid Referer.
            site(headers={"Referer": "https://example.com/ok"}, referer="https://example.com/bad\r\n"),
        )
        for req in cases:
            with self.subTest(req=req):
                with self.assertRaises(ValueError):
                    build_probe_cmd(req, None)
                with self.assertRaises(ValueError):
                    build_download_cmd(req, None, Path("/tmp/x"), False)

    def test_rejects_non_string_or_non_mapping_headers_and_referer(self):
        cases = (
            site(headers=["Origin:https://example.com"]),
            site(headers="Origin:https://example.com"),
            site(headers={123: "https://example.com"}),
            site(headers={"Origin": 123}),
            site(headers={"Origin": None}),
            site(referer=123),
            site(referer=["https://example.com"]),
        )
        for req in cases:
            with self.subTest(req=req):
                with self.assertRaises(ValueError):
                    build_probe_cmd(req, None)
                with self.assertRaises(ValueError):
                    build_download_cmd(req, None, Path("/tmp/x"), False)

    def test_rejects_invalid_height_values(self):
        invalid_heights = (True, False, 0, -1, -1080, "1080", "1080,ext:webm", 1080.5, [1080], {"height": 1080})
        for bad_height in invalid_heights:
            with self.subTest(height=bad_height):
                with self.assertRaises(ValueError):
                    build_download_cmd(site(height=bad_height), None, Path("/tmp/x"), False)

    def test_accepts_positive_integer_and_none_height(self):
        cmd_none = build_download_cmd(site(height=None), None, Path("/tmp/x"), False)
        self.assertTrue(adjacent(cmd_none, "-S", "res,fps,vcodec:h264,acodec:aac"))
        cmd_pos = build_download_cmd(site(height=720), None, Path("/tmp/x"), False)
        self.assertTrue(adjacent(cmd_pos, "-S", "res:720,fps,vcodec:h264,acodec:aac"))


if __name__ == "__main__":
    unittest.main()
