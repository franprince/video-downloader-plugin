import json
import unittest
from pathlib import Path

from bvd.install_util import extension_id, host_manifest

REPO = Path(__file__).resolve().parents[2]
KEY = "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAtZdBocvi8ioWVa6reRZcWQb4fkuZLnxy6Jd1jlQQLzsYpLvv0Z+cXP7CoygIWGfrE5MV6utou5C1tPz313El62LXR3pwobElRwi4YAglHd7V0EVVtWJfDHk4XMOwrTx4gXqSIzFxQnK/6Q/ggflGnjbkSF2Omz2PqaD+xKlyAR285SxDu55Ll7IIOzYkvv7zk6n3o2c3A/UvV4j8AUDXvM/ethtwQ4jA5oOHYXjpnKOZ600O7AWGnVirlLrAizBmbD+XltJ7kR13Ayo9l+s/rvrnUXfSTerjccxnjUaBv77cAmiXoaTsfWCVU4I4ER6e5g9xONiWvhrsvXkSDWUCDwIDAQAB"
EXT_ID = "ighfmliadocnhmlklegpoghakpacgfnf"


class InstallUtilTest(unittest.TestCase):
    def test_extension_id(self):
        self.assertEqual(extension_id(KEY), EXT_ID)

    def test_manifest_key_matches(self):
        manifest = json.loads((REPO / "extension" / "manifest.json").read_text())
        self.assertEqual(extension_id(manifest["key"]), EXT_ID)

    def test_host_manifest(self):
        self.assertEqual(host_manifest("/r/helper/bvd_host.py", EXT_ID), {
            "name": "com.fran.video_downloader", "description": "Brave Video Downloader helper",
            "path": "/r/helper/bvd_host.py", "type": "stdio",
            "allowed_origins": ["chrome-extension://ighfmliadocnhmlklegpoghakpacgfnf/"]})


if __name__ == "__main__":
    unittest.main()
