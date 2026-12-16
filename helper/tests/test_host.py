import json
import os
import signal
import time
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from bvd.framing import read_message, write_message

HELPER = Path(__file__).resolve().parent.parent
HOST = HELPER / "bvd_host.py"
FAKE = [sys.executable, str(HELPER / "tests" / "fake_ytdlp.py")]


class HostTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.dl = root / "Descargas"
        self.dl.mkdir()
        self.env = {**os.environ, "BVD_YTDLP_CMD": json.dumps(FAKE), "BVD_DOWNLOAD_DIR": str(self.dl),
                    "XDG_CACHE_HOME": str(root / "cache"), "FAKE_YTDLP_MODE": "dl-ok"}
        self.stderr = open(root / "stderr.log", "w+b")

    def tearDown(self):
        self.stderr.close()
        self._tmp.cleanup()

    def converse(self, requests, wait_event=None):
        """Send requests; keep stdin open until every reply (and wait_event) arrived; then read to EOF."""
        proc = subprocess.Popen([str(HOST)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=self.stderr, env=self.env)
        watchdog = threading.Timer(30, proc.kill)
        watchdog.start()
        try:
            for r in requests:
                write_message(proc.stdin, r)
            pending = {r["id"] for r in requests}
            frames = []
            while pending or (wait_event and not any(f.get("event") == wait_event for f in frames)):
                frame = read_message(proc.stdout)
                if frame is None:
                    break
                frames.append(frame)
                pending.discard(frame.get("id"))
            proc.stdin.close()
            while (frame := read_message(proc.stdout)) is not None:
                frames.append(frame)
            self.leftover = proc.stdout.read()
            self.exit_code = proc.wait(timeout=5)
            return frames
        finally:
            watchdog.cancel()
            proc.stdout.close()

    def reply(self, frames, request_id):
        return next(f for f in frames if f.get("id") == request_id)

    def test_hello(self):
        r = self.reply(self.converse([{"id": 1, "type": "hello"}]), 1)
        self.assertTrue(r["ok"])
        self.assertEqual(r["version"], 1)
        self.assertEqual(set(r) >= {"ytDlp", "ffmpeg", "node", "downloadDir"}, True)
        self.assertEqual(r["downloadDir"], str(self.dl))

    def test_match(self):
        frames = self.converse([{"id": 2, "type": "match", "url": "https://vimeo.com/76979871"}])
        self.assertEqual(self.reply(frames, 2), {"id": 2, "ok": True, "extractor": "Vimeo"})

    def test_unknown(self):
        frames = self.converse([{"id": 3, "type": "nope"}, {"id": 4}])
        self.assertEqual(self.reply(frames, 3), {"id": 3, "ok": False, "error": "unknown request type: nope"})
        self.assertEqual(self.reply(frames, 4), {"id": 4, "ok": False, "error": "unknown request type: None"})

    def test_download_events(self):
        frames = self.converse([{"id": 5, "type": "download", "downloadId": "d1", "url": "https://vimeo.com/1",
                                 "kind": "site", "streamKind": None, "extractor": "Vimeo", "referer": None,
                                 "headers": {}, "cookies": [], "useCookies": False, "title": "Clip",
                                 "height": None}], wait_event="done")
        self.assertEqual(self.reply(frames, 5), {"id": 5, "ok": True})
        done = next(f for f in frames if f.get("event") == "done")
        self.assertEqual(done, {"event": "done", "downloadId": "d1", "path": str(self.dl / "Clip.mp4")})

    def test_sigterm_stops_downloads_and_cleans_up(self):
        pidfile = Path(self._tmp.name) / "ytdlp.pid"
        self.env.update({"FAKE_YTDLP_MODE": "dl-slow", "FAKE_YTDLP_PIDFILE": str(pidfile)})
        proc = subprocess.Popen([str(HOST)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=self.stderr, env=self.env)
        try:
            write_message(proc.stdin, {"id": 1, "type": "download", "downloadId": "d1", "url": "https://93.184.216.34/1",
                                       "kind": "site", "headers": {}, "cookies": [], "useCookies": False,
                                       "title": "Clip", "height": None})
            while (frame := read_message(proc.stdout)) is not None and frame.get("event") != "progress":
                pass
            ytdlp_pid = int(pidfile.read_text())
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    os.kill(ytdlp_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                self.fail("yt-dlp still running after the helper got SIGTERM")
            work = Path(self.env["XDG_CACHE_HOME"]) / "brave-video-downloader" / "work"
            self.assertEqual(list(work.iterdir()) if work.exists() else [], [])
        finally:
            proc.kill()
            proc.stdin.close()
            proc.stdout.close()

    def test_stdout_is_only_frames(self):
        self.converse([{"id": 1, "type": "hello"}, {"id": 2, "type": "match", "url": "https://vimeo.com/1"},
                       {"id": 3, "type": "nope"}])
        self.assertEqual(self.leftover, b"")
        self.assertEqual(self.exit_code, 0)


if __name__ == "__main__":
    unittest.main()
