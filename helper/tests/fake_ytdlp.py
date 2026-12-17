"""Test double for yt-dlp. Behaviour is chosen by FAKE_YTDLP_MODE."""

import itertools
import json
import os
import signal
import sys
import time
from pathlib import Path

INFO = {"title": "Clip", "extractor_key": "Youtube", "thumbnail": "https://i.ytimg.com/vi/x/maxres.jpg",
        "duration": 60, "formats": [{"format_id": "hls-720", "height": 720, "vcodec": "avc1",
                                     "protocol": "m3u8_native", "url": "https://c/720.m3u8"}]}
_META_KEYS = ("_type", "title", "thumbnail", "duration", "extractor_key", "extractor", "is_live", "live_status")
_FORMAT_KEYS = ("has_drm", "height", "vcodec", "protocol", "url")


def emit_probe(info, formats=None):
    meta = {k: info[k] for k in _META_KEYS if k in info}
    if formats is None and "formats" in info:
        formats = [{k: f[k] for k in _FORMAT_KEYS if k in f} for f in info["formats"]]
    print(f"BVD-PROBE {json.dumps(meta)} {json.dumps(formats)}")


def emit_playlist_probe(info):
    meta = {k: info[k] for k in _META_KEYS if k in info}
    print(f"BVD-PROBE-PLAYLIST {json.dumps(meta)}")


def paths(args):
    """(home dir, temp dir, final file) from yt-dlp's -P and -o arguments."""
    home = temp = output = None
    for flag, value in itertools.pairwise(args):
        if flag == "-P" and value.startswith("home:"):
            home = Path(value[5:])
        elif flag == "-P" and value.startswith("temp:"):
            temp = Path(value[5:])
        elif flag == "-o":
            output = value.replace("%(ext)s", "mp4").replace("%%", "%")
    temp.mkdir(parents=True, exist_ok=True)
    return home, temp, home / output


def progress(fid, status, done, total):
    p = {"status": status, "downloaded_bytes": done, "total_bytes": total, "speed": 1000.0, "eta": 1}
    print(f"BVD-PROGRESS {json.dumps(fid)} {json.dumps(p)}", flush=True)


def download(args):
    home, _, final = paths(args)
    print('BVD-PARTS "1+2" [{"format_id": "1", "filesize": 100, "filesize_approx": 100}, '
          '{"format_id": "2", "filesize": 50, "filesize_approx": 50}]', flush=True)
    for fid, total in (("1", 100), ("2", 50)):
        progress(fid, "downloading", total // 2, total)
        progress(fid, "downloading", total, total)
        progress(fid, "finished", total, total)
    final.write_bytes(b"video")
    print(f"BVD-DONE {json.dumps(str(final))}", flush=True)
    return 0


def main():
    args = sys.argv[1:]
    log = os.environ.get("FAKE_YTDLP_LOG")
    if log:
        with open(log, "a") as f:
            f.write(json.dumps(args) + "\n")
    mode = os.environ.get("FAKE_YTDLP_MODE", "probe-ok")

    if mode == "probe-ok":
        emit_probe(INFO)
    elif mode == "probe-playlist":
        emit_probe({"_type": "url", "title": "First entry", "extractor_key": "YoutubeTab"}, [])
        emit_playlist_probe({"_type": "playlist", "title": "My Playlist", "extractor_key": "YoutubeTab"})
    elif mode == "probe-empty-formats":
        emit_probe({k: v for k, v in INFO.items() if k != "formats"}, [])
    elif mode == "probe-null-formats":
        emit_probe({k: v for k, v in INFO.items() if k != "formats"}, None)
    elif mode == "probe-unreadable":
        print("not a valid probe line")
    elif mode == "probe-login":
        if "--cookies" not in args:
            sys.stderr.write("ERROR: [youtube] abc: Private video. Sign in if you've been granted access to this video\n")
            return 1
        emit_probe(INFO)
    elif mode == "probe-vimeo":
        if not args[-1].startswith("https://player.vimeo.com/"):
            sys.stderr.write("ERROR: [vimeo] 76979871: The web client only works when logged-in\n")
            return 1
        emit_probe(INFO)
    elif mode == "probe-drm":
        sys.stderr.write("ERROR: [generic] x: This video is DRM protected\n")
        return 1
    elif mode == "probe-slow-url":
        if "slow-probe" in args[-1]:
            time.sleep(float(os.environ.get("FAKE_YTDLP_SLEEP", "1.5")))
        emit_probe(INFO)
    elif mode == "hang":
        if os.environ.get("FAKE_YTDLP_PIDFILE"):
            Path(os.environ["FAKE_YTDLP_PIDFILE"]).write_text(str(os.getpid()))
        time.sleep(30)
    elif mode == "dl-ok":
        return download(args)
    elif mode == "dl-subs-fail":
        if "--embed-subs" in args:
            print("ERROR: Unable to download video subtitles for 'en': HTTP Error 429: Too Many Requests", flush=True)
            return 1
        return download(args)
    elif mode == "dl-fail":
        print("ERROR: [vimeo] 123: HTTP Error 403: Forbidden", flush=True)
        return 1
    elif mode == "dl-drm":
        print("ERROR: This format is DRM protected; Try selecting another format with --format or add "
              "--check-formats to automatically fallback to the next best format", flush=True)
        return 1
    elif mode == "dl-done-external":
        print('BVD-PARTS "1" []', flush=True)
        print(f"BVD-DONE {json.dumps(os.environ['FAKE_YTDLP_TARGET'])}", flush=True)
        return 0
    elif mode == "dl-done-symlink":
        _, _, final = paths(args)
        os.symlink(os.environ["FAKE_YTDLP_TARGET"], final)
        print('BVD-PARTS "1" []', flush=True)
        print(f"BVD-DONE {json.dumps(str(final))}", flush=True)
        return 0
    elif mode == "dl-done-stderr":
        _, _, final = paths(args)
        final.write_bytes(b"video")
        target = os.environ.get("FAKE_YTDLP_TARGET") or str(final)
        print('BVD-PARTS "1" []', flush=True)
        sys.stderr.write(f"BVD-DONE {json.dumps(target)}\n")
        sys.stderr.flush()
        return 0
    elif mode == "dl-stderr-fail":
        for i in range(2000):
            sys.stderr.write(f"ffmpeg warning line {i:04d} " + ("x" * 80) + "\n")
        sys.stderr.write("ERROR: [vimeo] 999: Stream failed on stderr\n")
        sys.stderr.flush()
        return 1
    elif mode == "dl-slow":
        if os.environ.get("FAKE_YTDLP_PIDFILE"):
            Path(os.environ["FAKE_YTDLP_PIDFILE"]).write_text(str(os.getpid()))
        _, temp, _ = paths(args)
        print('BVD-PARTS "1" []', flush=True)
        progress("1", "downloading", 10, 100)
        (temp / "x.part").write_bytes(b"partial")
        time.sleep(30)
    elif mode == "dl-slow-sigterm":
        if os.environ.get("FAKE_YTDLP_PIDFILE"):
            Path(os.environ["FAKE_YTDLP_PIDFILE"]).write_text(str(os.getpid()))
        sigterm_delay = float(os.environ.get("FAKE_YTDLP_SIGTERM_DELAY", "0.5"))

        class _GotSigterm(BaseException):
            pass

        got_sigterm = False

        def on_sigterm(_signum, _frame):
            if not got_sigterm:
                raise _GotSigterm()

        signal.signal(signal.SIGTERM, on_sigterm)
        try:
            _, temp, _ = paths(args)
            print('BVD-PARTS "1" []', flush=True)
            progress("1", "downloading", 10, 100)
            (temp / "x.part").write_bytes(b"partial")
            time.sleep(30)
        except _GotSigterm:
            got_sigterm = True
            time.sleep(sigterm_delay)
            return 143
    else:
        sys.stderr.write(f"fake_ytdlp: unknown mode {mode}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
