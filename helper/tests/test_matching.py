import unittest

from bvd.matching import match_url

CASES = {"https://vimeo.com/76979871": "Vimeo", "https://player.vimeo.com/video/76979871": "Vimeo",
         "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "Youtube", "https://youtu.be/dQw4w9WgXcQ": "Youtube",
         "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123": "YoutubeTab",
         "https://www.youtube.com/": None, "https://vimeo.com/channels/staffpicks": None,
         "https://example.com/foo.m3u8": None, "https://bitfan.net/": None, "about:blank": None}


class MatchUrlTest(unittest.TestCase):
    def test_cases(self):
        for url, expected in CASES.items():
            with self.subTest(url=url):
                self.assertEqual(match_url(url), expected)


if __name__ == "__main__":
    unittest.main()
