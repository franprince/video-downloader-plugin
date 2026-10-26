import unittest

from bvd.hls import fetch_text, hls_summary

MEDIA = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\na.ts\n#EXTINF:6.0,\nb.ts\n#EXTINF:6.0,\nc.ts\n#EXTINF:4.5,\nd.ts\n"


class HlsSummaryTest(unittest.TestCase):
    def test_master(self):
        self.assertEqual(hls_summary("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n720.m3u8\n"),
                         {"master": True, "live": False, "duration": None, "drm": False})

    def test_vod(self):
        self.assertEqual(hls_summary(MEDIA + "#EXT-X-ENDLIST\n"), {"master": False, "live": False, "duration": 22.5, "drm": False})

    def test_live(self):
        self.assertEqual(hls_summary(MEDIA), {"master": False, "live": True, "duration": 22.5, "drm": False})

    def test_vod_type_without_endlist(self):
        self.assertFalse(hls_summary("#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n" + MEDIA[8:])["live"])

    def test_sample_aes_is_drm(self):
        key = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://drm",KEYFORMAT="com.apple.streamingkeydelivery"\n'
        self.assertTrue(hls_summary("#EXTM3U\n" + key + MEDIA[8:] + "#EXT-X-ENDLIST\n")["drm"])

    def test_widevine_keyformat_is_drm(self):
        key = '#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:x",KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"\n'
        self.assertTrue(hls_summary("#EXTM3U\n" + key + MEDIA[8:])["drm"])

    def test_aes128_is_not_drm(self):
        key = '#EXT-X-KEY:METHOD=AES-128,URI="https://k/key.bin"\n'
        self.assertFalse(hls_summary("#EXTM3U\n" + key + MEDIA[8:])["drm"])


class FetchTextTest(unittest.TestCase):
    def test_rejects_non_http_schemes(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x.m3u8", "data:text/plain,#EXTM3U"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                fetch_text(url, {}, None)


if __name__ == "__main__":
    unittest.main()
