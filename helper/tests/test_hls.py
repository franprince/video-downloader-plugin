import unittest

from bvd.hls import fetch_text, hls_summary

MEDIA = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\na.ts\n#EXTINF:6.0,\nb.ts\n#EXTINF:6.0,\nc.ts\n#EXTINF:4.5,\nd.ts\n"


class HlsSummaryTest(unittest.TestCase):
    def test_master(self):
        self.assertEqual(hls_summary("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n720.m3u8\n"),
                         {"master": True, "live": False, "duration": None})

    def test_vod(self):
        self.assertEqual(hls_summary(MEDIA + "#EXT-X-ENDLIST\n"), {"master": False, "live": False, "duration": 22.5})

    def test_live(self):
        self.assertEqual(hls_summary(MEDIA), {"master": False, "live": True, "duration": 22.5})

    def test_vod_type_without_endlist(self):
        self.assertFalse(hls_summary("#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n" + MEDIA[8:])["live"])


class FetchTextTest(unittest.TestCase):
    def test_rejects_non_http_schemes(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x.m3u8", "data:text/plain,#EXTM3U"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                fetch_text(url, {}, None)


if __name__ == "__main__":
    unittest.main()
