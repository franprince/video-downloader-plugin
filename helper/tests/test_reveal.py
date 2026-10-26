import unittest
from pathlib import Path

from bvd.reveal import reveal_command


class RevealTest(unittest.TestCase):
    def test_reveal_command(self):
        path = Path("/home/fran/Descargas/it's ライブ.mp4")
        self.assertNotIn("'", path.as_uri())
        self.assertEqual(reveal_command(path), [
            "gdbus", "call", "--session", "--dest", "org.freedesktop.FileManager1",
            "--object-path", "/org/freedesktop/FileManager1", "--method", "org.freedesktop.FileManager1.ShowItems",
            "['" + path.as_uri() + "']", ""])


if __name__ == "__main__":
    unittest.main()
