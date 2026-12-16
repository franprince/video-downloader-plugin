import json
import os
import queue
import signal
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

    def test_cancel_is_non_blocking_and_idempotent(self):
        self.start("dl-slow-sigterm")
        wait_for(self.events, "progress")
        with mock.patch("bvd.downloads.os.killpg", wraps=os.killpg) as killpg:
            t0 = time.monotonic()
            self.manager.cancel("d1")
            self.manager.cancel("d1")
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.2, f"cancel blocked for {elapsed:.3f}s")
        sigterm_calls = [c for c in killpg.call_args_list if c.args[1] == signal.SIGTERM]
        self.assertEqual(len(sigterm_calls), 1)
        wait_for(self.events, "cancelled")
        time.sleep(0.2)
        self.assertFalse((self.work / "d1").exists())
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_cancel_escalates_to_sigkill_after_grace_period(self):
        with mock.patch("bvd.downloads._KILL_GRACE_SECONDS", 0.2), \
             mock.patch.dict(os.environ, {"FAKE_YTDLP_SIGTERM_DELAY": "30"}), \
             mock.patch("bvd.downloads.os.killpg", wraps=os.killpg) as killpg:
            self.start("dl-slow-sigterm")
            wait_for(self.events, "progress")
            t0 = time.monotonic()
            self.manager.cancel("d1")
            self.assertLess(time.monotonic() - t0, 0.2)
            wait_for(self.events, "cancelled", timeout=5)
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0, f"SIGKILL escalation took {elapsed:.3f}s")
        signals_sent = [c.args[1] for c in killpg.call_args_list]
        self.assertIn(signal.SIGTERM, signals_sent)
        self.assertIn(signal.SIGKILL, signals_sent)

    def test_cancel_all_terminates_downloads_in_parallel(self):
        self.start("dl-slow-sigterm", "d1")
        self.start("dl-slow-sigterm", "d2")
        seen_progress = set()
        deadline = time.monotonic() + 10
        while len(seen_progress) < 2 and time.monotonic() < deadline:
            e = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
            if e["event"] == "progress":
                seen_progress.add(e["downloadId"])
        self.assertEqual(seen_progress, {"d1", "d2"})

        t0 = time.monotonic()
        self.manager.cancel_all()
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.4)
        self.assertLess(elapsed, 0.85, f"cancel_all took {elapsed:.3f}s; expected parallel shutdown")

        cancelled = set()
        deadline = time.monotonic() + 5
        while len(cancelled) < 2 and time.monotonic() < deadline:
            e = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
            if e["event"] == "cancelled":
                cancelled.add(e["downloadId"])
        self.assertEqual(cancelled, {"d1", "d2"})

    def test_cancel_all_waits_for_previously_cancelled_download(self):
        pidfile = Path(self._tmp.name) / "ytdlp.pid"
        with mock.patch.dict(os.environ, {"FAKE_YTDLP_PIDFILE": str(pidfile)}):
            self.start("dl-slow-sigterm")
            wait_for(self.events, "progress")
        ytdlp_pid = int(pidfile.read_text())
        self.manager.cancel("d1")
        self.manager.cancel_all()
        with self.assertRaises(ProcessLookupError):
            os.kill(ytdlp_pid, 0)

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

    def test_rejects_done_path_outside_temp_dir(self):
        canary = Path(self._tmp.name) / "canary.txt"
        canary.write_text("keep-me")
        with mock.patch.dict(os.environ, {"FAKE_YTDLP_TARGET": str(canary)}):
            self.start("dl-done-external", title="Canary")
            err = wait_for(self.events, "error")[-1]
        self.assertEqual(err["downloadId"], "d1")
        self.assertIn("outside", err["message"])
        self.assertTrue(canary.exists())
        self.assertEqual(canary.read_text(), "keep-me")
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_rejects_symlink_inside_temp_dir_pointing_outside(self):
        canary = Path(self._tmp.name) / "secret.txt"
        canary.write_text("secret-data")
        with mock.patch.dict(os.environ, {"FAKE_YTDLP_TARGET": str(canary)}):
            self.start("dl-done-symlink", title="SymlinkProbe")
            err = wait_for(self.events, "error")[-1]
        self.assertEqual(err["downloadId"], "d1")
        self.assertIn("symlink", err["message"])
        self.assertTrue(canary.exists())
        self.assertEqual(canary.read_text(), "secret-data")
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_ignores_done_line_written_to_stderr(self):
        self.start("dl-done-stderr", title="StderrProbe")
        err = wait_for(self.events, "error")[-1]
        self.assertEqual(err["downloadId"], "d1")
        self.assertEqual(err["message"], "yt-dlp finished without producing a file")
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_ignores_external_done_line_written_to_stderr_and_preserves_file(self):
        canary = Path(self._tmp.name) / "stderr_canary.txt"
        canary.write_text("untouched")
        with mock.patch.dict(os.environ, {"FAKE_YTDLP_TARGET": str(canary)}):
            self.start("dl-done-stderr", title="StderrExternal")
            err = wait_for(self.events, "error")[-1]
        self.assertEqual(err["downloadId"], "d1")
        self.assertTrue(canary.exists())
        self.assertEqual(canary.read_text(), "untouched")
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_large_stderr_output_reports_error_without_deadlock(self):
        self.start("dl-stderr-fail", title="LargeStderr")
        err = wait_for(self.events, "error")[-1]
        self.assertEqual(err["downloadId"], "d1")
        self.assertEqual(err["message"], "[vimeo] 999: Stream failed on stderr")
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_succeeds_when_work_dir_parent_is_symlink(self):
        real_work = Path(self._tmp.name) / "real_work"
        real_work.mkdir()
        link_work = Path(self._tmp.name) / "link_work"
        os.symlink(real_work, link_work)
        manager = DownloadManager(self.events.put, self.dl, link_work, FAKE)
        try:
            os.environ["FAKE_YTDLP_MODE"] = "dl-ok"
            manager.start({"downloadId": "d-link", "url": "https://vimeo.com/1", "kind": "site",
                           "streamKind": None, "extractor": "Vimeo", "referer": None, "headers": {},
                           "cookies": [], "useCookies": False, "title": "SymlinkParent", "height": None})
            done = wait_for(self.events, "done")[-1]
            self.assertEqual(done["path"], str(self.dl / "SymlinkParent.mp4"))
            self.assertTrue((self.dl / "SymlinkParent.mp4").exists())
        finally:
            manager.cancel_all()

    def test_download_passes_proxy_flag_and_env(self):
        proxy = "http://bvd:dlsecret@127.0.0.1:45555"
        manager = DownloadManager(self.events.put, self.dl, self.work, FAKE, proxy_url=proxy)
        seen_env = {}
        real_popen = __import__("subprocess").Popen

        def spy_popen(cmd, *args, **kwargs):
            seen_env.update(kwargs.get("env") or {})
            return real_popen(cmd, *args, **kwargs)

        try:
            os.environ["FAKE_YTDLP_MODE"] = "dl-ok"
            with mock.patch("bvd.downloads.subprocess.Popen", side_effect=spy_popen):
                manager.start({"downloadId": "d-proxy", "url": "https://vimeo.com/1", "kind": "site",
                               "streamKind": None, "extractor": "Vimeo", "referer": None, "headers": {},
                               "cookies": [], "useCookies": False, "title": "Proxied", "height": None})
                wait_for(self.events, "done")
        finally:
            manager.cancel_all()

        call = self.calls()[0]
        self.assertIn("--proxy", call)
        self.assertEqual(call[call.index("--proxy") + 1], proxy)
        self.assertEqual(seen_env.get("HTTP_PROXY"), proxy)
        self.assertEqual(seen_env.get("HTTPS_PROXY"), proxy)
        self.assertEqual(seen_env.get("NO_PROXY"), "")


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
