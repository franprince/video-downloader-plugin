import unittest

from bvd.probe import is_drm_error, needs_login, parse_probe, short_error

YT = {"title": "Clip", "extractor_key": "Youtube", "thumbnail": "https://i.ytimg.com/vi/x/maxres.jpg", "duration": 3725,
      "formats": [{"format_id": "315", "height": 2160, "vcodec": "vp9", "protocol": "https", "url": "u1"},
                  {"format_id": "299", "height": 1080, "vcodec": "avc1", "protocol": "https", "url": "u2"},
                  {"format_id": "137", "height": 1080, "vcodec": "avc1", "protocol": "https", "url": "u3"},
                  {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "protocol": "https", "url": "u4"}]}


class ParseProbeTest(unittest.TestCase):
    def test_site(self):
        self.assertEqual(parse_probe(YT, "site"), {
            "isPlaylist": False, "title": "Clip", "thumbnail": YT["thumbnail"], "duration": 3725,
            "extractor": "Youtube", "live": False, "drm": False, "heights": [2160, 1080],
            "childUrls": [], "useCookies": False})

    def test_playlist(self):
        self.assertTrue(parse_probe({"_type": "playlist", "title": "x"}, "site")["isPlaylist"])

    def test_all_drm(self):
        info = {"title": "x", "formats": [{"height": 1080, "vcodec": "avc1", "has_drm": True},
                                          {"height": 720, "vcodec": "avc1", "has_drm": True}]}
        p = parse_probe(info, "site")
        self.assertTrue(p["drm"])
        self.assertEqual(p["heights"], [])

    def test_mixed_drm(self):
        info = {"title": "x", "formats": [{"height": 1080, "vcodec": "avc1", "has_drm": True},
                                          {"height": 720, "vcodec": "avc1"}]}
        p = parse_probe(info, "site")
        self.assertFalse(p["drm"])
        self.assertEqual(p["heights"], [720])

    def test_live(self):
        self.assertTrue(parse_probe({"title": "x", "is_live": True}, "site")["live"])
        self.assertTrue(parse_probe({"title": "x", "live_status": "is_upcoming"}, "site")["live"])
        self.assertFalse(parse_probe({"title": "x", "live_status": "was_live"}, "site")["live"])

    def test_hls_children_and_stream_title(self):
        info = {"title": "master", "extractor_key": "Generic", "manifest_url": "https://c/master.m3u8",
                "formats": [{"format_id": "hls-720", "height": 720, "vcodec": "avc1", "protocol": "m3u8_native",
                             "url": "https://c/720.m3u8"}]}
        p = parse_probe(info, "stream", fallback_title="Fan club live 2026/10/01")
        self.assertEqual((p["childUrls"], p["title"]), (["https://c/720.m3u8"], "Fan club live 2026/10/01"))

    def test_thumbnail_scheme_allowlist(self):
        for valid in (
            "http://example.com/thumb.jpg",
            "https://i.ytimg.com/vi/x/maxres.jpg",
            "HTTPS://CDN.EXAMPLE.COM/poster.png",
        ):
            with self.subTest(valid=valid):
                summary = parse_probe({"title": "t", "thumbnail": valid, "formats": []}, kind="site")
                self.assertEqual(summary["thumbnail"], valid)

        for rejected in (
            "file:///tmp/canary-thumb.png",
            "javascript:void(0)",
            "data:image/png;base64,iVBORw0KGgo=",
            "chrome-extension://abcdefghijklmnop/icon.png",
            "http:///missing-host.png",
            "https://",
            "/relative/thumb.jpg",
            "",
            "   ",
            None,
            12345,
        ):
            with self.subTest(rejected=rejected):
                summary = parse_probe({"title": "t", "thumbnail": rejected, "formats": []}, kind="site")
                self.assertIsNone(summary["thumbnail"])

    def test_thumbnail_rejects_local_and_private_hosts(self):
        for valid in (
            "http://93.184.216.34/thumb.png",
            "https://[2606:2800:220:1:248:1893:25c8:1946]/thumb.png",
        ):
            with self.subTest(valid=valid):
                summary = parse_probe({"title": "t", "thumbnail": valid, "formats": []}, kind="site")
                self.assertEqual(summary["thumbnail"], valid)

        for rejected in (
            "http://127.0.0.1:8080/thumb-canary.png",
            "http://localhost:8080/thumb-canary.png",
            "http://sub.localhost/thumb-canary.png",
            "http://localhost./thumb-canary.png",
            "http://169.254.169.254/thumb-canary.png",
            "http://192.168.1.1/thumb-canary.png",
            "http://10.0.0.1/thumb-canary.png",
            "http://172.16.0.1/thumb-canary.png",
            "http://100.64.0.1/thumb-canary.png",
            "http://0.0.0.0/thumb-canary.png",
            "http://[::1]:8080/thumb-canary.png",
            "http://[::]/thumb-canary.png",
            "http://[fe80::1]/thumb-canary.png",
            "http://[fc00::1]/thumb-canary.png",
            "http://[::ffff:127.0.0.1]/thumb-canary.png",
            "http://2130706433/thumb-canary.png",
        ):
            with self.subTest(rejected=rejected):
                summary = parse_probe({"title": "t", "thumbnail": rejected, "formats": []}, kind="site")
                self.assertIsNone(summary["thumbnail"])


class ErrorTextTest(unittest.TestCase):
    def test_needs_login(self):
        for s in ("ERROR: [youtube] abc: Private video. Sign in if you've been granted access to this video",
                  "ERROR: [youtube] abc: Sign in to confirm your age. This video may be inappropriate for some users.",
                  "ERROR: [youtube] abc: Join this channel to get access to members-only content like this video"):
            self.assertTrue(needs_login(s), s)
        for s in ("ERROR: [youtube] abc: Video unavailable", "ERROR: HTTP Error 404: Not Found"):
            self.assertFalse(needs_login(s), s)

    def test_drm_error(self):
        self.assertTrue(is_drm_error("ERROR: [generic] x: This video is DRM protected"))
        self.assertFalse(is_drm_error("ERROR: HTTP Error 403: Forbidden"))

    def test_short_error(self):
        self.assertEqual(short_error("[info] x\nERROR: [vimeo] 123: HTTP Error 403: Forbidden\n"),
                         "[vimeo] 123: HTTP Error 403: Forbidden")
        self.assertEqual(short_error(""), "yt-dlp failed")
        long = short_error("ERROR: " + "x" * 1000)
        self.assertEqual(len(long), 300)
        self.assertTrue(long.endswith("…"))


if __name__ == "__main__":
    unittest.main()
