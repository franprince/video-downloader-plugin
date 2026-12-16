import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from bvd.env import cache_dir, clear_tools_cache, downloads_dir, find_tools


class EnvTest(unittest.TestCase):
    def setUp(self):
        clear_tools_cache()
        self.addCleanup(clear_tools_cache)

    def test_downloads_dir(self):
        done = subprocess.CompletedProcess([], 0, stdout="/home/fran/Descargas\n", stderr="")
        with mock.patch("bvd.env.subprocess.run", return_value=done):
            self.assertEqual(downloads_dir(), Path("/home/fran/Descargas"))

    def test_downloads_dir_fallback(self):
        with mock.patch("bvd.env.subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(downloads_dir(), Path.home() / "Downloads")

    def test_cache_dir(self):
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": "/c"}):
            self.assertEqual(cache_dir(), Path("/c/brave-video-downloader"))
        env = {k: v for k, v in os.environ.items() if k != "XDG_CACHE_HOME"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(cache_dir(), Path.home() / ".cache" / "brave-video-downloader")

    def test_find_tools_caches_successful_result_and_returns_copy(self):
        done = subprocess.CompletedProcess([], 0, stdout="2026.01.01\n", stderr="")
        with (
            mock.patch.dict(os.environ, {"PATH": "/usr/bin"}),
            mock.patch("bvd.env.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
            mock.patch("bvd.env.subprocess.run", return_value=done) as run_mock,
        ):
            first = find_tools()
            self.assertEqual(first, {"ytDlp": "2026.01.01", "ffmpeg": True, "node": True})
            first["ytDlp"] = "mutated"

            second = find_tools()
            self.assertEqual(second, {"ytDlp": "2026.01.01", "ffmpeg": True, "node": True})
            self.assertEqual(run_mock.call_count, 1)

    def test_find_tools_invalidates_on_path_change(self):
        done = subprocess.CompletedProcess([], 0, stdout="2026.01.01\n", stderr="")
        with (
            mock.patch("bvd.env.shutil.which", side_effect=lambda name: f"/bin/{name}"),
            mock.patch("bvd.env.subprocess.run", return_value=done) as run_mock,
        ):
            with mock.patch.dict(os.environ, {"PATH": "/bin1"}):
                self.assertEqual(find_tools()["ytDlp"], "2026.01.01")
            with mock.patch.dict(os.environ, {"PATH": "/bin2"}):
                self.assertEqual(find_tools()["ytDlp"], "2026.01.01")
            self.assertEqual(run_mock.call_count, 2)

    def test_find_tools_expires_after_ttl(self):
        done = subprocess.CompletedProcess([], 0, stdout="2026.01.01\n", stderr="")
        with (
            mock.patch.dict(os.environ, {"PATH": "/usr/bin"}),
            mock.patch("bvd.env.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
            mock.patch("bvd.env.subprocess.run", return_value=done) as run_mock,
            mock.patch("bvd.env.time.monotonic", side_effect=[100.0, 100.0, 130.0, 161.0, 161.0]),
        ):
            find_tools()
            find_tools()
            self.assertEqual(run_mock.call_count, 1)
            find_tools()
            self.assertEqual(run_mock.call_count, 2)

    def test_find_tools_does_not_cache_failed_ytdlp(self):
        ok = subprocess.CompletedProcess([], 0, stdout="2026.01.01\n", stderr="")
        empty = subprocess.CompletedProcess([], 0, stdout="\n", stderr="")
        with (
            mock.patch.dict(os.environ, {"PATH": "/usr/bin"}),
            mock.patch("bvd.env.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
            mock.patch(
                "bvd.env.subprocess.run",
                side_effect=[subprocess.TimeoutExpired(["yt-dlp", "--version"], 15), empty, ok],
            ) as run_mock,
        ):
            self.assertIsNone(find_tools()["ytDlp"])
            self.assertIsNone(find_tools()["ytDlp"])
            self.assertEqual(find_tools()["ytDlp"], "2026.01.01")
            self.assertEqual(find_tools()["ytDlp"], "2026.01.01")
            self.assertEqual(run_mock.call_count, 3)


if __name__ == "__main__":
    unittest.main()
