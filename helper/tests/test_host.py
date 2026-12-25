import base64
import io
import json
import os
import signal
import time
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager, suppress
from pathlib import Path
from unittest import mock

from bvd.framing import MAX_OUTGOING, read_message, write_message
from bvd.host import Host
from bvd.thumbnail import MAX_THUMBNAIL_BYTES

HELPER = Path(__file__).resolve().parent.parent
HOST = HELPER / "bvd_host.py"
FAKE = [sys.executable, str(HELPER / "tests" / "fake_ytdlp.py")]


class _HostHandle:
    __slots__ = ("host", "thread", "c2h_out", "h2c_in", "h2c_out", "_stop")

    def __init__(self, host, thread, c2h_out, h2c_in, h2c_out, stop_fn):
        self.host = host
        self.thread = thread
        self.c2h_out = c2h_out
        self.h2c_in = h2c_in
        self.h2c_out = h2c_out
        self._stop = stop_fn

    def stop(self, timeout=None):
        self._stop(timeout)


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

    @contextmanager
    def _run_host(self, *, ytdlp_cmd=FAKE, out_stream=None, release_events=(), join_timeout=10):
        work_dir = Path(self._tmp.name) / "work"
        raw_fds: list[int] = []
        owned_streams: list[io.BufferedIOBase] = []
        c2h_in = c2h_out = h2c_in = h2c_out = None
        thread = None

        def _open_pipe():
            r_fd, w_fd = os.pipe()
            raw_fds.extend((r_fd, w_fd))
            r_stream = os.fdopen(r_fd, "rb")
            raw_fds.remove(r_fd)
            owned_streams.append(r_stream)
            w_stream = os.fdopen(w_fd, "wb")
            raw_fds.remove(w_fd)
            owned_streams.append(w_stream)
            return r_stream, w_stream

        def stop(timeout=None):
            if c2h_out is not None and not c2h_out.closed:
                c2h_out.close()
            if thread is not None:
                thread.join(timeout=join_timeout if timeout is None else timeout)
            if h2c_out is not None and not h2c_out.closed:
                h2c_out.close()

        try:
            c2h_in, c2h_out = _open_pipe()
            if out_stream is None:
                h2c_in, h2c_out = _open_pipe()
            host = Host(
                c2h_in,
                h2c_out if out_stream is None else out_stream,
                ytdlp_cmd=ytdlp_cmd,
                downloads_dir=self.dl,
                work_dir=work_dir,
            )
            host_thread = threading.Thread(target=host.run, daemon=True)
            host_thread.start()
            thread = host_thread
            yield _HostHandle(host, thread, c2h_out, h2c_in, h2c_out, stop)
        finally:
            for event in release_events:
                event.set()
            stop()
            for stream in owned_streams:
                if not stream.closed:
                    stream.close()
            for fd in raw_fds:
                with suppress(OSError):
                    os.close(fd)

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

    def test_probe_burst_backpressure(self):
        self.env.update({"FAKE_YTDLP_MODE": "probe-slow-url", "FAKE_YTDLP_SLEEP": "1.0"})
        proc = subprocess.Popen([str(HOST)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=self.stderr, env=self.env)
        try:
            # Wait until the host is up, so "rejected fast" measures queueing, not startup.
            write_message(proc.stdin, {"id": 99, "type": "hello"})
            while True:
                frame = read_message(proc.stdout)
                self.assertIsNotNone(frame)
                if frame.get("id") == 99:
                    break
            for i in range(12):
                write_message(proc.stdin, {
                    "id": 100 + i, "type": "probe",
                    "url": f"https://93.184.216.34/slow-probe-{i}.m3u8",
                    "kind": "stream", "streamKind": "file",
                })
            time.sleep(0.1)
            write_message(proc.stdin, {
                "id": 999, "type": "probe",
                "url": "https://93.184.216.34/legit-probe.mp4",
                "kind": "stream", "streamKind": "file",
            })
            replies = {}
            t_start = time.monotonic()
            rejected_fast = 0
            while len(replies) < 13:
                frame = read_message(proc.stdout)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame
                if not frame.get("ok") and frame.get("error") == "probe queue full" and time.monotonic() - t_start < 0.5:
                    rejected_fast += 1
            proc.stdin.close()
            proc.wait(timeout=5)
            # 8 accepted (4 workers + 4 queued); remaining 5 (4 from burst + legit while full) rejected immediately.
            rejected = [r for r in replies.values() if r.get("error") == "probe queue full"]
            self.assertEqual(len(rejected), 5)
            self.assertEqual(rejected_fast, 5)
            succeeded = [r for r in replies.values() if r.get("ok")]
            self.assertEqual(len(succeeded), 8)
        finally:
            proc.kill()
            proc.stdin.close()
            proc.stdout.close()

    def test_probe_deduplicates_in_flight_url(self):
        call_log = Path(self._tmp.name) / "dedup.log"
        self.env.update({
            "FAKE_YTDLP_MODE": "probe-slow-url",
            "FAKE_YTDLP_SLEEP": "0.4",
            "FAKE_YTDLP_LOG": str(call_log),
        })
        frames = self.converse([
            {"id": 1, "type": "probe", "url": "https://93.184.216.34/slow-probe-same.m3u8",
             "kind": "stream", "streamKind": "file"},
            {"id": 2, "type": "probe", "url": "https://93.184.216.34/slow-probe-same.m3u8",
             "kind": "stream", "streamKind": "file"},
        ])
        self.assertTrue(self.reply(frames, 1)["ok"])
        self.assertTrue(self.reply(frames, 2)["ok"])
        self.assertEqual(len(call_log.read_text().splitlines()), 1)

    def test_reveal_not_blocked_by_saturated_probes(self):
        bin_dir = Path(self._tmp.name) / "bin"
        bin_dir.mkdir()
        fake_gdbus = bin_dir / "gdbus"
        fake_gdbus.write_text("#!/bin/sh\nexit 0\n")
        fake_gdbus.chmod(0o755)
        self.env.update({
            "FAKE_YTDLP_MODE": "probe-slow-url",
            "FAKE_YTDLP_SLEEP": "1.5",
            "PATH": f"{bin_dir}:{self.env.get('PATH', '')}",
        })
        proc = subprocess.Popen([str(HOST)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=self.stderr, env=self.env)
        try:
            # Wait until the host is up, so the timing below measures queueing, not startup.
            write_message(proc.stdin, {"id": 199, "type": "hello"})
            while True:
                frame = read_message(proc.stdout)
                self.assertIsNotNone(frame)
                if frame.get("id") == 199:
                    break
            for i in range(6):
                write_message(proc.stdin, {
                    "id": 200 + i, "type": "probe",
                    "url": f"https://93.184.216.34/slow-probe-{i}.m3u8",
                    "kind": "stream", "streamKind": "file",
                })
            time.sleep(0.1)
            (self.dl / "video.mp4").write_bytes(b"video")
            t_start = time.monotonic()
            write_message(proc.stdin, {"id": 500, "type": "reveal", "path": str(self.dl / "video.mp4")})
            reveal_reply = None
            while reveal_reply is None:
                frame = read_message(proc.stdout)
                self.assertIsNotNone(frame)
                if frame.get("id") == 500:
                    reveal_reply = frame
            elapsed = time.monotonic() - t_start
            self.assertEqual(reveal_reply, {"id": 500, "ok": True})
            self.assertLess(elapsed, 0.5, f"reveal stalled for {elapsed:.2f}s behind probes")
            proc.stdin.close()
            proc.wait(timeout=5)
        finally:
            proc.kill()
            proc.stdin.close()
            proc.stdout.close()

    def test_cancel_probe_stops_running_subprocess(self):
        pidfile = Path(self._tmp.name) / "hang_probe.pid"
        self.env.update({"FAKE_YTDLP_MODE": "hang", "FAKE_YTDLP_PIDFILE": str(pidfile)})
        proc = subprocess.Popen([str(HOST)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=self.stderr, env=self.env)
        try:
            write_message(proc.stdin, {
                "id": 10, "type": "probe", "url": "https://93.184.216.34/hung.m3u8",
                "kind": "stream", "streamKind": "file",
            })
            deadline = time.monotonic() + 5
            while not pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(pidfile.exists(), "hung probe subprocess did not start")
            probe_pid = int(pidfile.read_text())

            t_cancel = time.monotonic()
            write_message(proc.stdin, {"id": 11, "type": "cancel_probe", "requestId": 10})
            frames = {}
            while len(frames) < 2:
                frame = read_message(proc.stdout)
                self.assertIsNotNone(frame)
                frames[frame["id"]] = frame
            self.assertLess(time.monotonic() - t_cancel, 1.0)
            self.assertEqual(frames[11], {"id": 11, "ok": True})
            self.assertFalse(frames[10]["ok"])
            self.assertTrue(frames[10].get("cancelled"))

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(probe_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail("probe yt-dlp subprocess still alive after cancel_probe")
            proc.stdin.close()
            proc.wait(timeout=5)
        finally:
            proc.kill()
            proc.stdin.close()
            proc.stdout.close()

    def test_reveal_not_starved_by_slow_probes(self):
        probe_line = (
            "BVD-PROBE "
            + json.dumps({"title": "Clip", "extractor_key": "Youtube"})
            + " "
            + json.dumps([{"height": 720, "vcodec": "avc1", "protocol": "https", "url": "https://c/720.mp4"}])
        )
        slow_ytdlp = [sys.executable, "-c", f"import time; time.sleep(0.4); print({probe_line!r})"]

        revealed: list[Path] = []
        with (
            mock.patch("bvd.host.reveal", side_effect=revealed.append),
            self._run_host(ytdlp_cmd=slow_ytdlp) as h,
        ):
            for i in range(1, 7):
                write_message(h.c2h_out, {"id": i, "type": "probe", "url": f"https://93.184.216.34/{i}",
                                          "kind": "site", "headers": {}, "cookies": []})
            reveal_path = self.dl / "Clip.mp4"
            reveal_path.write_bytes(b"video")
            reveal_sent = time.monotonic()
            write_message(h.c2h_out, {"id": 7, "type": "reveal", "path": str(reveal_path)})

            replies: dict[int, dict] = {}
            reveal_elapsed = None
            while len(replies) < 7:
                frame = read_message(h.h2c_in)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame
                if frame["id"] == 7:
                    reveal_elapsed = time.monotonic() - reveal_sent

            self.assertEqual(replies[7], {"id": 7, "ok": True})
            self.assertEqual(revealed, [reveal_path.resolve()])
            self.assertLess(reveal_elapsed, 0.2, f"reveal stalled for {reveal_elapsed:.3f}s behind slow probes")
            for i in range(1, 7):
                self.assertTrue(replies[i]["ok"], f"probe {i} failed: {replies[i]}")

    def test_match_does_not_block_hello_or_reveal(self):
        match_started = threading.Event()
        release_match = threading.Event()
        revealed: list[Path] = []

        def slow_match(_url: str) -> str | None:
            match_started.set()
            release_match.wait(timeout=2.0)
            return "Vimeo"

        with (
            mock.patch("bvd.matching.match_url", side_effect=slow_match),
            mock.patch("bvd.host.find_tools", return_value={"ytDlp": "1", "ffmpeg": "1", "node": "1"}),
            mock.patch("bvd.host.reveal", side_effect=revealed.append),
            self._run_host(release_events=(release_match,)) as h,
        ):
            write_message(h.c2h_out, {"id": 1, "type": "match", "url": "https://vimeo.com/76979871"})
            self.assertTrue(match_started.wait(timeout=2.0), "match handler did not start")

            reveal_path = self.dl / "Clip.mp4"
            reveal_path.write_bytes(b"video")
            t_start = time.monotonic()
            write_message(h.c2h_out, {"id": 2, "type": "hello"})
            write_message(h.c2h_out, {"id": 3, "type": "reveal", "path": str(reveal_path)})

            replies: dict[int, dict] = {}
            while 2 not in replies or 3 not in replies:
                frame = read_message(h.h2c_in)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame

            elapsed = time.monotonic() - t_start
            self.assertLess(elapsed, 0.3, f"hello/reveal stalled for {elapsed:.3f}s behind slow match")
            self.assertNotIn(1, replies, "match should still be blocked until released")
            self.assertTrue(replies[2]["ok"])
            self.assertEqual(replies[3], {"id": 3, "ok": True})
            self.assertEqual(revealed, [reveal_path.resolve()])

            release_match.set()
            frame = read_message(h.h2c_in)
            self.assertEqual(frame, {"id": 1, "ok": True, "extractor": "Vimeo"})

    def test_slow_hello_does_not_block_cancel_probe_or_reveal(self):
        hello_started = threading.Event()
        release_hello = threading.Event()
        revealed: list[Path] = []

        def slow_find_tools() -> dict:
            hello_started.set()
            release_hello.wait(timeout=2.0)
            return {"ytDlp": "2026.01.01", "ffmpeg": True, "node": True}

        with (
            mock.patch("bvd.host.find_tools", side_effect=slow_find_tools),
            mock.patch("bvd.host.reveal", side_effect=revealed.append),
            self._run_host(release_events=(release_hello,)) as h,
        ):
            write_message(h.c2h_out, {"id": 1, "type": "hello"})
            self.assertTrue(hello_started.wait(timeout=2.0), "hello handler did not start")

            reveal_path = self.dl / "Clip.mp4"
            reveal_path.write_bytes(b"video")
            t_start = time.monotonic()
            write_message(h.c2h_out, {"id": 2, "type": "cancel_probe", "requestId": 999})
            write_message(h.c2h_out, {"id": 3, "type": "reveal", "path": str(reveal_path)})

            replies: dict[int, dict] = {}
            while 2 not in replies or 3 not in replies:
                frame = read_message(h.h2c_in)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame

            elapsed = time.monotonic() - t_start
            self.assertLess(elapsed, 0.3, f"cancel_probe/reveal stalled for {elapsed:.3f}s behind slow hello")
            self.assertNotIn(1, replies, "hello should still be blocked until released")
            self.assertEqual(replies[2], {"id": 2, "ok": True})
            self.assertEqual(replies[3], {"id": 3, "ok": True})
            self.assertEqual(revealed, [reveal_path.resolve()])

            release_hello.set()
            frame = read_message(h.h2c_in)
            self.assertEqual(frame, {
                "id": 1,
                "ok": True,
                "version": 1,
                "ytDlp": "2026.01.01",
                "ffmpeg": True,
                "node": True,
                "downloadDir": str(self.dl),
            })

    def test_cancel_does_not_block_host_read_loop(self):
        self.env.update({"FAKE_YTDLP_MODE": "dl-slow-sigterm"})
        proc = subprocess.Popen([str(HOST)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=self.stderr, env=self.env)
        try:
            write_message(proc.stdin, {
                "id": 1, "type": "download", "downloadId": "d1", "url": "https://93.184.216.34/1",
                "kind": "site", "headers": {}, "cookies": [], "useCookies": False,
                "title": "Clip", "height": None,
            })
            while (frame := read_message(proc.stdout)) is not None and frame.get("event") not in ("progress", "error"):
                pass
            # Fail instead of hanging if the download errored before reporting progress.
            self.assertEqual((frame or {}).get("event"), "progress", frame)

            t_start = time.monotonic()
            write_message(proc.stdin, {"id": 2, "type": "cancel", "downloadId": "d1"})
            write_message(proc.stdin, {"id": 3, "type": "unknown_ping"})

            cancel_reply = ping_reply = cancelled_event = None
            cancel_elapsed = ping_elapsed = None
            while cancel_reply is None or ping_reply is None or cancelled_event is None:
                frame = read_message(proc.stdout)
                self.assertIsNotNone(frame)
                now = time.monotonic() - t_start
                if frame.get("id") == 2:
                    cancel_reply = frame
                    cancel_elapsed = now
                elif frame.get("id") == 3:
                    ping_reply = frame
                    ping_elapsed = now
                elif frame.get("event") == "cancelled":
                    cancelled_event = frame

            self.assertEqual(cancel_reply, {"id": 2, "ok": True})
            self.assertEqual(ping_reply, {"id": 3, "ok": False, "error": "unknown request type: unknown_ping"})
            self.assertEqual(cancelled_event, {"event": "cancelled", "downloadId": "d1"})
            self.assertLess(cancel_elapsed, 0.2, f"cancel reply stalled for {cancel_elapsed:.3f}s")
            self.assertLess(ping_elapsed, 0.2, f"ping after cancel stalled for {ping_elapsed:.3f}s")

            proc.stdin.close()
            proc.wait(timeout=5)
        finally:
            proc.kill()
            proc.stdin.close()
            proc.stdout.close()

    def test_shutdown_cancels_multiple_downloads_in_parallel(self):
        # Each fake download takes 1.5 s to exit on SIGTERM: serial cleanup would take >= 3 s,
        # which leaves a wide margin for a loaded machine when checking for parallel cleanup.
        self.env.update({"FAKE_YTDLP_MODE": "dl-slow-sigterm", "FAKE_YTDLP_SIGTERM_DELAY": "1.5"})
        proc = subprocess.Popen([str(HOST)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=self.stderr, env=self.env)
        try:
            for req_id, download_id in ((1, "d1"), (2, "d2")):
                write_message(proc.stdin, {
                    "id": req_id, "type": "download", "downloadId": download_id,
                    "url": "https://93.184.216.34/1", "kind": "site", "headers": {},
                    "cookies": [], "useCookies": False, "title": "Clip", "height": None,
                })
            seen_progress = set()
            while len(seen_progress) < 2:
                frame = read_message(proc.stdout)
                self.assertIsNotNone(frame)
                if frame.get("event") == "progress":
                    seen_progress.add(frame["downloadId"])

            t_shutdown = time.monotonic()
            proc.stdin.close()
            exit_code = proc.wait(timeout=5)
            elapsed = time.monotonic() - t_shutdown

            self.assertEqual(exit_code, 0)
            self.assertGreaterEqual(elapsed, 1.4)
            self.assertLess(elapsed, 2.5, f"2-download shutdown took {elapsed:.3f}s; expected parallel cleanup")
            work = Path(self.env["XDG_CACHE_HOME"]) / "brave-video-downloader" / "work"
            self.assertEqual(list(work.iterdir()) if work.exists() else [], [])
        finally:
            proc.kill()
            proc.stdin.close()
            proc.stdout.close()

    def test_reveal_allows_regular_file_including_symlinked_downloads_dir(self):
        root = Path(self._tmp.name)
        real_dl = root / "real_downloads"
        real_dl.mkdir()
        link_dl = root / "linked_downloads"
        link_dl.symlink_to(real_dl)
        video = real_dl / "Clip.mp4"
        video.write_bytes(b"video")

        bin_dir = root / "bin"
        bin_dir.mkdir()
        gdbus_log = root / "gdbus.log"
        fake_gdbus = bin_dir / "gdbus"
        fake_gdbus.write_text(f"#!/bin/sh\necho \"$@\" >> {gdbus_log}\nexit 0\n")
        fake_gdbus.chmod(0o755)
        self.env.update({
            "BVD_DOWNLOAD_DIR": str(link_dl),
            "PATH": f"{bin_dir}:{self.env.get('PATH', '')}",
        })

        frames = self.converse([{"id": 1, "type": "reveal", "path": str(link_dl / "Clip.mp4")}])
        self.assertEqual(self.reply(frames, 1), {"id": 1, "ok": True})
        self.assertIn(video.resolve().as_uri(), gdbus_log.read_text())

    def test_reveal_rejects_traversal_symlink_missing_and_non_regular_files(self):
        root = Path(self._tmp.name)
        outside_dir = root / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "canary.txt"
        outside_file.write_text("secret")

        escape_link = self.dl / "escape.mp4"
        escape_link.symlink_to(outside_file)

        subdir = self.dl / "subdir"
        subdir.mkdir()

        fifo_path = self.dl / "named_pipe"
        os.mkfifo(fifo_path)

        bin_dir = root / "bin"
        bin_dir.mkdir()
        invoked_log = root / "invoked.log"
        for tool, code in (("gdbus", 0), ("xdg-open", 0)):
            stub = bin_dir / tool
            stub.write_text(f"#!/bin/sh\necho {tool} \"$@\" >> {invoked_log}\nexit {code}\n")
            stub.chmod(0o755)
        self.env["PATH"] = f"{bin_dir}:{self.env.get('PATH', '')}"

        requests = [
            {"id": 1, "type": "reveal"},
            {"id": 2, "type": "reveal", "path": ""},
            {"id": 3, "type": "reveal", "path": "   "},
            {"id": 4, "type": "reveal", "path": 123},
            {"id": 5, "type": "reveal", "path": str(self.dl / ".." / "outside" / "canary.txt")},
            {"id": 6, "type": "reveal", "path": str(escape_link)},
            {"id": 7, "type": "reveal", "path": str(self.dl / "missing.mp4")},
            {"id": 8, "type": "reveal", "path": str(subdir)},
            {"id": 9, "type": "reveal", "path": str(self.dl)},
            {"id": 10, "type": "reveal", "path": str(fifo_path)},
        ]
        frames = self.converse(requests)
        for req in requests:
            reply = self.reply(frames, req["id"])
            self.assertFalse(reply["ok"], f"expected ok=False for {req}, got {reply}")
            self.assertTrue(reply.get("error"))
        self.assertFalse(invoked_log.exists(), "neither gdbus nor xdg-open should be invoked")

    def test_reveal_reproduction_frames_do_not_invoke_gdbus_or_xdg_open(self):
        root = Path(self._tmp.name)
        outside_dir = root / "outside"
        outside_dir.mkdir()
        outside_canary_file = outside_dir / "canary.txt"
        outside_canary_file.write_text("canary")

        bin_dir = root / "bin"
        bin_dir.mkdir()
        invoked_log = root / "invoked.log"

        # Test 1: traversal path outside downloads_dir (gdbus stub exits 0)
        (bin_dir / "gdbus").write_text(f"#!/bin/sh\necho gdbus \"$@\" >> {invoked_log}\nexit 0\n")
        (bin_dir / "gdbus").chmod(0o755)
        (bin_dir / "xdg-open").write_text(f"#!/bin/sh\necho xdg-open \"$@\" >> {invoked_log}\nexit 0\n")
        (bin_dir / "xdg-open").chmod(0o755)
        self.env["PATH"] = f"{bin_dir}:{self.env.get('PATH', '')}"

        frames1 = self.converse([
            {"id": 1, "type": "reveal", "path": str(self.dl / ".." / "outside" / "canary.txt")},
        ])
        self.assertFalse(self.reply(frames1, 1)["ok"])
        self.assertFalse(invoked_log.exists(), "gdbus should not be invoked for traversal path")

        # Test 2: path whose .parent is a regular file outside downloads_dir (gdbus stub exits 1)
        (bin_dir / "gdbus").write_text(f"#!/bin/sh\necho gdbus \"$@\" >> {invoked_log}\nexit 1\n")
        (bin_dir / "gdbus").chmod(0o755)
        frames2 = self.converse([
            {"id": 2, "type": "reveal", "path": f"{outside_canary_file}/dummy"},
        ])
        self.assertFalse(self.reply(frames2, 2)["ok"])
        self.assertFalse(invoked_log.exists(), "xdg-open should not be invoked when parent is a regular file")

    def test_reveal_maps_filesystem_and_launcher_errors_to_plain_messages(self):
        root = Path(self._tmp.name)
        regular_file = self.dl / "clip.mp4"
        regular_file.write_bytes(b"video")

        loop_a = self.dl / "loop_a"
        loop_b = self.dl / "loop_b"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)

        locked_dir = self.dl / "locked"
        locked_dir.mkdir()
        locked_file = locked_dir / "secret.mp4"
        locked_file.write_bytes(b"secret")

        empty_bin = root / "empty_bin"
        empty_bin.mkdir()
        self.env["PATH"] = str(empty_bin)

        try:
            requests = [
                {"id": 1, "type": "reveal", "path": str(self.dl / "deleted.mp4")},
                {"id": 2, "type": "reveal", "path": f"{regular_file}/dummy"},
                {"id": 3, "type": "reveal", "path": str(loop_a)},
                {"id": 4, "type": "reveal", "path": str(regular_file)},
            ]
            if os.geteuid() != 0:
                locked_dir.chmod(0o000)
                requests.append({"id": 5, "type": "reveal", "path": str(locked_file)})

            frames = self.converse(requests)

            expected = {
                1: "File not found. It may have been moved or deleted.",
                2: "Could not access the file.",
                3: "Could not access the file.",
                4: "Could not open file manager.",
            }
            if os.geteuid() != 0:
                expected[5] = "Permission denied accessing the file."

            for req_id, expected_msg in expected.items():
                reply = self.reply(frames, req_id)
                self.assertFalse(reply["ok"], f"expected ok=False for id={req_id}, got {reply}")
                self.assertEqual(reply["error"], expected_msg)
                self.assertNotIn("[Errno", reply["error"])
                self.assertNotIn(str(self.dl), reply["error"])
                self.assertNotIn("xdg-open", reply["error"])
        finally:
            locked_dir.chmod(0o755)

        self.stderr.flush()
        self.stderr.seek(0)
        stderr_text = self.stderr.read().decode("utf-8", errors="replace")
        self.assertIn("FileNotFoundError", stderr_text)
        self.assertIn("xdg-open", stderr_text)

    def test_shutdown_stops_downloads_and_probes_before_waiting_for_download_threads(self):
        # Brave may kill the helper ~2 s after closing the pipe: the bounded wait for a file being
        # placed must not delay stopping the probes' yt-dlp.
        work_dir = Path(self._tmp.name) / "work-order"
        work_dir.mkdir()
        host = Host(io.BytesIO(), io.BytesIO(), ytdlp_cmd=FAKE, downloads_dir=self.dl, work_dir=work_dir)
        order = []
        real_shutdown_probes = host._shutdown_probes
        with mock.patch.object(host._manager, "cancel_all", side_effect=lambda **kw: order.append(("cancel_all", kw))), \
             mock.patch.object(host._manager, "join_threads", side_effect=lambda: order.append(("join_threads", {}))), \
             mock.patch.object(host, "_shutdown_probes", side_effect=lambda: (order.append(("probes", {})), real_shutdown_probes())):
            self.assertEqual(host.run(), 0)
        self.assertEqual(order, [("cancel_all", {"join": False}), ("probes", {}), ("join_threads", {})])

    def test_reveal_maps_downloads_dir_and_permission_errors(self):
        root = Path(self._tmp.name)
        work_dir = root / "work"
        work_dir.mkdir()
        missing_dl = root / "missing_downloads"
        inp = io.BytesIO()
        out = io.BytesIO()
        host = Host(inp, out, ytdlp_cmd=FAKE, downloads_dir=missing_dl, work_dir=work_dir)
        try:
            with self.assertRaises(ValueError) as ctx:
                host._reveal({"path": str(missing_dl / "video.mp4")})
            self.assertEqual(str(ctx.exception), "Downloads folder not found.")
            self.assertIsInstance(ctx.exception.__cause__, FileNotFoundError)

            with mock.patch.object(Path, "resolve", side_effect=PermissionError(13, "Permission denied", str(self.dl))):
                with self.assertRaises(ValueError) as ctx:
                    host._reveal({"path": str(self.dl / "video.mp4")})
                self.assertEqual(str(ctx.exception), "Permission denied accessing the file.")
                self.assertIsInstance(ctx.exception.__cause__, PermissionError)

            with mock.patch.object(
                Path, "resolve",
                side_effect=[self.dl.resolve(), PermissionError(13, "Permission denied", str(self.dl / "video.mp4"))],
            ):
                with self.assertRaises(ValueError) as ctx:
                    host._reveal({"path": str(self.dl / "video.mp4")})
                self.assertEqual(str(ctx.exception), "Permission denied accessing the file.")
                self.assertIsInstance(ctx.exception.__cause__, PermissionError)

            with mock.patch.object(Path, "resolve", side_effect=OSError(5, "Input/output error", str(self.dl))):
                with self.assertRaises(ValueError) as ctx:
                    host._reveal({"path": str(self.dl / "video.mp4")})
                self.assertEqual(str(ctx.exception), "Could not access the file.")
                self.assertIsInstance(ctx.exception.__cause__, OSError)
        finally:
            host.run()

    def test_probe_and_download_receive_guarding_proxy_and_block_ssrf(self):
        import socket
        import urllib.parse

        inspector = Path(self._tmp.name) / "inspect_ytdlp.py"
        record_file = Path(self._tmp.name) / "inspected.jsonl"
        inspector.write_text(
            "import base64, json, os, socket, sys, urllib.parse\n"
            "args = sys.argv[1:]\n"
            "proxy_env = {k: os.environ.get(k) for k in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy', 'ALL_PROXY', 'all_proxy', 'NO_PROXY', 'no_proxy')}\n"
            "proxy = proxy_env.get('HTTPS_PROXY')\n"
            "statuses = {}\n"
            "if proxy:\n"
            "    p = urllib.parse.urlsplit(proxy)\n"
            "    auth = 'Basic ' + base64.b64encode(f'{p.username}:{p.password}'.encode()).decode()\n"
            "    for target in ('http://127.0.0.1:80/secret', 'http://169.254.169.254/latest/meta-data/'):\n"
            "        with socket.create_connection((p.hostname, p.port), timeout=5) as s:\n"
            "            s.sendall(f'GET {target} HTTP/1.1\\r\\nHost: t\\r\\nProxy-Authorization: {auth}\\r\\n\\r\\n'.encode())\n"
            "            statuses[target] = s.recv(64).splitlines()[0].decode('ascii', 'replace')\n"
            "with open(os.environ['BVD_INSPECT_LOG'], 'a') as f:\n"
            "    f.write(json.dumps({'args': args, 'proxy': proxy, 'env': proxy_env, 'statuses': statuses}) + '\\n')\n"
            "if '--skip-download' in args:\n"
            "    print('BVD-PROBE ' + json.dumps({'title': 'Stream', 'extractor_key': 'Generic'}) + ' []')\n"
            "else:\n"
            "    home = [args[i+1][5:] for i in range(len(args)-1) if args[i]=='-P' and args[i+1].startswith('home:')][0]\n"
            "    out = os.path.join(home, 'video.mp4')\n"
            "    with open(out, 'wb') as f: f.write(b'ok')\n"
            "    print('BVD-PARTS \"1\" []', flush=True)\n"
            "    print(f'BVD-DONE {json.dumps(out)}', flush=True)\n"
        )
        self.env.update({
            "BVD_YTDLP_CMD": json.dumps([sys.executable, str(inspector)]),
            "BVD_INSPECT_LOG": str(record_file),
            "NO_PROXY": "localhost,127.0.0.1",
            "no_proxy": "localhost,127.0.0.1",
        })
        frames = self.converse([
            {"id": 1, "type": "probe", "url": "http://93.184.216.34:80/stream.m3u8", "kind": "stream",
             "streamKind": "file", "headers": {}, "cookies": []},
            {"id": 2, "type": "download", "downloadId": "d-proxy", "url": "http://93.184.216.34:80/stream.m3u8",
             "kind": "stream", "streamKind": "file", "extractor": None, "referer": None, "headers": {},
             "cookies": [], "useCookies": False, "title": "Stream", "height": None},
        ], wait_event="done")
        self.assertTrue(self.reply(frames, 1)["ok"])
        self.assertTrue(self.reply(frames, 2)["ok"])

        records = [json.loads(line) for line in record_file.read_text().splitlines()]
        self.assertEqual(len(records), 2)
        proxy_urls = {r["proxy"] for r in records}
        self.assertEqual(len(proxy_urls), 1)
        proxy_url = next(iter(proxy_urls))
        self.assertIsNotNone(proxy_url)
        parsed = urllib.parse.urlsplit(proxy_url)
        self.assertEqual(parsed.scheme, "http")
        self.assertEqual(parsed.hostname, "127.0.0.1")
        self.assertTrue(parsed.password)

        for rec in records:
            self.assertIn("--ignore-config", rec["args"])
            self.assertNotIn("--proxy", rec["args"])
            self.assertFalse(any(parsed.password in arg or proxy_url in arg for arg in rec["args"]))
            self.assertEqual(rec["env"]["HTTP_PROXY"], proxy_url)
            self.assertEqual(rec["env"]["HTTPS_PROXY"], proxy_url)
            self.assertEqual(rec["env"]["http_proxy"], proxy_url)
            self.assertEqual(rec["env"]["https_proxy"], proxy_url)
            self.assertEqual(rec["env"]["ALL_PROXY"], proxy_url)
            self.assertEqual(rec["env"]["all_proxy"], proxy_url)
            self.assertEqual(rec["env"]["NO_PROXY"], "")
            self.assertEqual(rec["env"]["no_proxy"], "")
            self.assertTrue(rec["statuses"]["http://127.0.0.1:80/secret"].startswith("HTTP/1.1 403 "))
            self.assertTrue(rec["statuses"]["http://169.254.169.254/latest/meta-data/"].startswith("HTTP/1.1 403 "))

        # Proxy must be shut down after Host exits and credentials must not appear in stderr.
        self.stderr.seek(0)
        stderr_text = self.stderr.read().decode("utf-8", "replace")
        self.assertNotIn(parsed.password, stderr_text)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", parsed.port), timeout=1)

    def test_fetch_thumbnail_blocks_loopback_and_returns_data_url(self):
        # Subprocess round-trip: loopback URL is rejected before connecting.
        frames = self.converse([
            {"id": 1, "type": "fetch_thumbnail", "url": "http://127.0.0.1:8080/internal-canary"},
            {"id": 2, "type": "fetch_thumbnail", "url": "http://[::7f00:1]/canary.png"},
            {"id": 3, "type": "fetch_thumbnail", "url": "file:///etc/passwd"},
        ])
        for req_id in (1, 2, 3):
            reply = self.reply(frames, req_id)
            self.assertFalse(reply["ok"], f"expected ok=False for id={req_id}, got {reply}")
            self.assertTrue(reply.get("error"))

        # In-process Host test: valid fetch_thumbnail returns dataUrl and is not blocked by slow probes.
        sample_data_url = "data:image/png;base64,iVBORw0KGgo="
        with (
            mock.patch("bvd.host.fetch_thumbnail", return_value=sample_data_url) as mock_fetch,
            self._run_host() as h,
        ):
            write_message(h.c2h_out, {"id": 10, "type": "fetch_thumbnail", "url": "https://cdn.example/thumb.png"})
            reply = read_message(h.h2c_in)
            self.assertEqual(reply, {"id": 10, "ok": True, "dataUrl": sample_data_url})
            mock_fetch.assert_called_once_with("https://cdn.example/thumb.png")

    def test_shutdown_closes_thumbnail_pool_after_worker_pool(self):
        work_dir = Path(self._tmp.name) / "work_thumb_close"
        c2h_r, c2h_w = os.pipe()
        h2c_r, h2c_w = os.pipe()
        c2h_in = os.fdopen(c2h_r, "rb")
        c2h_out = os.fdopen(c2h_w, "wb")
        h2c_in = os.fdopen(h2c_r, "rb")
        h2c_out = os.fdopen(h2c_w, "wb")

        events: list[str] = []
        host = Host(c2h_in, h2c_out, ytdlp_cmd=FAKE, downloads_dir=self.dl, work_dir=work_dir)
        orig_shutdown_probes = host._shutdown_probes
        orig_shutdown = host._thumbnail_pool.shutdown

        def record_shutdown_probes():
            events.append("shutdown_probes")
            return orig_shutdown_probes()

        def record_close_hls_pool():
            events.append("close_hls_pool")

        def record_shutdown(*args, **kwargs):
            events.append("thumbnail_pool_shutdown")
            return orig_shutdown(*args, **kwargs)

        def record_close_pool():
            events.append("close_thumbnail_pool")

        try:
            with mock.patch.object(host, "_shutdown_probes", side_effect=record_shutdown_probes), \
                 mock.patch("bvd.host.close_hls_pool", side_effect=record_close_hls_pool), \
                 mock.patch.object(host._thumbnail_pool, "shutdown", side_effect=record_shutdown), \
                 mock.patch("bvd.host.close_thumbnail_pool", side_effect=record_close_pool):
                c2h_out.close()
                self.assertEqual(host.run(), 0)
        finally:
            c2h_in.close()
            h2c_in.close()
            h2c_out.close()

        self.assertEqual(
            events,
            ["shutdown_probes", "close_hls_pool", "thumbnail_pool_shutdown", "close_thumbnail_pool"],
        )

    @unittest.skipUnless(Path("/proc").is_dir(), "requires /proc filesystem")
    def test_probe_child_proc_cmdline_never_contains_proxy_credentials(self):
        pidfile = Path(self._tmp.name) / "probe_cmdline.pid"
        self.env.update({"FAKE_YTDLP_MODE": "hang", "FAKE_YTDLP_PIDFILE": str(pidfile)})
        proc = subprocess.Popen([str(HOST)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=self.stderr, env=self.env)
        try:
            write_message(proc.stdin, {
                "id": 1, "type": "probe", "url": "https://93.184.216.34/video",
                "kind": "site", "headers": {}, "cookies": [],
            })
            deadline = time.monotonic() + 5
            while (not pidfile.exists() or not pidfile.read_text().strip()) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(pidfile.exists(), "probe subprocess did not start")
            child_pid = int(pidfile.read_text().strip())

            raw_cmdline = Path(f"/proc/{child_pid}/cmdline").read_bytes()
            argv = [arg.decode("utf-8", errors="replace") for arg in raw_cmdline.split(b"\x00") if arg]
            self.assertIn("--ignore-config", argv)
            self.assertNotIn("--proxy", argv)
            self.assertFalse(any("://" in tok and "@" in tok and "127.0.0.1:" in tok for tok in argv))

            write_message(proc.stdin, {"id": 2, "type": "cancel_probe", "requestId": 1})
            proc.stdin.close()
            proc.wait(timeout=5)
        finally:
            proc.kill()
            proc.stdin.close()
            proc.stdout.close()
            proc.wait(timeout=5)

    def test_cancel_probe_not_blocked_by_backpressured_thumbnail_write(self):
        big_data_url = "data:image/png;base64," + base64.b64encode(b"A" * MAX_THUMBNAIL_BYTES).decode("ascii")
        thumb_returned = threading.Event()
        cancel_dispatched = threading.Event()
        cancel_dispatch_at = [0.0]

        def fake_fetch(_url):
            thumb_returned.set()
            return big_data_url

        orig_dispatch = Host._dispatch

        def wrapped_dispatch(host_self, msg):
            orig_dispatch(host_self, msg)
            if msg.get("id") == 2:
                cancel_dispatch_at[0] = time.monotonic()
                cancel_dispatched.set()

        raw_chunks: list[bytes] = []
        reader_started = threading.Event()

        with (
            mock.patch("bvd.host.fetch_thumbnail", side_effect=fake_fetch),
            mock.patch.object(Host, "_dispatch", wrapped_dispatch),
            self._run_host() as h,
        ):
            def slow_reader():
                reader_started.set()
                while True:
                    chunk = os.read(h.h2c_in.fileno(), 16384)
                    if not chunk:
                        break
                    raw_chunks.append(chunk)
                    time.sleep(0.01)

            reader_thread = threading.Thread(target=slow_reader, daemon=True)
            try:
                write_message(h.c2h_out, {"id": 1, "type": "fetch_thumbnail", "url": "https://cdn.example/big.png"})
                self.assertTrue(thumb_returned.wait(timeout=2.0), "thumbnail worker did not run")
                # Let the writer thread fill the pipe buffer before starting the throttled reader.
                time.sleep(0.05)
                reader_thread.start()
                self.assertTrue(reader_started.wait(timeout=2.0))

                t_send = time.monotonic()
                write_message(h.c2h_out, {"id": 2, "type": "cancel_probe", "requestId": 999})
                self.assertTrue(cancel_dispatched.wait(timeout=2.0), "cancel_probe did not dispatch")
                dispatch_elapsed = cancel_dispatch_at[0] - t_send
                self.assertLess(
                    dispatch_elapsed,
                    0.05,
                    f"cancel_probe dispatch stalled for {dispatch_elapsed:.3f}s behind backpressured thumbnail write",
                )
            finally:
                h.stop()
                if reader_thread.is_alive():
                    reader_thread.join(timeout=10)

        # Verify both frames were completely and accurately flushed before exit.
        stream = io.BytesIO(b"".join(raw_chunks))
        frames: dict[int, dict] = {}
        while (frame := read_message(stream)) is not None:
            frames[frame["id"]] = frame
        self.assertEqual(frames[1], {"id": 1, "ok": True, "dataUrl": big_data_url})
        self.assertEqual(frames[2], {"id": 2, "ok": True})

    def test_oversized_reply_sends_error_and_drops_oversized_event(self):
        with self._run_host(join_timeout=5) as h:
            h.host._send({"id": 1, "ok": True, "blob": "x" * MAX_OUTGOING})
            h.host._send({"event": "progress", "blob": "x" * MAX_OUTGOING})
            h.host._send({"id": 2, "ok": True})
            h.stop(timeout=5)

            frames = []
            while (frame := read_message(h.h2c_in)) is not None:
                frames.append(frame)
            self.assertEqual(frames, [
                {"id": 1, "ok": False, "error": "reply too large"},
                {"id": 2, "ok": True},
            ])

    def test_broken_stdout_stops_writer_and_drops_subsequent_frames(self):
        class _BrokenStream:
            def write(self, _data: bytes) -> int:
                raise BrokenPipeError("browser closed stdout")

            def flush(self) -> None:
                pass

        with self._run_host(out_stream=_BrokenStream(), join_timeout=5) as h:
            h.host._send({"id": 1, "ok": True})
            self.assertTrue(h.host._out_closed.wait(timeout=2.0), "writer did not mark output closed after OSError")
            h.host._writer_thread.join(timeout=2.0)
            self.assertFalse(h.host._writer_thread.is_alive())

            for i in range(10):
                h.host._send({"id": 100 + i, "ok": True})
            self.assertTrue(h.host._out_queue.empty(), "frames should be dropped once stdout is closed")

    def test_shutdown_does_not_hang_when_stdout_stalls(self):
        write_entered = threading.Event()
        release_write = threading.Event()

        class _StalledStream:
            def write(self, data: bytes) -> int:
                write_entered.set()
                release_write.wait(timeout=5.0)
                return len(data)

            def flush(self) -> None:
                pass

        with (
            mock.patch("bvd.host.WRITER_JOIN_TIMEOUT", 0.1),
            self._run_host(out_stream=_StalledStream(), release_events=(release_write,), join_timeout=5) as h,
        ):
            h.host._send({"id": 1, "ok": True})
            self.assertTrue(write_entered.wait(timeout=2.0))
            t_close = time.monotonic()
            h.stop(timeout=2.0)
            elapsed = time.monotonic() - t_close
            self.assertFalse(h.thread.is_alive(), "Host.run hung waiting on stalled stdout writer")
            self.assertLess(elapsed, 1.0)

    def test_shutdown_probes_does_not_hang_when_probe_worker_stalls(self):
        probe_entered = threading.Event()
        release_probe = threading.Event()

        def stalled_run_probe(*_args, **_kwargs):
            probe_entered.set()
            release_probe.wait(timeout=5.0)
            return {"ok": False, "error": "stalled", "drm": False}

        with (
            mock.patch("bvd.host.PROBE_JOIN_TIMEOUT", 0.1),
            mock.patch("bvd.host.run_probe", side_effect=stalled_run_probe),
            self._run_host(release_events=(release_probe,), join_timeout=5) as h,
        ):
            write_message(h.c2h_out, {"id": 1, "type": "probe", "url": "https://example.com/v", "kind": "site"})
            self.assertTrue(probe_entered.wait(timeout=2.0))
            t_close = time.monotonic()
            h.stop(timeout=2.0)
            elapsed = time.monotonic() - t_close
            self.assertFalse(h.thread.is_alive(), "Host.run hung waiting on stalled probe worker")
            self.assertLess(elapsed, 1.0)

    def test_probe_isolates_concurrent_requests_by_context_cookies_headers_and_incognito(self):
        barrier_lock = threading.Lock()
        seen_calls: list[dict] = []
        two_entered = threading.Event()
        release = threading.Event()

        def fake_run_probe(msg, *_args, **_kwargs):
            with barrier_lock:
                seen_calls.append(msg)
                if len(seen_calls) >= 2:
                    two_entered.set()
            release.wait(timeout=2.0)
            cookies = msg.get("cookies") or []
            cookie_val = cookies[0]["value"] if cookies else "none"
            hdr_val = (msg.get("headers") or {}).get("Origin", "none")
            return {
                "info": {
                    "title": f"store={msg.get('cookieStoreId')}|incog={msg.get('incognito')}|c={cookie_val}|h={hdr_val}|r={msg.get('referer')}",
                }
            }

        url = "https://93.184.216.34/shared-video.m3u8"
        cases = [
            # Different cookies for same URL.
            (
                {"id": 1, "type": "probe", "url": url, "kind": "site", "cookieStoreId": "0", "incognito": False,
                 "cookies": [{"name": "sid", "value": "normal-auth", "domain": "example.com", "path": "/"}], "headers": {}},
                {"id": 2, "type": "probe", "url": url, "kind": "site", "cookieStoreId": "0", "incognito": False,
                 "cookies": [], "headers": {}},
            ),
            # Different headers / referer for same URL.
            (
                {"id": 3, "type": "probe", "url": url, "kind": "stream", "streamKind": "hls", "cookieStoreId": "0",
                 "incognito": False, "headers": {"Origin": "https://a.example"}, "referer": "https://a.example/p"},
                {"id": 4, "type": "probe", "url": url, "kind": "stream", "streamKind": "hls", "cookieStoreId": "0",
                 "incognito": False, "headers": {"Origin": "https://b.example"}, "referer": "https://b.example/p"},
            ),
            # Different cookieStoreId for same URL.
            (
                {"id": 5, "type": "probe", "url": url, "kind": "site", "cookieStoreId": "0", "incognito": False,
                 "cookies": [], "headers": {}},
                {"id": 6, "type": "probe", "url": url, "kind": "site", "cookieStoreId": "1", "incognito": False,
                 "cookies": [], "headers": {}},
            ),
            # Normal vs incognito for same URL (identical cookies/headers).
            (
                {"id": 7, "type": "probe", "url": url, "kind": "site", "cookieStoreId": "0", "incognito": False,
                 "cookies": [], "headers": {}},
                {"id": 8, "type": "probe", "url": url, "kind": "site", "cookieStoreId": "1", "incognito": True,
                 "cookies": [], "headers": {}},
            ),
            # Two identical incognito probes must never coalesce.
            (
                {"id": 9, "type": "probe", "url": url, "kind": "site", "cookieStoreId": "1", "incognito": True,
                 "cookies": [], "headers": {}},
                {"id": 10, "type": "probe", "url": url, "kind": "site", "cookieStoreId": "1", "incognito": True,
                 "cookies": [], "headers": {}},
            ),
        ]

        for req_a, req_b in cases:
            seen_calls.clear()
            two_entered.clear()
            release.clear()
            with (
                mock.patch("bvd.host.run_probe", side_effect=fake_run_probe),
                self._run_host(release_events=(release,), join_timeout=5) as h,
            ):
                write_message(h.c2h_out, req_a)
                write_message(h.c2h_out, req_b)
                self.assertTrue(
                    two_entered.wait(timeout=2.0),
                    f"expected separate probes for {req_a['id']} and {req_b['id']}, only saw {len(seen_calls)}",
                )
                release.set()
                replies = {}
                while len(replies) < 2:
                    frame = read_message(h.h2c_in)
                    self.assertIsNotNone(frame)
                    replies[frame["id"]] = frame

                self.assertEqual(len(seen_calls), 2)
                self.assertTrue(replies[req_a["id"]]["ok"])
                self.assertTrue(replies[req_b["id"]]["ok"])
                if req_a["id"] != 9:
                    self.assertNotEqual(
                        replies[req_a["id"]]["info"]["title"],
                        replies[req_b["id"]]["info"]["title"],
                    )

    def test_probe_still_deduplicates_identical_normal_profile_requests(self):
        started = threading.Event()
        release = threading.Event()
        calls: list[dict] = []

        def fake_run_probe(msg, *_args, **_kwargs):
            calls.append(msg)
            started.set()
            release.wait(timeout=2.0)
            return {"info": {"title": "Shared Normal Video"}}

        url = "https://93.184.216.34/shared-normal.m3u8"
        req1 = {
            "id": 1, "type": "probe", "url": url, "kind": "stream", "streamKind": "hls",
            "extractor": None, "cookieStoreId": "0", "incognito": False, "referer": "https://example.com/",
            "headers": {"Origin": "https://example.com", "User-Agent": "Brave/1"},
            "cookies": [
                {"name": "a", "value": "1", "domain": "example.com", "path": "/"},
                {"name": "b", "value": "2", "domain": "example.com", "path": "/"},
            ],
        }
        # Same auth inputs with different header key casing and cookie ordering.
        req2 = {
            "id": 2, "type": "probe", "url": url, "kind": "stream", "streamKind": "hls",
            "extractor": None, "cookieStoreId": "0", "incognito": False, "referer": "https://example.com/",
            "headers": {"user-agent": "Brave/1", "origin": "https://example.com"},
            "cookies": [
                {"name": "b", "value": "2", "domain": "example.com", "path": "/"},
                {"name": "a", "value": "1", "domain": "example.com", "path": "/"},
            ],
        }

        with (
            mock.patch("bvd.host.run_probe", side_effect=fake_run_probe),
            self._run_host(release_events=(release,), join_timeout=5) as h,
        ):
            write_message(h.c2h_out, req1)
            self.assertTrue(started.wait(timeout=2.0))
            write_message(h.c2h_out, req2)
            time.sleep(0.1)
            release.set()

            replies = {}
            while len(replies) < 2:
                frame = read_message(h.h2c_in)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame

            self.assertEqual(len(calls), 1)
            self.assertEqual(replies[1]["info"]["title"], "Shared Normal Video")
            self.assertEqual(replies[2]["info"]["title"], "Shared Normal Video")

    def _wait_for_probe_waiter(self, host: Host, req_id: object, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with host._probe_cond:
                if req_id in host._jobs_by_id:
                    return
            time.sleep(0.01)
        self.fail(f"timed out waiting for probe request {req_id} to be registered")

    def test_probe_dedup_stamps_per_waiter_titles_on_hls_stream(self):
        started = threading.Event()
        release = threading.Event()
        hls_calls = 0

        def fake_probe_hls(*_args, **_kwargs):
            nonlocal hls_calls
            hls_calls += 1
            started.set()
            release.wait(timeout=2.0)
            return {
                "duration": 42,
                "live": False,
                "drm": False,
                "heights": [1080, 720],
                "childUrls": [],
            }

        url = "https://93.184.216.34/media/master-playlist.m3u8"
        base = {
            "type": "probe", "url": url, "kind": "stream", "streamKind": "hls",
            "extractor": None, "cookieStoreId": "0", "incognito": False,
            "referer": "https://example.com/", "headers": {}, "cookies": [],
        }

        with (
            mock.patch("bvd.probe.probe_hls", side_effect=fake_probe_hls),
            self._run_host(release_events=(release,), join_timeout=5) as h,
        ):
            write_message(h.c2h_out, {**base, "id": 1, "title": "Tab One Title"})
            self.assertTrue(started.wait(timeout=2.0))
            write_message(h.c2h_out, {**base, "id": 2, "title": "Tab Two Title"})
            self._wait_for_probe_waiter(h.host, 2)
            release.set()

            replies = {}
            while len(replies) < 2:
                frame = read_message(h.h2c_in)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame

            self.assertEqual(hls_calls, 1)
            self.assertTrue(replies[1]["ok"])
            self.assertTrue(replies[2]["ok"])
            self.assertEqual(replies[1]["info"]["title"], "Tab One Title")
            self.assertEqual(replies[2]["info"]["title"], "Tab Two Title")

    def test_probe_dedup_stamps_per_waiter_titles_on_ytdlp_stream(self):
        started = threading.Event()
        release = threading.Event()
        ytdlp_calls = 0

        def fake_ytdlp_json(*_args, **_kwargs):
            nonlocal ytdlp_calls
            ytdlp_calls += 1
            started.set()
            release.wait(timeout=2.0)
            return ({
                "title": "Generic Stream Fallback",
                "extractor_key": "Generic",
                "duration": 90,
                "formats": [{"height": 720, "vcodec": "avc1", "protocol": "https", "url": "https://93.184.216.34/v.mp4"}],
            }, "")

        url = "https://93.184.216.34/media/video.mp4"
        base = {
            "type": "probe", "url": url, "kind": "stream", "streamKind": "file",
            "extractor": None, "cookieStoreId": "0", "incognito": False,
            "referer": "https://example.com/", "headers": {}, "cookies": [],
        }

        with (
            mock.patch("bvd.probe._ytdlp_json", side_effect=fake_ytdlp_json),
            self._run_host(release_events=(release,), join_timeout=5) as h,
        ):
            write_message(h.c2h_out, {**base, "id": 1, "title": "First Tab Clip"})
            self.assertTrue(started.wait(timeout=2.0))
            write_message(h.c2h_out, {**base, "id": 2, "title": "Second Tab Clip"})
            self._wait_for_probe_waiter(h.host, 2)
            release.set()

            replies = {}
            while len(replies) < 2:
                frame = read_message(h.h2c_in)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame

            self.assertEqual(ytdlp_calls, 1)
            self.assertTrue(replies[1]["ok"])
            self.assertTrue(replies[2]["ok"])
            self.assertEqual(replies[1]["info"]["title"], "First Tab Clip")
            self.assertEqual(replies[2]["info"]["title"], "Second Tab Clip")

    def test_probe_dedup_titled_and_untitled_waiters_use_neutral_fallback(self):
        # HLS path: untitled and empty-title waiters receive URL stem, not first waiter's title.
        started = threading.Event()
        release = threading.Event()
        hls_calls = 0

        def fake_probe_hls(*_args, **_kwargs):
            nonlocal hls_calls
            hls_calls += 1
            started.set()
            release.wait(timeout=2.0)
            return {"duration": 10, "live": False, "drm": False, "heights": [720], "childUrls": []}

        hls_url = "https://93.184.216.34/streams/neutral-hls-stem.m3u8"
        hls_base = {
            "type": "probe", "url": hls_url, "kind": "stream", "streamKind": "hls",
            "extractor": None, "cookieStoreId": "0", "incognito": False,
            "referer": "https://example.com/", "headers": {}, "cookies": [],
        }

        with (
            mock.patch("bvd.probe.probe_hls", side_effect=fake_probe_hls),
            self._run_host(release_events=(release,), join_timeout=5) as h,
        ):
            write_message(h.c2h_out, {**hls_base, "id": 1, "title": "Private Tab Title"})
            self.assertTrue(started.wait(timeout=2.0))
            write_message(h.c2h_out, {**hls_base, "id": 2})
            write_message(h.c2h_out, {**hls_base, "id": 3, "title": ""})
            self._wait_for_probe_waiter(h.host, 2)
            self._wait_for_probe_waiter(h.host, 3)
            release.set()

            replies = {}
            while len(replies) < 3:
                frame = read_message(h.h2c_in)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame

            self.assertEqual(hls_calls, 1)
            self.assertEqual(replies[1]["info"]["title"], "Private Tab Title")
            self.assertEqual(replies[2]["info"]["title"], "neutral-hls-stem")
            self.assertEqual(replies[3]["info"]["title"], "neutral-hls-stem")

        # yt-dlp stream path: untitled waiter receives yt-dlp's neutral title, not first waiter's title.
        started.clear()
        release.clear()
        ytdlp_calls = 0

        def fake_ytdlp_json(*_args, **_kwargs):
            nonlocal ytdlp_calls
            ytdlp_calls += 1
            started.set()
            release.wait(timeout=2.0)
            return ({
                "title": "Neutral YtDlp Title",
                "extractor_key": "Generic",
                "duration": 15,
                "formats": [{"height": 480, "vcodec": "avc1", "protocol": "https", "url": "https://93.184.216.34/a.mp4"}],
            }, "")

        file_base = {
            "type": "probe", "url": "https://93.184.216.34/streams/a.mp4",
            "kind": "stream", "streamKind": "file", "extractor": None,
            "cookieStoreId": "0", "incognito": False,
            "referer": "https://example.com/", "headers": {}, "cookies": [],
        }

        with (
            mock.patch("bvd.probe._ytdlp_json", side_effect=fake_ytdlp_json),
            self._run_host(release_events=(release,), join_timeout=5) as h,
        ):
            write_message(h.c2h_out, {**file_base, "id": 10, "title": "First Waiter Title"})
            self.assertTrue(started.wait(timeout=2.0))
            write_message(h.c2h_out, {**file_base, "id": 11})
            self._wait_for_probe_waiter(h.host, 11)
            release.set()

            replies = {}
            while len(replies) < 2:
                frame = read_message(h.h2c_in)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame

            self.assertEqual(ytdlp_calls, 1)
            self.assertEqual(replies[10]["info"]["title"], "First Waiter Title")
            self.assertEqual(replies[11]["info"]["title"], "Neutral YtDlp Title")

    def test_probe_dedup_cancelling_first_waiter_preserves_remaining_waiter_titles(self):
        started = threading.Event()
        release = threading.Event()
        shared_info = {"title": "neutral-stem", "heights": [720]}
        calls: list[dict] = []

        def fake_run_probe(msg, *_args, **_kwargs):
            calls.append(msg)
            started.set()
            release.wait(timeout=2.0)
            return {"ok": True, "info": shared_info}

        url = "https://93.184.216.34/media/neutral-stem.m3u8"
        base = {
            "type": "probe", "url": url, "kind": "stream", "streamKind": "hls",
            "extractor": None, "cookieStoreId": "0", "incognito": False,
            "referer": "https://example.com/", "headers": {}, "cookies": [],
        }

        with (
            mock.patch("bvd.host.run_probe", side_effect=fake_run_probe),
            self._run_host(release_events=(release,), join_timeout=5) as h,
        ):
            write_message(h.c2h_out, {**base, "id": 1, "title": "Cancelled Tab Title"})
            self.assertTrue(started.wait(timeout=2.0))
            write_message(h.c2h_out, {**base, "id": 2, "title": "Remaining Tab Title"})
            write_message(h.c2h_out, {**base, "id": 3})
            self._wait_for_probe_waiter(h.host, 2)
            self._wait_for_probe_waiter(h.host, 3)

            write_message(h.c2h_out, {"id": 99, "type": "cancel_probe", "requestId": 1})
            replies = {}
            while 1 not in replies or 99 not in replies:
                frame = read_message(h.h2c_in)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame

            self.assertFalse(replies[1]["ok"])
            self.assertTrue(replies[1].get("cancelled"))
            self.assertTrue(replies[99]["ok"])

            release.set()
            while 2 not in replies or 3 not in replies:
                frame = read_message(h.h2c_in)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame

            self.assertEqual(len(calls), 1)
            self.assertNotIn("title", calls[0])
            self.assertTrue(replies[2]["ok"])
            self.assertTrue(replies[3]["ok"])
            self.assertEqual(replies[2]["info"]["title"], "Remaining Tab Title")
            self.assertEqual(replies[3]["info"]["title"], "neutral-stem")
            self.assertEqual(shared_info["title"], "neutral-stem")

    def test_probe_dedup_keeps_site_probe_titles_unchanged(self):
        started = threading.Event()
        release = threading.Event()
        ytdlp_calls = 0

        def fake_ytdlp_json(*_args, **_kwargs):
            nonlocal ytdlp_calls
            ytdlp_calls += 1
            started.set()
            release.wait(timeout=2.0)
            return ({
                "title": "Canonical Site Video Title",
                "extractor_key": "Youtube",
                "duration": 120,
                "formats": [{"height": 1080, "vcodec": "avc1", "protocol": "https", "url": "https://93.184.216.34/site.mp4"}],
            }, "")

        url = "https://93.184.216.34/watch?v=123"
        base = {
            "type": "probe", "url": url, "kind": "site", "extractor": "Youtube",
            "cookieStoreId": "0", "incognito": False,
            "referer": None, "headers": {}, "cookies": [],
        }

        with (
            mock.patch("bvd.probe._ytdlp_json", side_effect=fake_ytdlp_json),
            self._run_host(release_events=(release,), join_timeout=5) as h,
        ):
            write_message(h.c2h_out, {**base, "id": 1, "title": "Tab A Title"})
            self.assertTrue(started.wait(timeout=2.0))
            write_message(h.c2h_out, {**base, "id": 2, "title": "Tab B Title"})
            self._wait_for_probe_waiter(h.host, 2)
            release.set()

            replies = {}
            while len(replies) < 2:
                frame = read_message(h.h2c_in)
                self.assertIsNotNone(frame)
                replies[frame["id"]] = frame

            self.assertEqual(ytdlp_calls, 1)
            self.assertTrue(replies[1]["ok"])
            self.assertTrue(replies[2]["ok"])
            self.assertEqual(replies[1]["info"]["title"], "Canonical Site Video Title")
            self.assertEqual(replies[2]["info"]["title"], "Canonical Site Video Title")

    def test_repeated_sigterm_during_cleanup_completes_teardown(self):
        pidfile = Path(self._tmp.name) / "ytdlp_repeat_sigterm.pid"
        self.env.update({
            "FAKE_YTDLP_MODE": "dl-slow-sigterm",
            "FAKE_YTDLP_SIGTERM_DELAY": "0.8",
            "FAKE_YTDLP_PIDFILE": str(pidfile),
        })
        proc = subprocess.Popen([str(HOST)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=self.stderr, env=self.env)
        try:
            write_message(proc.stdin, {
                "id": 1, "type": "download", "downloadId": "d1",
                "url": "https://93.184.216.34/1", "kind": "site", "headers": {},
                "cookies": [], "useCookies": False, "title": "Clip", "height": None,
            })
            while (frame := read_message(proc.stdout)) is not None and frame.get("event") not in ("progress", "error"):
                pass
            self.assertEqual((frame or {}).get("event"), "progress", frame)
            ytdlp_pid = int(pidfile.read_text())

            # First SIGTERM unwinds Host.run() into finally -> cancel_all() (~0.8s).
            proc.send_signal(signal.SIGTERM)
            # Send repeated SIGTERMs while Host.run() is inside its finally block.
            time.sleep(0.15)
            proc.send_signal(signal.SIGTERM)
            time.sleep(0.15)
            proc.send_signal(signal.SIGTERM)

            exit_code = proc.wait(timeout=10)
            self.assertEqual(exit_code, 0)

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(ytdlp_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail("yt-dlp still running after repeated SIGTERM")

            work = Path(self.env["XDG_CACHE_HOME"]) / "brave-video-downloader" / "work"
            self.assertEqual(list(work.iterdir()) if work.exists() else [], [])
        finally:
            proc.kill()
            proc.stdin.close()
            proc.stdout.close()

    def test_sigterm_during_eof_cleanup_completes_teardown(self):
        pidfile = Path(self._tmp.name) / "ytdlp_eof_sigterm.pid"
        self.env.update({
            "FAKE_YTDLP_MODE": "dl-slow-sigterm",
            "FAKE_YTDLP_SIGTERM_DELAY": "0.8",
            "FAKE_YTDLP_PIDFILE": str(pidfile),
        })
        proc = subprocess.Popen([str(HOST)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=self.stderr, env=self.env)
        ytdlp_pid = None
        try:
            write_message(proc.stdin, {
                "id": 1, "type": "download", "downloadId": "d1",
                "url": "https://93.184.216.34/1", "kind": "site", "headers": {},
                "cookies": [{"name": "session", "value": "secret-token", "domain": ".example.com", "path": "/"}],
                "useCookies": True, "title": "Clip", "height": None,
            })
            while (frame := read_message(proc.stdout)) is not None and frame.get("event") not in ("progress", "error"):
                pass
            self.assertEqual((frame or {}).get("event"), "progress", frame)
            ytdlp_pid = int(pidfile.read_text())

            work = Path(self.env["XDG_CACHE_HOME"]) / "brave-video-downloader" / "work"
            self.assertTrue(list(work.rglob("cookies-*.txt")), "expected cookie file before shutdown")

            # Close stdin to enter Host.run()'s finally -> cancel_all() (~0.8s), then send SIGTERM.
            proc.stdin.close()
            time.sleep(0.15)
            proc.send_signal(signal.SIGTERM)

            exit_code = proc.wait(timeout=10)
            self.assertEqual(exit_code, 0)

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(ytdlp_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail("yt-dlp still running after EOF followed by SIGTERM")

            self.assertEqual(list(work.iterdir()) if work.exists() else [], [])
            self.assertEqual(list(work.rglob("cookies-*.txt")) if work.exists() else [], [])
        finally:
            if ytdlp_pid is not None:
                with suppress(ProcessLookupError):
                    os.kill(ytdlp_pid, signal.SIGKILL)
            proc.kill()
            proc.stdin.close()
            proc.stdout.close()


if __name__ == "__main__":
    unittest.main()


class ProbeDedupKeyTest(unittest.TestCase):
    def test_malformed_headers_do_not_raise(self):
        from bvd.host import _probe_dedup_key
        # Same header name in two cases with values that can't be sorted together.
        self.assertIsNone(_probe_dedup_key({"url": "https://x/v", "headers": {"X": "1", "x": ["2"]}}))
        self.assertIsNotNone(_probe_dedup_key({"url": "https://x/v", "headers": {"Referer": "https://x/"}}))
