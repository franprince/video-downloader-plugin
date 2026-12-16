import json
import os
import queue
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from bvd.downloads import DownloadManager, sweep_stale_work_dirs

FAKE = [sys.executable, str(Path(__file__).with_name("fake_ytdlp.py"))]


def wait_for(q, event, timeout=10):
    """Events up to and including the first `event`."""
    seen, deadline = [], time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            e = q.get(timeout=max(0.01, deadline - time.monotonic()))
        except queue.Empty:
            break
        seen.append(e)
        if e["event"] == event:
            return seen
    raise AssertionError(f"no {event!r} event within {timeout}s; got {seen}")


class DownloadManagerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.dl = root / "Descargas"
        self.dl.mkdir()
        self.work = root / "work"
        self.log = root / "calls.log"
        self.events = queue.Queue()
        self.manager = DownloadManager(self.events.put, self.dl, self.work, FAKE)
        self.env = mock.patch.dict(os.environ, {"FAKE_YTDLP_LOG": str(self.log)})
        self.env.start()
        self.dns = mock.patch(
            "bvd.netguard.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        )
        self.dns.start()

    def tearDown(self):
        self.manager.cancel_all()
        self.dns.stop()
        self.env.stop()
        self._tmp.cleanup()

    def start(self, mode, download_id="d1", title="Clip"):
        os.environ["FAKE_YTDLP_MODE"] = mode
        self.manager.start({"downloadId": download_id, "url": "https://vimeo.com/1", "kind": "site",
                            "streamKind": None, "extractor": "Vimeo", "referer": None, "headers": {},
                            "cookies": [], "useCookies": False, "title": title, "height": None})

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_success(self):
        self.start("dl-ok")
        events = wait_for(self.events, "done")
        kinds = [e["event"] for e in events]
        self.assertIn("progress", kinds)
        self.assertLess(kinds.index("merging"), kinds.index("done"))
        self.assertTrue(all(e["downloadId"] == "d1" for e in events))
        self.assertEqual(events[-1]["path"], str(self.dl / "Clip.mp4"))
        self.assertTrue((self.dl / "Clip.mp4").exists())
        time.sleep(0.2)
        self.assertFalse((self.work / "d1").exists())

    def test_title_with_env_vars_and_long_japanese_text(self):
        title = "$HOME ${USER} " + "会員限定ライブ" * 20
        self.start("dl-ok", title=title)
        path = Path(wait_for(self.events, "done")[-1]["path"])
        self.assertEqual(path.parent, self.dl)
        self.assertTrue(path.name.startswith("$HOME ${USER} 会員限定"))
        self.assertLessEqual(len(path.name.encode()), 255)
        self.assertTrue(path.exists())

    def test_falls_back_to_copy_across_filesystems(self):
        import errno
        real_link = os.link
        calls = []

        def link(src, dst):
            calls.append(dst)
            if len(calls) == 1:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_link(src, dst)

        with mock.patch("bvd.downloads.os.link", side_effect=link):
            self.start("dl-ok")
            done = wait_for(self.events, "done")[-1]
        self.assertEqual(done["path"], str(self.dl / "Clip.mp4"))
        self.assertEqual((self.dl / "Clip.mp4").read_bytes(), b"video")
        self.assertEqual(sorted(p.name for p in self.dl.iterdir()), ["Clip.mp4"])

    def test_existing_file_not_overwritten(self):
        (self.dl / "Clip.mp4").write_bytes(b"old")
        self.start("dl-ok")
        self.assertEqual(wait_for(self.events, "done")[-1]["path"], str(self.dl / "Clip (1).mp4"))
        self.assertEqual((self.dl / "Clip.mp4").read_bytes(), b"old")

    def test_subtitle_failure_retries_without_subs(self):
        self.start("dl-subs-fail")
        wait_for(self.events, "done")
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertIn("--embed-subs", calls[0])
        self.assertNotIn("--embed-subs", calls[1])

    def test_failure_reports_error(self):
        self.start("dl-fail")
        self.assertEqual(wait_for(self.events, "error")[-1],
                         {"event": "error", "downloadId": "d1", "message": "[vimeo] 123: HTTP Error 403: Forbidden"})
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_drm_failure_message(self):
        self.start("dl-drm")
        self.assertEqual(wait_for(self.events, "error")[-1]["message"], "DRM-protected — can't be downloaded")

    def test_cancel_kills_and_cleans(self):
        self.start("dl-slow")
        wait_for(self.events, "progress")
        self.manager.cancel("d1")
        wait_for(self.events, "cancelled")
        time.sleep(0.2)
        self.assertFalse((self.work / "d1").exists())
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_cancel_all_terminates_in_parallel(self):
        with mock.patch.dict(os.environ, {"FAKE_YTDLP_TERM_DELAY": "0.4"}):
            for download_id in ("d1", "d2", "d3"):
                self.start("dl-slow-term", download_id=download_id)
            started: set[str] = set()
            deadline = time.monotonic() + 10
            while len(started) < 3 and time.monotonic() < deadline:
                event = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
                if event["event"] == "progress":
                    started.add(event["downloadId"])
            self.assertEqual(started, {"d1", "d2", "d3"})

            t0 = time.monotonic()
            self.manager.cancel_all()
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 0.9, f"cancel_all took {elapsed:.3f}s; expected parallel termination")
            cancelled: set[str] = set()
            deadline = time.monotonic() + 5
            while len(cancelled) < 3 and time.monotonic() < deadline:
                event = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
                if event["event"] == "cancelled":
                    cancelled.add(event["downloadId"])
            self.assertEqual(cancelled, {"d1", "d2", "d3"})

    def test_cancel_all_escalates_to_sigkill_within_one_grace_window(self):
        with mock.patch("bvd.downloads._KILL_GRACE_SECONDS", 0.3):
            for download_id in ("d1", "d2"):
                self.start("dl-ignore-term", download_id=download_id)
            started: set[str] = set()
            deadline = time.monotonic() + 10
            while len(started) < 2 and time.monotonic() < deadline:
                event = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
                if event["event"] == "progress":
                    started.add(event["downloadId"])
            self.assertEqual(started, {"d1", "d2"})

            t0 = time.monotonic()
            self.manager.cancel_all()
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 0.55, f"cancel_all SIGKILL took {elapsed:.3f}s; expected one grace window")
            cancelled: set[str] = set()
            deadline = time.monotonic() + 5
            while len(cancelled) < 2 and time.monotonic() < deadline:
                event = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
                if event["event"] == "cancelled":
                    cancelled.add(event["downloadId"])
            self.assertEqual(cancelled, {"d1", "d2"})
            time.sleep(0.2)
            self.assertFalse((self.work / "d1").exists())
            self.assertFalse((self.work / "d2").exists())

    def test_concurrent_same_title_get_distinct_names(self):
        self.start("dl-ok", "a")
        self.start("dl-ok", "b")
        paths = {wait_for(self.events, "done")[-1]["path"], wait_for(self.events, "done")[-1]["path"]}
        self.assertEqual(paths, {str(self.dl / "Clip.mp4"), str(self.dl / "Clip (1).mp4")})

    def test_rejects_non_public_url_without_spawning_ytdlp(self):
        os.environ["FAKE_YTDLP_MODE"] = "dl-ok"
        self.manager.start({"downloadId": "d-ssrf", "url": "http://127.0.0.1/secret.m3u8", "kind": "stream",
                            "streamKind": "hls", "extractor": None, "referer": None, "headers": {},
                            "cookies": [], "useCookies": False, "title": "Secret", "height": None})
        err = wait_for(self.events, "error")[-1]
        self.assertEqual(err["downloadId"], "d-ssrf")
        self.assertIn("non-public", err["message"])
        self.assertFalse(self.log.exists())


class SweepTest(unittest.TestCase):
    def test_sweep_keeps_only_live_helpers_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for name in ("999999999", str(os.getpid()), "0f1e2d3c-old-layout"):
                (base / name / "x").mkdir(parents=True)
            (base / "cookies-stray.txt").write_text("")
            sweep_stale_work_dirs(base)
            self.assertEqual(sorted(p.name for p in base.iterdir()), [str(os.getpid())])

    def test_sweep_missing_base_is_fine(self):
        sweep_stale_work_dirs(Path("/nonexistent/bvd-work"))


if __name__ == "__main__":
    unittest.main()
