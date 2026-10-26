import tempfile
import unittest
from pathlib import Path

from bvd.filenames import escape_template, sanitize_title, unique_path


class SanitizeTitleTest(unittest.TestCase):
    def test_keeps_japanese(self):
        self.assertEqual(sanitize_title("【会員限定】ライブ配信 アーカイブ"), "【会員限定】ライブ配信 アーカイブ")

    def test_slash_and_controls(self):
        self.assertEqual(sanitize_title("AC/DC\tLive\n2026"), "AC-DC Live 2026")

    def test_empty_titles_fall_back(self):
        for t in (None, "", "   ", "...", "\x00"):
            with self.subTest(title=t):
                self.assertEqual(sanitize_title(t), "video")

    def test_strips_leading_dots_and_outer_space(self):
        self.assertEqual(sanitize_title("  .hidden clip. "), "hidden clip")

    def test_long_japanese_title_truncated_at_char_boundary(self):
        out = sanitize_title("あ" * 100)
        self.assertEqual(out, "あ" * 66)  # 198 bytes
        self.assertLessEqual(len(out.encode()), 200)

    def test_escape_template(self):
        self.assertEqual(escape_template("100% real"), "100%% real")


class UniquePathTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_unique_path_free(self):
        self.assertEqual(unique_path(self.d, "Clip"), self.d / "Clip.mp4")

    def test_unique_path_existing(self):
        (self.d / "Clip.mp4").write_bytes(b"")
        (self.d / "Clip (1).mp4").write_bytes(b"")
        self.assertEqual(unique_path(self.d, "Clip"), self.d / "Clip (2).mp4")

    def test_unique_path_reserved(self):
        self.assertEqual(unique_path(self.d, "Clip", reserved={self.d / "Clip.mp4"}), self.d / "Clip (1).mp4")


if __name__ == "__main__":
    unittest.main()
