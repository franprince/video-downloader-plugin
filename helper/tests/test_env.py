import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from bvd.env import cache_dir, downloads_dir


class EnvTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
