import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bvd.reveal import reveal, reveal_command


class RevealTest(unittest.TestCase):
    def test_reveal_command(self):
        path = Path("/home/fran/Descargas/it's ライブ.mp4")
        self.assertNotIn("'", path.as_uri())
        self.assertEqual(reveal_command(path), [
            "gdbus", "call", "--session", "--dest", "org.freedesktop.FileManager1",
            "--object-path", "/org/freedesktop/FileManager1", "--method", "org.freedesktop.FileManager1.ShowItems",
            "['" + path.as_uri() + "']", ""])

    def test_reveal_falls_back_to_xdg_open_when_parent_is_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "video.mp4"
            target.write_bytes(b"video")
            with (
                mock.patch("bvd.reveal.subprocess.run", side_effect=subprocess.CalledProcessError(1, "gdbus")),
                mock.patch("bvd.reveal.subprocess.Popen") as popen_mock,
            ):
                reveal(target)
            popen_mock.assert_called_once_with(
                ["xdg-open", str(target.parent)],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def test_reveal_does_not_invoke_xdg_open_when_parent_is_regular_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            canary = Path(tmp) / "canary.txt"
            canary.write_text("canary")
            bad_path = canary / "dummy"
            with (
                mock.patch("bvd.reveal.subprocess.run", side_effect=subprocess.CalledProcessError(1, "gdbus")),
                mock.patch("bvd.reveal.subprocess.Popen") as popen_mock,
            ):
                with self.assertRaises(ValueError) as ctx:
                    reveal(bad_path)
            self.assertEqual(str(ctx.exception), "Parent folder not found.")
            self.assertNotIn(str(canary), str(ctx.exception))
            self.assertNotIn("[Errno", str(ctx.exception))
            self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
            popen_mock.assert_not_called()

    def test_reveal_does_not_invoke_xdg_open_when_parent_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_path = Path(tmp) / "nonexistent" / "dummy.mp4"
            with (
                mock.patch("bvd.reveal.subprocess.run", side_effect=subprocess.CalledProcessError(1, "gdbus")),
                mock.patch("bvd.reveal.subprocess.Popen") as popen_mock,
            ):
                with self.assertRaises(ValueError) as ctx:
                    reveal(bad_path)
            self.assertEqual(str(ctx.exception), "Parent folder not found.")
            self.assertNotIn(str(bad_path.parent), str(ctx.exception))
            self.assertNotIn("[Errno", str(ctx.exception))
            self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
            popen_mock.assert_not_called()

    def test_reveal_maps_missing_xdg_open_to_plain_runtime_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "video.mp4"
            target.write_bytes(b"video")
            gdbus_err = FileNotFoundError(2, "No such file or directory", "gdbus")
            xdg_err = FileNotFoundError(2, "No such file or directory", "xdg-open")
            with (
                mock.patch("bvd.reveal.subprocess.run", side_effect=gdbus_err),
                mock.patch("bvd.reveal.subprocess.Popen", side_effect=xdg_err),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    reveal(target)
            self.assertEqual(str(ctx.exception), "Could not open file manager.")
            self.assertNotIn("[Errno", str(ctx.exception))
            self.assertNotIn("xdg-open", str(ctx.exception))
            self.assertNotIn(str(target.parent), str(ctx.exception))
            self.assertIs(ctx.exception.__cause__, xdg_err)


if __name__ == "__main__":
    unittest.main()
