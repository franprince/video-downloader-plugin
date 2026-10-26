"""Test double for yt-dlp. Behaviour is chosen by FAKE_YTDLP_MODE."""

import json
import os
import sys
import time

INFO = {"title": "Clip", "extractor_key": "Youtube", "thumbnail": "https://i.ytimg.com/vi/x/maxres.jpg",
        "duration": 60, "formats": [{"format_id": "hls-720", "height": 720, "vcodec": "avc1",
                                     "protocol": "m3u8_native", "url": "https://c/720.m3u8"}]}


def main():
    args = sys.argv[1:]
    log = os.environ.get("FAKE_YTDLP_LOG")
    if log:
        with open(log, "a") as f:
            f.write(json.dumps(args) + "\n")
    mode = os.environ.get("FAKE_YTDLP_MODE", "probe-ok")

    if mode == "probe-ok":
        print(json.dumps(INFO))
    elif mode == "probe-login":
        if "--cookies" not in args:
            sys.stderr.write("ERROR: [youtube] abc: Private video. Sign in if you've been granted access to this video\n")
            return 1
        print(json.dumps(INFO))
    elif mode == "probe-drm":
        sys.stderr.write("ERROR: [generic] x: This video is DRM protected\n")
        return 1
    elif mode == "hang":
        time.sleep(30)
    else:
        sys.stderr.write(f"fake_ytdlp: unknown mode {mode}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
