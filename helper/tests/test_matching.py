import re
import unittest
from unittest import mock

from yt_dlp.extractor.common import InfoExtractor

from bvd import matching
from bvd.matching import match_url

CASES = {"https://vimeo.com/76979871": "Vimeo", "https://player.vimeo.com/video/76979871": "Vimeo",
         "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "Youtube", "https://youtu.be/dQw4w9WgXcQ": "Youtube",
         "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123": "YoutubeTab",
         "https://www.bilibili.com/video/BV1xx411c7mD/": "BiliBili",
         "https://www.bilibili.com/en/video/BV1xx411c7mD/": "BiliBili",
         "https://www.bilibili.com/es/video/BV1xx411c7mD/?p=2": "BiliBili",
         "https://www.bilibili.com/zh-Hans/video/BV1xx411c7mD/": "BiliBili",
         "https://www.youtube.com/": None, "https://vimeo.com/channels/staffpicks": None,
         "https://example.com/foo.m3u8": None, "https://bitfan.net/": None, "about:blank": None}


def _linear_match(url: str) -> str | None:
    if not url.startswith(("http://", "https://")):
        return None
    for extractor in matching._extractors():
        try:
            ok = extractor.suitable(url)
        except ValueError:
            continue
        if ok:
            if getattr(extractor, "_RETURN_TYPE", None) in ("video", "any") and extractor.working():
                return extractor.ie_key()
            return None
    return None


def _make_fake_extractor(key: str, valid_url, *, return_type: str = "video",
                         working: bool = True, counter: list[int] | None = None):
    patterns = (valid_url,) if isinstance(valid_url, str) else tuple(valid_url or ())
    compiled = tuple(re.compile(p) for p in patterns)

    class FakeIE:
        _VALID_URL = valid_url
        _RETURN_TYPE = return_type

        @classmethod
        def suitable(cls, url: str) -> bool:
            if counter is not None:
                counter[0] += 1
            return any(r.match(url) is not None for r in compiled)

        @classmethod
        def working(cls) -> bool:
            return working

        @classmethod
        def ie_key(cls) -> str:
            return key

    FakeIE.__name__ = f"{key}IE"
    return FakeIE


class MatchUrlTest(unittest.TestCase):
    def test_cases(self):
        for url, expected in CASES.items():
            with self.subTest(url=url):
                self.assertEqual(match_url(url), expected)

    def test_matches_linear_scan_across_edge_cases(self):
        urls = [
            "https://vimeo.com/76979871",
            "https://VIMEO.COM/76979871",
            "https://vimeo.com:443/76979871",
            "https://vimeo.com./76979871",
            "https://player.vimeo.com/video/76979871",
            "https://WWW.YOUTUBE.COM/watch?v=dQw4w9WgXcQ",
            "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123",
            "https://vimeo.com/channels/staffpicks",
            "https://sub.bandcamp.com/track/song",
            "https://www.bbc.co.uk/iplayer/episode/b006q2x0",
            "https://bsky.app/profile/handle.bsky.social/post/3abc",
            "https://[invalid/foo",
            "https:///no-host/path",
            "http://example.com:8080/video",
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(match_url(url), _linear_match(url))

    def test_synthetic_subdomains_ports_case_wildcards_and_priority(self):
        playlist_first = _make_fake_extractor(
            "ExamplePlaylist",
            r"https?://(?:[^/]+\.)?example\.test/playlist/\d+",
            return_type="playlist",
        )
        video_second = _make_fake_extractor(
            "ExampleVideo",
            r"https?://(?:www\.)?example\.test/(?:video|playlist)/\d+",
            return_type="video",
        )
        broken_ie = _make_fake_extractor(
            "BrokenSite",
            r"https?://(?:www\.)?broken\.test/\d+",
            return_type="video",
            working=False,
        )
        broken_fallback = _make_fake_extractor(
            "BrokenFallback",
            r"https?://.+/fallback/\d+",
            return_type="video",
        )
        port_ie = _make_fake_extractor(
            "PortSite",
            r"https?://(?:[a-z0-9-]+\.)?portsite\.test(?::\d+)?/v/\d+",
            return_type="video",
        )

        class CustomSuitableIE(InfoExtractor):
            _VALID_URL = r"https?://unrelated\.test/\d+"
            _RETURN_TYPE = "video"

            @classmethod
            def suitable(cls, url: str) -> bool:
                return "magic-custom-token" in url

            @classmethod
            def ie_key(cls) -> str:
                return "CustomSuitable"

        fake_extractors = [
            playlist_first,
            video_second,
            broken_ie,
            broken_fallback,
            port_ie,
            CustomSuitableIE,
        ]
        urls = [
            "https://example.test/playlist/1",            # playlist fallback suppresses video
            "https://example.test/video/1",               # indexed video matches
            "https://WWW.EXAMPLE.TEST/video/1",           # uppercase host (regex is case-sensitive -> None)
            "https://portsite.test:8443/v/9",             # port
            "https://sub.portsite.test/v/9",              # subdomain
            "https://portsite.test./v/9",                 # trailing dot
            "https://broken.test/123",                    # non-working suppresses later matches
            "https://any-host.invalid/fallback/7",        # wildcard fallback
            "https://other.test/magic-custom-token",      # custom InfoExtractor.suitable override
            "https://[invalid/fallback/7",                # malformed URL falls back safely
        ]
        with mock.patch.object(matching, "_extractors", return_value=fake_extractors):
            for url in urls:
                with self.subTest(url=url):
                    self.assertEqual(match_url(url), _linear_match(url))
            self.assertIsNone(match_url("https://example.test/playlist/1"))
            self.assertEqual(match_url("https://example.test/video/1"), "ExampleVideo")
            self.assertEqual(match_url("https://portsite.test:8443/v/9"), "PortSite")
            self.assertEqual(match_url("https://sub.portsite.test/v/9"), "PortSite")
            self.assertIsNone(match_url("https://broken.test/123"))
            self.assertEqual(match_url("https://any-host.invalid/fallback/7"), "BrokenFallback")
            self.assertEqual(match_url("https://other.test/magic-custom-token"), "CustomSuitable")
            self.assertEqual(match_url("https://[invalid/fallback/7"), "BrokenFallback")

    def test_rebuilds_index_when_extractors_change(self):
        first = [_make_fake_extractor("Alpha", r"https?://alpha\.test/\d+")]
        second = [_make_fake_extractor("Beta", r"https?://beta\.test/\d+")]

        with mock.patch.object(matching, "_extractors", return_value=first):
            self.assertEqual(match_url("https://alpha.test/1"), "Alpha")
            self.assertIsNone(match_url("https://beta.test/1"))

        with mock.patch.object(matching, "_extractors", return_value=second):
            self.assertIsNone(match_url("https://alpha.test/1"))
            self.assertEqual(match_url("https://beta.test/1"), "Beta")

    def test_unmatched_url_checks_bounded_candidates(self):
        checks = [0]
        extractors = [
            _make_fake_extractor(
                f"Site{i}",
                rf"https?://(?:www\.)?site{i}\.example\.test/video/\d+",
                counter=checks,
            )
            for i in range(500)
        ]

        with mock.patch.object(matching, "_extractors", return_value=extractors):
            self.assertIsNone(match_url("https://unmatched.other.test/watch/123"))
            self.assertEqual(checks[0], 0, "unmatched URL should not linearly scan domain-indexed extractors")

            checks[0] = 0
            self.assertEqual(match_url("https://www.site499.example.test/video/42"), "Site499")
            self.assertEqual(checks[0], 1, "matched URL should only check candidate extractors for its domain")


if __name__ == "__main__":
    unittest.main()
