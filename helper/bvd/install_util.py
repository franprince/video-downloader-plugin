"""Build the native messaging host manifest for install.sh.

Usage: python3 -m bvd.install_util <extension/manifest.json> <absolute path to bvd_host.py>
"""

import base64
import hashlib
import json
import sys

HOST_NAME = "com.fran.video_downloader"


def extension_id(key_b64: str) -> str:
    """Chromium's extension ID: first 32 hex digits of sha256(public key), with 0-f mapped to a-p."""
    digest = hashlib.sha256(base64.b64decode(key_b64)).hexdigest()[:32]
    return "".join(chr(ord("a") + int(c, 16)) for c in digest)


def host_manifest(host_path: str, ext_id: str) -> dict:
    return {"name": HOST_NAME, "description": "Brave Video Downloader helper", "path": host_path,
            "type": "stdio", "allowed_origins": [f"chrome-extension://{ext_id}/"]}


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    with open(argv[1], encoding="utf-8") as f:
        ext_id = extension_id(json.load(f)["key"])
    print(json.dumps(host_manifest(argv[2], ext_id), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
