import tempfile
import unittest
from pathlib import Path

from bvd.filenames import sanitize_title, unique_path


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

    def test_unique_path_skips_dangling_symlink(self):
        (self.d / "Clip.mp4").symlink_to(self.d / "missing-target.mp4")
        self.assertEqual(unique_path(self.d, "Clip"), self.d / "Clip (1).mp4")

    def test_unique_path_skips_symlink_loop(self):
        (self.d / "Clip.mp4").symlink_to("Clip.mp4")
        (self.d / "Clip (1).mp4").symlink_to("Clip (2).mp4")
        (self.d / "Clip (2).mp4").symlink_to("Clip (1).mp4")
        self.assertEqual(unique_path(self.d, "Clip"), self.d / "Clip (3).mp4")

    def test_unique_path_skips_mixed_regular_and_symlinks(self):
        real_target = self.d / "other.mp4"
        real_target.write_bytes(b"real")
        (self.d / "Clip.mp4").write_bytes(b"regular")
        (self.d / "Clip (1).mp4").symlink_to(self.d / "does-not-exist.mp4")
        (self.d / "Clip (2).mp4").symlink_to("Clip (2).mp4")
        (self.d / "Clip (3).mp4").symlink_to(real_target)
        self.assertEqual(unique_path(self.d, "Clip"), self.d / "Clip (4).mp4")


if __name__ == "__main__":
    unittest.main()
