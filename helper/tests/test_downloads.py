import contextlib
import errno
import json
import os
import queue
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from bvd.downloads import DownloadManager, place_file, sweep_stale_work_dirs
from bvd.netguard import clear_dns_cache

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
        clear_dns_cache()
        self.addCleanup(clear_dns_cache)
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
        # Each fake download takes 1.5 s to exit on SIGTERM: serial would take >= 3 s.
        # setUp's patch.dict on os.environ restores this in tearDown, like FAKE_YTDLP_MODE in start().
        os.environ["FAKE_YTDLP_SIGTERM_DELAY"] = "1.5"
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
        self.assertGreaterEqual(elapsed, 1.4)
        self.assertLess(elapsed, 2.5, f"cancel_all took {elapsed:.3f}s; expected parallel shutdown")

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

    def test_rejects_invalid_headers_referer_and_height_without_spawning_ytdlp(self):
        os.environ["FAKE_YTDLP_MODE"] = "dl-ok"
        cases = (
            ("d-bad-hdr", {"headers": {"X-Injected": "val\r\nX-Extra: 1"}}),
            ("d-bad-ref", {"referer": "https://vimeo.com/page\r\nX-Ref: 1"}),
            ("d-bad-height-str", {"height": "1080,ext:webm"}),
            ("d-bad-height-bool", {"height": True}),
            ("d-bad-height-zero", {"height": 0}),
        )
        for download_id, overrides in cases:
            with self.subTest(download_id=download_id):
                req = {"downloadId": download_id, "url": "https://vimeo.com/1", "kind": "stream",
                       "streamKind": None, "extractor": None, "referer": None, "headers": {},
                       "cookies": [], "useCookies": False, "title": "Bad", "height": None, **overrides}
                self.manager.start(req)
                err = wait_for(self.events, "error")[-1]
                self.assertEqual(err["downloadId"], download_id)
                self.assertNotIn("Helper error", err["message"])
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

    def test_download_passes_proxy_only_via_env(self):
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
        self.assertIn("--ignore-config", call)
        self.assertNotIn("--proxy", call)
        self.assertFalse(any("dlsecret" in arg or proxy in arg for arg in call))
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            self.assertEqual(seen_env.get(key), proxy)
        self.assertEqual(seen_env.get("NO_PROXY"), "")
        self.assertEqual(seen_env.get("no_proxy"), "")

    def test_rejects_invalid_download_ids_without_touching_external_dirs(self):
        canary_rel = Path(self._tmp.name) / "canary"
        canary_rel.mkdir()
        (canary_rel / "keep.txt").write_text("rel-intact")

        canary_abs = Path(self._tmp.name) / "canary-abs"
        canary_abs.mkdir()
        (canary_abs / "keep.txt").write_text("abs-intact")

        invalid_ids = [
            "../canary",
            str(canary_abs),
            "/tmp/canary",
            ".",
            "..",
            "",
            "a/b",
            "a\\b",
            "d1\n",
            "d1\x00",
            "a" * 129,
            None,
            123,
            ["d1"],
        ]
        for bad_id in invalid_ids:
            with self.subTest(download_id=bad_id), self.assertRaises(ValueError):
                self.start("dl-ok", download_id=bad_id)

        with self.assertRaises(ValueError):
            self.manager.start({"url": "https://vimeo.com/1", "kind": "site", "title": "NoId"})

        self.assertTrue((canary_rel / "keep.txt").exists())
        self.assertEqual((canary_rel / "keep.txt").read_text(), "rel-intact")
        self.assertTrue((canary_abs / "keep.txt").exists())
        self.assertEqual((canary_abs / "keep.txt").read_text(), "abs-intact")
        self.assertFalse(self.log.exists())
        self.assertEqual(self.manager._active, {})

    def test_accepts_uuid_and_short_download_ids(self):
        for valid_id in ("550e8400-e29b-41d4-a716-446655440000", "d1", "job_42-ok"):
            with self.subTest(download_id=valid_id):
                self.start("dl-ok", download_id=valid_id, title=f"Clip-{valid_id}")
                done = wait_for(self.events, "done")[-1]
                self.assertEqual(done["downloadId"], valid_id)
                self.assertTrue(Path(done["path"]).exists())

    def test_rejects_duplicate_active_download_id(self):
        self.start("dl-slow", download_id="dup-1")
        wait_for(self.events, "progress")
        with self.assertRaises(ValueError):
            self.start("dl-ok", download_id="dup-1")
        self.manager.cancel("dup-1")
        wait_for(self.events, "cancelled")

    def test_rejects_symlink_temp_dir_on_start(self):
        external = Path(self._tmp.name) / "external-target"
        external.mkdir()
        (external / "keep.txt").write_text("safe")
        self.work.mkdir(parents=True, exist_ok=True)
        os.symlink(external, self.work / "sym-id")
        with self.assertRaises(ValueError):
            self.start("dl-ok", download_id="sym-id")
        self.assertTrue((external / "keep.txt").exists())

    def test_cleanup_skips_rmtree_for_symlink_or_external_temp_dir(self):
        from bvd.downloads import _Download

        external = Path(self._tmp.name) / "external-cleanup"
        external.mkdir()
        (external / "keep.txt").write_text("untouched")

        # 1. Direct external path in _Download.temp
        req_ext = {"downloadId": "ext1", "url": "http://127.0.0.1/invalid", "kind": "site",
                   "headers": {}, "cookies": [], "useCookies": False, "title": "Ext"}
        self.manager._active["ext1"] = _Download(req_ext, external)
        self.manager._run(self.manager._active["ext1"])
        self.assertTrue((external / "keep.txt").exists())
        self.assertNotIn("ext1", self.manager._active)

        # 2. Symlink inside work_dir pointing to external dir
        self.work.mkdir(parents=True, exist_ok=True)
        sym_temp = self.work / "sym-cleanup"
        os.symlink(external, sym_temp)
        req_sym = {"downloadId": "sym1", "url": "http://127.0.0.1/invalid", "kind": "site",
                   "headers": {}, "cookies": [], "useCookies": False, "title": "Sym"}
        self.manager._active["sym1"] = _Download(req_sym, sym_temp)
        self.manager._run(self.manager._active["sym1"])
        self.assertTrue((external / "keep.txt").exists())
        self.assertTrue(sym_temp.is_symlink())
        self.assertNotIn("sym1", self.manager._active)

    def test_cancel_before_start_records_tombstone_and_emits_cancelled_without_spawning(self):
        self.manager.cancel("early-1")
        self.start("dl-ok", download_id="early-1")
        events = wait_for(self.events, "cancelled")
        self.assertEqual(events, [{"event": "cancelled", "downloadId": "early-1"}])
        self.assertFalse(self.log.exists())
        self.assertEqual(list(self.dl.iterdir()), [])
        self.assertNotIn("early-1", self.manager._active)
        self.assertNotIn("early-1", self.manager._cancelled_before_start)

    def test_cancel_tombstones_are_bounded(self):
        from bvd.downloads import _MAX_CANCEL_TOMBSTONES

        for i in range(_MAX_CANCEL_TOMBSTONES + 20):
            self.manager.cancel(f"early-{i}")
        self.assertEqual(len(self.manager._cancelled_before_start), _MAX_CANCEL_TOMBSTONES)
        self.assertNotIn("early-0", self.manager._cancelled_before_start)
        self.assertIn(f"early-{_MAX_CANCEL_TOMBSTONES + 19}", self.manager._cancelled_before_start)

    def test_cancel_before_place_file_skips_placement_and_emits_cancelled(self):
        from bvd import downloads as downloads_mod

        real_validate = downloads_mod._validate_done_path

        def validate_then_cancel(output, temp_dir):
            result = real_validate(output, temp_dir)
            self.manager.cancel("d-before-place")
            return result

        with mock.patch("bvd.downloads._validate_done_path", side_effect=validate_then_cancel), \
             mock.patch("bvd.downloads.place_file", wraps=downloads_mod.place_file) as place_spy:
            self.start("dl-ok", download_id="d-before-place")
            events = wait_for(self.events, "cancelled")

        self.assertEqual(events[-1], {"event": "cancelled", "downloadId": "d-before-place"})
        place_spy.assert_not_called()
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_cancel_during_place_file_unlinks_placed_file_and_emits_cancelled(self):
        from bvd import downloads as downloads_mod

        real_place = downloads_mod.place_file
        placed_paths = []

        def place_and_cancel(src, directory, stem):
            target = real_place(src, directory, stem)
            placed_paths.append(target)
            self.manager.cancel("d-during-place")
            return target

        with mock.patch("bvd.downloads.place_file", side_effect=place_and_cancel):
            self.start("dl-ok", download_id="d-during-place")
            events = wait_for(self.events, "cancelled")

        self.assertEqual(events[-1], {"event": "cancelled", "downloadId": "d-during-place"})
        self.assertEqual(len(placed_paths), 1)
        self.assertFalse(placed_paths[0].exists())
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_shutdown_during_place_file_keeps_the_finished_file(self):
        from bvd import downloads as downloads_mod

        real_place = downloads_mod.place_file

        def place_then_shutdown(src, directory, stem):
            target = real_place(src, directory, stem)
            self.manager.cancel_all()  # the browser closed while the file was being moved
            return target

        with mock.patch("bvd.downloads.place_file", side_effect=place_then_shutdown):
            self.start("dl-ok", download_id="d-shutdown")
            events = wait_for(self.events, "done")

        self.assertEqual(events[-1]["event"], "done")
        self.assertTrue(Path(events[-1]["path"]).exists())

    def test_shutdown_after_attempt_succeeds_keeps_the_finished_file(self):
        real_attempt = self.manager._attempt

        def attempt_then_shutdown(download, cookie_path, subs):
            ok, output = real_attempt(download, cookie_path, subs)
            if ok:
                self.manager.cancel_all(join=False)
            return ok, output

        with mock.patch.object(self.manager, "_attempt", side_effect=attempt_then_shutdown):
            self.start("dl-ok", download_id="d-shutdown-after-attempt")
            events = wait_for(self.events, "done")

        self.assertEqual(events[-1]["event"], "done")
        self.assertEqual(events[-1]["path"], str(self.dl / "Clip.mp4"))
        self.assertTrue((self.dl / "Clip.mp4").exists())
        self.assertEqual((self.dl / "Clip.mp4").read_bytes(), b"video")

    def test_cancel_after_attempt_succeeds_skips_placement_and_emits_cancelled(self):
        from bvd import downloads as downloads_mod

        real_attempt = self.manager._attempt

        def attempt_then_cancel(download, cookie_path, subs):
            ok, output = real_attempt(download, cookie_path, subs)
            if ok:
                self.manager.cancel("d-cancel-after-attempt")
            return ok, output

        with mock.patch.object(self.manager, "_attempt", side_effect=attempt_then_cancel), \
             mock.patch("bvd.downloads.place_file", wraps=downloads_mod.place_file) as place_spy:
            self.start("dl-ok", download_id="d-cancel-after-attempt")
            events = wait_for(self.events, "cancelled")

        self.assertEqual(events[-1], {"event": "cancelled", "downloadId": "d-cancel-after-attempt"})
        place_spy.assert_not_called()
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_cancel_all_on_running_download_emits_cancelled(self):
        self.start("dl-slow", download_id="d-shutdown-running")
        wait_for(self.events, "progress")
        self.manager.cancel_all()
        events = wait_for(self.events, "cancelled")
        self.assertEqual(events[-1], {"event": "cancelled", "downloadId": "d-shutdown-running"})
        self.assertEqual(list(self.dl.iterdir()), [])

    def test_cancel_all_from_other_thread_waits_for_place_file_and_cleans_partial(self):
        real_link = os.link
        real_copyfile = shutil.copyfile
        entered_copy = threading.Event()
        allow_copy = threading.Event()
        cancel_done = threading.Event()
        link_calls = 0

        def exdev_first_link(src, dst):
            nonlocal link_calls
            link_calls += 1
            if link_calls == 1:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_link(src, dst)

        def paused_copyfile(src, dst):
            real_copyfile(src, dst)
            entered_copy.set()
            self.assertTrue(allow_copy.wait(timeout=5))
            return dst

        with mock.patch("bvd.downloads.os.link", side_effect=exdev_first_link), \
             mock.patch("bvd.downloads.shutil.copyfile", side_effect=paused_copyfile):
            self.start("dl-ok", download_id="d-xdev-shutdown", title="CrossFsClip")
            self.assertTrue(entered_copy.wait(timeout=5))

            def run_cancel_all():
                self.manager.cancel_all()
                cancel_done.set()

            cancel_thread = threading.Thread(target=run_cancel_all, daemon=True)
            cancel_thread.start()
            try:
                self.assertFalse(cancel_done.wait(timeout=0.15), "cancel_all returned before place_file finished")
            finally:
                allow_copy.set()
            cancel_thread.join(timeout=5)
            self.assertTrue(cancel_done.is_set())

        events = wait_for(self.events, "done")
        self.assertEqual(events[-1]["path"], str(self.dl / "CrossFsClip.mp4"))
        self.assertEqual((self.dl / "CrossFsClip.mp4").read_bytes(), b"video")
        self.assertEqual(sorted(p.name for p in self.dl.iterdir()), ["CrossFsClip.mp4"])
        self.assertFalse((self.work / "d-xdev-shutdown").exists())

    def test_host_run_shutdown_during_place_file_keeps_finished_file_and_cleans_partial(self):
        from bvd.framing import read_message, write_message
        from bvd.host import Host

        real_link = os.link
        real_copyfile = shutil.copyfile
        entered_copy = threading.Event()
        allow_copy = threading.Event()
        link_calls = 0

        def exdev_first_link(src, dst):
            nonlocal link_calls
            link_calls += 1
            if link_calls == 1:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_link(src, dst)

        def paused_copyfile(src, dst):
            real_copyfile(src, dst)
            entered_copy.set()
            self.assertTrue(allow_copy.wait(timeout=5))
            return dst

        host_work = Path(self._tmp.name) / "host-work"
        c2h_r, c2h_w = os.pipe()
        h2c_r, h2c_w = os.pipe()
        c2h_in = os.fdopen(c2h_r, "rb")
        c2h_out = os.fdopen(c2h_w, "wb")
        h2c_in = os.fdopen(h2c_r, "rb")
        h2c_out = os.fdopen(h2c_w, "wb")
        host_result: list[int] = []

        os.environ["FAKE_YTDLP_MODE"] = "dl-ok"
        host = Host(c2h_in, h2c_out, ytdlp_cmd=FAKE, downloads_dir=self.dl, work_dir=host_work)
        host_thread = threading.Thread(target=lambda: host_result.append(host.run()), daemon=True)
        try:
            with mock.patch("bvd.downloads.os.link", side_effect=exdev_first_link), \
                 mock.patch("bvd.downloads.shutil.copyfile", side_effect=paused_copyfile):
                host_thread.start()
                write_message(c2h_out, {
                    "id": 1, "type": "download", "downloadId": "d-host-shutdown",
                    "url": "https://vimeo.com/1", "kind": "site", "streamKind": None,
                    "extractor": "Vimeo", "referer": None, "headers": {},
                    "cookies": [], "useCookies": False, "title": "HostClip", "height": None,
                })
                reply = read_message(h2c_in)
                self.assertEqual(reply, {"id": 1, "ok": True})
                self.assertTrue(entered_copy.wait(timeout=5))

                # Trigger Host.run shutdown (EOF on stdin) while place_file is mid-EXDEV copy.
                c2h_out.close()
                host_thread.join(timeout=0.15)
                self.assertTrue(host_thread.is_alive(), "Host.run exited before place_file finished")
                self.assertTrue(host_work.exists(), "Host.run deleted work_dir while place_file was running")

                allow_copy.set()
                host_thread.join(timeout=5)
                self.assertFalse(host_thread.is_alive())
        finally:
            allow_copy.set()
            if not c2h_out.closed:
                c2h_out.close()
            host_thread.join(timeout=5)
            for stream in (c2h_in, h2c_out, h2c_in):
                if not stream.closed:
                    stream.close()

        self.assertEqual(host_result, [0])
        self.assertEqual((self.dl / "HostClip.mp4").read_bytes(), b"video")
        self.assertEqual(sorted(p.name for p in self.dl.iterdir()), ["HostClip.mp4"])
        self.assertFalse(host_work.exists())

    def test_cancel_all_times_out_for_stalled_download_thread(self):
        from bvd import downloads as downloads_mod

        real_place = downloads_mod.place_file
        entered_place = threading.Event()
        release_place = threading.Event()

        def stalled_place(src, directory, stem):
            entered_place.set()
            release_place.wait(timeout=5)
            return real_place(src, directory, stem)

        stalled_thread = None
        try:
            with mock.patch("bvd.downloads._THREAD_JOIN_GRACE_SECONDS", 0.2), \
                 mock.patch("bvd.downloads.place_file", side_effect=stalled_place):
                self.start("dl-ok", download_id="d-stalled", title="StalledClip")
                self.assertTrue(entered_place.wait(timeout=5))
                with self.manager._lock:
                    stalled_thread = self.manager._active["d-stalled"].thread
                with self.assertLogs("bvd.downloads", level="WARNING") as logs:
                    t0 = time.monotonic()
                    self.manager.cancel_all()
                    elapsed = time.monotonic() - t0
            self.assertGreaterEqual(elapsed, 0.15)
            self.assertLess(elapsed, 1.5, f"cancel_all blocked for {elapsed:.3f}s")
            self.assertTrue(any("download-d-stalled" in msg for msg in logs.output))
        finally:
            release_place.set()
            if stalled_thread is not None:
                stalled_thread.join(timeout=5)

    def test_cancel_kills_sigterm_ignoring_child_unblocks_pipes_and_cleans_temp(self):
        child_pidfile = Path(self._tmp.name) / "dl-child.pid"
        child_code = (
            "import os, pathlib, signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"pathlib.Path({str(child_pidfile)!r}).write_text(str(os.getpid())); "
            "time.sleep(30)"
        )
        script = (
            "import json, os, pathlib, signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: os._exit(0))\n"
            f"subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
            f"while not pathlib.Path({str(child_pidfile)!r}).exists(): time.sleep(0.01)\n"
            "print('BVD-PARTS \"1\" []', flush=True)\n"
            "print('BVD-PROGRESS \"1\" ' + json.dumps({'status': 'downloading', 'downloaded_bytes': 10, 'total_bytes': 100}), flush=True)\n"
            "time.sleep(30)\n"
        )
        manager = DownloadManager(self.events.put, self.dl, self.work, [sys.executable, "-c", script])
        child_pid = None
        try:
            with mock.patch("bvd.downloads._KILL_GRACE_SECONDS", 0.2):
                manager.start({
                    "downloadId": "d-orphan", "url": "https://vimeo.com/1", "kind": "site",
                    "streamKind": None, "extractor": "Vimeo", "referer": None, "headers": {},
                    "cookies": [], "useCookies": False, "title": "Orphan", "height": None,
                })
                wait_for(self.events, "progress")
                child_pid = int(child_pidfile.read_text())
                started = time.monotonic()
                manager.cancel("d-orphan")
                wait_for(self.events, "cancelled", timeout=5)
                elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.15)
            self.assertLess(elapsed, 2.0)
            wait_dead = time.monotonic() + 1.0
            while time.monotonic() < wait_dead:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.01)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
            deadline = time.monotonic() + 2.0
            while ((self.work / "d-orphan").exists() or "d-orphan" in manager._active) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse((self.work / "d-orphan").exists())
            self.assertNotIn("d-orphan", manager._active)
        finally:
            manager.cancel_all()
            if child_pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child_pid, signal.SIGKILL)

    def test_cancel_all_kills_sigterm_ignoring_children_in_parallel(self):
        pid_dir = Path(self._tmp.name) / "children"
        pid_dir.mkdir()
        script = (
            "import json, os, pathlib, signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: os._exit(0))\n"
            f"pidfile = pathlib.Path({str(pid_dir)!r}) / f'{{os.getpid()}}.pid'\n"
            "child_code = (\n"
            "    'import os, pathlib, signal, time; '\n"
            "    'signal.signal(signal.SIGTERM, signal.SIG_IGN); '\n"
            "    f'pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); '\n"
            "    'time.sleep(30)'\n"
            ")\n"
            "subprocess.Popen([sys.executable, '-c', child_code])\n"
            "while not pidfile.exists(): time.sleep(0.01)\n"
            "print('BVD-PARTS \"1\" []', flush=True)\n"
            "print('BVD-PROGRESS \"1\" ' + json.dumps({'status': 'downloading', 'downloaded_bytes': 10, 'total_bytes': 100}), flush=True)\n"
            "time.sleep(30)\n"
        )
        manager = DownloadManager(self.events.put, self.dl, self.work, [sys.executable, "-c", script])
        child_pids: list[int] = []
        try:
            with mock.patch("bvd.downloads._KILL_GRACE_SECONDS", 0.3):
                for did in ("d1", "d2"):
                    manager.start({
                        "downloadId": did, "url": "https://vimeo.com/1", "kind": "site",
                        "streamKind": None, "extractor": "Vimeo", "referer": None, "headers": {},
                        "cookies": [], "useCookies": False, "title": f"Orphan-{did}", "height": None,
                    })
                seen_progress = set()
                deadline = time.monotonic() + 10
                while len(seen_progress) < 2 and time.monotonic() < deadline:
                    e = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
                    if e["event"] == "progress":
                        seen_progress.add(e["downloadId"])
                self.assertEqual(seen_progress, {"d1", "d2"})
                child_pids = [int(p.read_text()) for p in pid_dir.glob("*.pid")]
                self.assertEqual(len(child_pids), 2)

                started = time.monotonic()
                manager.cancel_all()
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 2.0)

            for cpid in child_pids:
                wait_dead = time.monotonic() + 1.0
                while time.monotonic() < wait_dead:
                    try:
                        os.kill(cpid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.01)
                with self.assertRaises(ProcessLookupError):
                    os.kill(cpid, 0)

            cancelled = set()
            deadline = time.monotonic() + 5
            while len(cancelled) < 2 and time.monotonic() < deadline:
                e = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
                if e["event"] == "cancelled":
                    cancelled.add(e["downloadId"])
            self.assertEqual(cancelled, {"d1", "d2"})
            deadline = time.monotonic() + 2.0
            while ((self.work / "d1").exists() or (self.work / "d2").exists()) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse((self.work / "d1").exists())
            self.assertFalse((self.work / "d2").exists())
        finally:
            manager.cancel_all()
            for cpid in child_pids:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(cpid, signal.SIGKILL)

    def test_cancel_bounds_pipe_drain_when_detached_child_holds_pipes(self):
        detached_pidfile = Path(self._tmp.name) / "dl-detached.pid"
        script = (
            "import json, os, pathlib, signal, subprocess, sys, time\n"
            "child = subprocess.Popen([\n"
            "    sys.executable, '-c', 'import time; time.sleep(30)',\n"
            "], start_new_session=True)\n"
            f"pathlib.Path({str(detached_pidfile)!r}).write_text(str(child.pid))\n"
            "signal.signal(signal.SIGTERM, lambda *_: os._exit(0))\n"
            "print('BVD-PARTS \"1\" []', flush=True)\n"
            "print('BVD-PROGRESS \"1\" ' + json.dumps({'status': 'downloading', 'downloaded_bytes': 10, 'total_bytes': 100}), flush=True)\n"
            "time.sleep(30)\n"
        )
        manager = DownloadManager(self.events.put, self.dl, self.work, [sys.executable, "-c", script])
        detached_pid = None
        try:
            with (
                mock.patch("bvd.downloads._KILL_GRACE_SECONDS", 0.1),
                mock.patch("bvd.downloads._PIPE_DRAIN_TIMEOUT_SECONDS", 0.2),
            ):
                manager.start({
                    "downloadId": "d-detached", "url": "https://vimeo.com/1", "kind": "site",
                    "streamKind": None, "extractor": "Vimeo", "referer": None, "headers": {},
                    "cookies": [], "useCookies": False, "title": "Detached", "height": None,
                })
                wait_for(self.events, "progress")
                detached_pid = int(detached_pidfile.read_text())
                started = time.monotonic()
                manager.cancel("d-detached")
                wait_for(self.events, "cancelled", timeout=5)
                elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2.0)
            deadline = time.monotonic() + 2.0
            while ((self.work / "d-detached").exists() or "d-detached" in manager._active) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse((self.work / "d-detached").exists())
            self.assertNotIn("d-detached", manager._active)
        finally:
            manager.cancel_all()
            if detached_pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(detached_pid, signal.SIGKILL)



class PlaceFileTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.src_dir = root / "cache"
        self.src_dir.mkdir()
        self.dl = root / "downloads"
        self.dl.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _exdev_from_src(self, real_link):
        def link(src, dst):
            if Path(src).parent == self.src_dir:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_link(src, dst)
        return link

    def test_exdev_placement_succeeds_when_the_filesystem_refuses_chmod(self):
        src = self.src_dir / "src.mp4"
        src.write_bytes(b"video")
        with mock.patch("bvd.downloads.os.link", side_effect=self._exdev_from_src(os.link)), \
             mock.patch("bvd.downloads.shutil.copymode", side_effect=PermissionError(1, "Operation not permitted")):
            placed = place_file(src, self.dl, "Clip")
        self.assertEqual(placed.read_bytes(), b"video")
        self.assertEqual([p.name for p in self.dl.iterdir()], ["Clip.mp4"])

    def test_concurrent_exdev_same_stem_preserves_bytes_and_distinct_paths(self):
        payloads = [bytes([0x41 + i]) * (128 * 1024) for i in range(4)]
        sources = []
        for i, payload in enumerate(payloads):
            src = self.src_dir / f"src-{i}.mp4"
            src.write_bytes(payload)
            sources.append(src)

        real_link = os.link
        real_copyfile = shutil.copyfile
        barrier = threading.Barrier(len(sources), timeout=10)

        def synced_copyfile(src, dst, *args, **kwargs):
            barrier.wait()
            return real_copyfile(src, dst, *args, **kwargs)

        results: list[Path] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker(src: Path):
            try:
                placed = place_file(src, self.dl, "My Video")
                with lock:
                    results.append(placed)
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        with mock.patch("bvd.downloads.os.link", side_effect=self._exdev_from_src(real_link)), \
             mock.patch("bvd.downloads.shutil.copyfile", side_effect=synced_copyfile):
            threads = [threading.Thread(target=worker, args=(src,)) for src in sources]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), len(sources))
        self.assertEqual(len(set(results)), len(sources))
        expected_names = {"My Video.mp4", "My Video (1).mp4", "My Video (2).mp4", "My Video (3).mp4"}
        self.assertEqual({p.name for p in results}, expected_names)
        self.assertEqual({p.read_bytes() for p in results}, set(payloads))
        self.assertEqual(list(self.dl.glob(".bvd-partial-*")), [])
        self.assertEqual(sorted(p.name for p in self.dl.iterdir()), sorted(expected_names))
        for src in sources:
            self.assertFalse(src.exists())

    def test_exdev_collision_retries_link_without_recopying(self):
        src = self.src_dir / "source.mp4"
        payload = b"unique-video-payload" * 1024
        src.write_bytes(payload)
        real_link = os.link
        staged_link_attempts = 0

        def link_with_collision(link_src, link_dst):
            nonlocal staged_link_attempts
            if Path(link_src).parent == self.src_dir:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            if Path(link_dst).suffix != ".mp4":
                return real_link(link_src, link_dst)
            staged_link_attempts += 1
            if staged_link_attempts == 1:
                # Simulate another writer claiming target between unique_path() and os.link().
                Path(link_dst).write_bytes(b"racer")
                raise FileExistsError(errno.EEXIST, "File exists", str(link_dst))
            return real_link(link_src, link_dst)

        with mock.patch("bvd.downloads.os.link", side_effect=link_with_collision), \
             mock.patch("bvd.downloads.shutil.copyfile", wraps=shutil.copyfile) as copy_spy:
            placed = place_file(src, self.dl, "Clip")

        self.assertEqual(copy_spy.call_count, 1)
        self.assertEqual(staged_link_attempts, 2)
        self.assertEqual(placed, self.dl / "Clip (1).mp4")
        self.assertEqual(placed.read_bytes(), payload)
        self.assertEqual((self.dl / "Clip.mp4").read_bytes(), b"racer")
        self.assertEqual(list(self.dl.glob(".bvd-partial-*")), [])
        self.assertFalse(src.exists())

    def test_exdev_preserves_source_permissions(self):
        src = self.src_dir / "readable.mp4"
        src.write_bytes(b"video-data")
        os.chmod(src, 0o644)
        real_link = os.link

        with mock.patch("bvd.downloads.os.link", side_effect=self._exdev_from_src(real_link)):
            placed = place_file(src, self.dl, "Readable")

        self.assertEqual(stat.S_IMODE(placed.stat().st_mode), 0o644)
        self.assertEqual(list(self.dl.glob(".bvd-partial-*")), [])

    def test_exdev_cleans_staging_file_and_keeps_src_on_failure(self):
        for failure_stage in ("copy", "link"):
            with self.subTest(failure_stage=failure_stage):
                src = self.src_dir / f"fail-{failure_stage}.mp4"
                src.write_bytes(b"keep-source")
                if failure_stage == "copy":
                    with (
                        mock.patch("bvd.downloads.os.link", side_effect=self._exdev_from_src(os.link)),
                        mock.patch(
                            "bvd.downloads.shutil.copyfile",
                            side_effect=OSError(errno.ENOSPC, "No space left on device"),
                        ),
                        self.assertRaises(OSError) as ctx,
                    ):
                        place_file(src, self.dl, "FailCopy")
                    self.assertEqual(ctx.exception.errno, errno.ENOSPC)
                else:
                    def fail_staged_link(link_src, _link_dst):
                        if Path(link_src).parent == self.src_dir:
                            raise OSError(errno.EXDEV, "EXDEV")
                        raise OSError(errno.EACCES, "Permission denied")

                    with (
                        mock.patch("bvd.downloads.os.link", side_effect=fail_staged_link),
                        self.assertRaises(OSError) as ctx,
                    ):
                        place_file(src, self.dl, "FailLink")
                    self.assertEqual(ctx.exception.errno, errno.EACCES)

                self.assertTrue(src.exists())
                self.assertEqual(src.read_bytes(), b"keep-source")
                self.assertEqual(list(self.dl.glob(".bvd-partial-*")), [])

    def test_same_fs_hardlink_unsupported_falls_back_to_renameat2(self):
        for i, err in enumerate((errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EMLINK)):
            with self.subTest(err=errno.errorcode.get(err, err), i=i):
                dl = self.dl / f"same-{i}-{err}"
                dl.mkdir()
                existing = dl / "Clip.mp4"
                existing.write_bytes(b"existing-video")
                src = self.src_dir / f"src-{i}-{err}.mp4"
                src.write_bytes(b"new-video")

                with mock.patch("bvd.downloads.os.link", side_effect=OSError(err, "unsupported")):
                    placed = place_file(src, dl, "Clip")

                self.assertEqual(placed, dl / "Clip (1).mp4")
                self.assertEqual(placed.read_bytes(), b"new-video")
                self.assertEqual(existing.read_bytes(), b"existing-video")
                self.assertFalse(src.exists())

    def test_exdev_hardlink_unsupported_falls_back_to_renameat2_with_single_copy(self):
        from bvd.downloads import _rename_noreplace

        for i, err in enumerate((errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EMLINK)):
            with self.subTest(err=errno.errorcode.get(err, err), i=i):
                dl = self.dl / f"xfs-{i}-{err}"
                dl.mkdir()
                src = self.src_dir / f"xfs-src-{i}-{err}.mp4"
                payload = f"payload-{err}".encode() * 512
                src.write_bytes(payload)
                os.chmod(src, 0o644)

                def link_exdev_then_unsupported(link_src, _link_dst):
                    if Path(link_src).parent == self.src_dir:
                        raise OSError(errno.EXDEV, "Invalid cross-device link")
                    raise OSError(err, "hard links unsupported")

                rename_attempts = 0

                def rename_with_collision(r_src, r_dst):
                    nonlocal rename_attempts
                    if Path(r_dst).suffix != ".mp4":
                        return _rename_noreplace(r_src, r_dst)
                    rename_attempts += 1
                    if rename_attempts == 1:
                        Path(r_dst).write_bytes(b"racer")
                    return _rename_noreplace(r_src, r_dst)

                with mock.patch("bvd.downloads.os.link", side_effect=link_exdev_then_unsupported), \
                     mock.patch("bvd.downloads._rename_noreplace", side_effect=rename_with_collision), \
                     mock.patch("bvd.downloads.shutil.copyfile", wraps=shutil.copyfile) as copy_spy:
                    placed = place_file(src, dl, "Clip")

                self.assertEqual(copy_spy.call_count, 1)
                self.assertEqual(rename_attempts, 2)
                self.assertEqual(placed, dl / "Clip (1).mp4")
                self.assertEqual(placed.read_bytes(), payload)
                self.assertEqual((dl / "Clip.mp4").read_bytes(), b"racer")
                self.assertEqual(stat.S_IMODE(placed.stat().st_mode), 0o644)
                self.assertEqual(list(dl.glob(".bvd-partial-*")), [])
                self.assertFalse(src.exists())

    def test_same_fs_renameat2_exdev_delegates_to_cross_fs(self):
        from bvd.downloads import _rename_noreplace

        src = self.src_dir / "exdev-rename.mp4"
        src.write_bytes(b"cross-fs-video")

        def rename_exdev_for_src(r_src, r_dst):
            if Path(r_src).parent == self.src_dir:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return _rename_noreplace(r_src, r_dst)

        with mock.patch("bvd.downloads.os.link", side_effect=OSError(errno.EPERM, "Operation not permitted")), \
             mock.patch("bvd.downloads._rename_noreplace", side_effect=rename_exdev_for_src), \
             mock.patch("bvd.downloads.shutil.copyfile", wraps=shutil.copyfile) as copy_spy:
            placed = place_file(src, self.dl, "Clip")

        self.assertEqual(copy_spy.call_count, 1)
        self.assertEqual(placed, self.dl / "Clip.mp4")
        self.assertEqual(placed.read_bytes(), b"cross-fs-video")
        self.assertEqual(list(self.dl.glob(".bvd-partial-*")), [])
        self.assertFalse(src.exists())

    def test_renameat2_unsupported_falls_back_to_exclusive_copy(self):
        cases = [
            ("same_EINVAL", False, errno.EINVAL),
            ("same_ENOSYS", False, errno.ENOSYS),
            ("same_EOPNOTSUPP", False, errno.EOPNOTSUPP),
            ("same_ENOTSUP", False, errno.ENOTSUP),
            ("same_no_symbol", False, None),
            ("xfs_EINVAL", True, errno.EINVAL),
            ("xfs_ENOSYS", True, errno.ENOSYS),
            ("xfs_EOPNOTSUPP", True, errno.EOPNOTSUPP),
            ("xfs_ENOTSUP", True, errno.ENOTSUP),
            ("xfs_no_symbol", True, None),
        ]
        real_open = os.open

        for label, cross_fs, rename_err in cases:
            with self.subTest(case=label):
                dl = self.dl / label
                dl.mkdir()
                src = self.src_dir / f"{label}.mp4"
                payload = f"exclusive-{label}".encode() * 256
                src.write_bytes(payload)
                os.chmod(src, 0o644)

                def link_side_effect(link_src, _link_dst):
                    if cross_fs and Path(link_src).parent == self.src_dir:
                        raise OSError(errno.EXDEV, "EXDEV")
                    raise OSError(errno.EPERM, "Operation not permitted")

                open_attempts = 0

                def open_with_collision(path, flags, mode=0o777):
                    nonlocal open_attempts
                    if Path(path).parent == dl and Path(path).suffix == ".mp4" and (flags & os.O_EXCL):
                        open_attempts += 1
                        if open_attempts == 1:
                            Path(path).write_bytes(b"racer")
                    return real_open(path, flags, mode)

                rename_patch = (
                    mock.patch("bvd.downloads._RENAMEAT2", None)
                    if rename_err is None
                    else mock.patch("bvd.downloads._rename_noreplace",
                                    side_effect=OSError(rename_err, "unsupported"))
                )

                with mock.patch("bvd.downloads.os.link", side_effect=link_side_effect), \
                     rename_patch, \
                     mock.patch("bvd.downloads.os.open", side_effect=open_with_collision):
                    placed = place_file(src, dl, "Clip")

                self.assertEqual(open_attempts, 2)
                self.assertEqual(placed, dl / "Clip (1).mp4")
                self.assertEqual(placed.read_bytes(), payload)
                self.assertEqual((dl / "Clip.mp4").read_bytes(), b"racer")
                self.assertEqual(stat.S_IMODE(placed.stat().st_mode), 0o644)
                self.assertEqual(list(dl.glob(".bvd-partial-*")), [])
                self.assertFalse(src.exists())

    def test_exclusive_copy_tolerates_copymode_eperm(self):
        src = self.src_dir / "fat-copy.mp4"
        src.write_bytes(b"fat-video")
        with mock.patch("bvd.downloads.os.link", side_effect=OSError(errno.EPERM, "EPERM")), \
             mock.patch("bvd.downloads._RENAMEAT2", None), \
             mock.patch("bvd.downloads.shutil.copymode", side_effect=PermissionError(errno.EPERM, "EPERM")):
            placed = place_file(src, self.dl, "Clip")
        self.assertEqual(placed, self.dl / "Clip.mp4")
        self.assertEqual(placed.read_bytes(), b"fat-video")
        self.assertFalse(src.exists())

    def test_exclusive_copy_enospc_cleans_target_and_keeps_src(self):
        for cross_fs in (False, True):
            with self.subTest(cross_fs=cross_fs):
                dl = self.dl / f"enospc-{cross_fs}"
                dl.mkdir()
                src = self.src_dir / f"enospc-{cross_fs}.mp4"
                src.write_bytes(b"keep-me-intact")

                def link_side_effect(link_src, _link_dst):
                    if cross_fs and Path(link_src).parent == self.src_dir:
                        raise OSError(errno.EXDEV, "EXDEV")
                    raise OSError(errno.EPERM, "EPERM")

                def fail_mid_copy(in_f, out_f, *_args, **_kwargs):
                    out_f.write(in_f.read(4))
                    raise OSError(errno.ENOSPC, "No space left on device")

                with (
                    mock.patch("bvd.downloads.os.link", side_effect=link_side_effect),
                    mock.patch("bvd.downloads._RENAMEAT2", None),
                    mock.patch("bvd.downloads.shutil.copyfileobj", side_effect=fail_mid_copy),
                    self.assertRaises(OSError) as ctx,
                ):
                    place_file(src, dl, "FullDisk")

                self.assertEqual(ctx.exception.errno, errno.ENOSPC)
                self.assertTrue(src.exists())
                self.assertEqual(src.read_bytes(), b"keep-me-intact")
                self.assertEqual(list(dl.iterdir()), [])

    def test_eacces_propagates_without_fallback(self):
        # Same-FS os.link EACCES
        src1 = self.src_dir / "eacces-link.mp4"
        src1.write_bytes(b"src1")
        with (
            mock.patch("bvd.downloads.os.link", side_effect=PermissionError(errno.EACCES, "Permission denied")),
            mock.patch("bvd.downloads._rename_noreplace") as rename_spy,
            self.assertRaises(PermissionError) as ctx,
        ):
            place_file(src1, self.dl, "Denied1")
        self.assertEqual(ctx.exception.errno, errno.EACCES)
        rename_spy.assert_not_called()
        self.assertTrue(src1.exists())

        # Same-FS renameat2 EACCES
        src2 = self.src_dir / "eacces-rename.mp4"
        src2.write_bytes(b"src2")
        with (
            mock.patch("bvd.downloads.os.link", side_effect=OSError(errno.EPERM, "EPERM")),
            mock.patch(
                "bvd.downloads._rename_noreplace",
                side_effect=PermissionError(errno.EACCES, "Permission denied"),
            ),
            mock.patch("bvd.downloads._copy_exclusive") as copy_spy,
            self.assertRaises(PermissionError) as ctx,
        ):
            place_file(src2, self.dl, "Denied2")
        self.assertEqual(ctx.exception.errno, errno.EACCES)
        copy_spy.assert_not_called()
        self.assertTrue(src2.exists())

        # Cross-FS renameat2 EACCES cleans staging file and keeps src
        src3 = self.src_dir / "eacces-xfs-rename.mp4"
        src3.write_bytes(b"src3")

        def link_xfs_eperm(link_src, _link_dst):
            if Path(link_src).parent == self.src_dir:
                raise OSError(errno.EXDEV, "EXDEV")
            raise OSError(errno.EPERM, "EPERM")

        with (
            mock.patch("bvd.downloads.os.link", side_effect=link_xfs_eperm),
            mock.patch(
                "bvd.downloads._rename_noreplace",
                side_effect=PermissionError(errno.EACCES, "Permission denied"),
            ),
            mock.patch("bvd.downloads._copy_exclusive") as copy_spy,
            self.assertRaises(PermissionError) as ctx,
        ):
            place_file(src3, self.dl, "Denied3")
        self.assertEqual(ctx.exception.errno, errno.EACCES)
        copy_spy.assert_not_called()
        self.assertTrue(src3.exists())
        self.assertEqual(list(self.dl.glob(".bvd-partial-*")), [])

    def test_exdev_unsupported_link_and_renameat2_skips_staging_copy(self):
        src = self.src_dir / "fallback-once.mp4"
        payload = b"single-copy-payload" * 1024
        src.write_bytes(payload)
        os.chmod(src, 0o644)

        def link_exdev_then_eperm(link_src, _link_dst):
            if Path(link_src).parent == self.src_dir:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            raise OSError(errno.EPERM, "Operation not permitted")

        with mock.patch("bvd.downloads.os.link", side_effect=link_exdev_then_eperm), \
             mock.patch("bvd.downloads._RENAMEAT2", None), \
             mock.patch("bvd.downloads.shutil.copyfile", wraps=shutil.copyfile) as copyfile_spy, \
             mock.patch("bvd.downloads.shutil.copyfileobj", wraps=shutil.copyfileobj) as copyfileobj_spy:
            placed = place_file(src, self.dl, "Clip")

        copyfile_spy.assert_not_called()
        self.assertEqual(copyfileobj_spy.call_count, 1)
        self.assertEqual(placed, self.dl / "Clip.mp4")
        self.assertEqual(placed.read_bytes(), payload)
        self.assertEqual(stat.S_IMODE(placed.stat().st_mode), 0o644)
        self.assertEqual(list(self.dl.glob(".bvd-partial-*")), [])
        self.assertFalse(src.exists())

    def test_exdev_probe_collision_retries_without_deleting_existing_file(self):
        src = self.src_dir / "probe-collision.mp4"
        src.write_bytes(b"probe-collision-payload")
        real_link = os.link
        probe_collisions = 0
        existing_probe: Path | None = None

        def link_with_probe_collision(link_src, link_dst):
            nonlocal probe_collisions, existing_probe
            if Path(link_src).parent == self.src_dir:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            if Path(link_dst).name.endswith(".probe") and probe_collisions == 0:
                probe_collisions += 1
                existing_probe = Path(link_dst)
                existing_probe.write_bytes(b"keep-other-probe")
                raise FileExistsError(errno.EEXIST, "File exists", str(link_dst))
            return real_link(link_src, link_dst)

        with mock.patch("bvd.downloads.os.link", side_effect=link_with_probe_collision):
            placed = place_file(src, self.dl, "Clip")

        self.assertEqual(probe_collisions, 1)
        self.assertIsNotNone(existing_probe)
        self.assertTrue(existing_probe.exists())
        self.assertEqual(existing_probe.read_bytes(), b"keep-other-probe")
        existing_probe.unlink()
        self.assertEqual(placed, self.dl / "Clip.mp4")
        self.assertEqual(placed.read_bytes(), b"probe-collision-payload")
        self.assertEqual(list(self.dl.glob(".bvd-partial-*")), [])
        self.assertFalse(src.exists())

    def test_exdev_exhausted_link_probes_still_place_atomically(self):
        from bvd import downloads

        src = self.src_dir / "probe-exhausted.mp4"
        src.write_bytes(b"probe-exhausted-payload")
        real_link = os.link
        foreign_probes: list[Path] = []

        def link_with_all_probes_taken(link_src, link_dst):
            if Path(link_src).parent == self.src_dir:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            if Path(link_dst).name.endswith(".probe"):
                Path(link_dst).write_bytes(b"foreign-probe")
                foreign_probes.append(Path(link_dst))
                raise FileExistsError(errno.EEXIST, "File exists", str(link_dst))
            return real_link(link_src, link_dst)

        with mock.patch("bvd.downloads.os.link", side_effect=link_with_all_probes_taken), \
             mock.patch("bvd.downloads._copy_exclusive", wraps=downloads._copy_exclusive) as copy_spy:
            placed = place_file(src, self.dl, "Clip")

        copy_spy.assert_not_called()
        self.assertEqual(len(foreign_probes), downloads._PROBE_ATTEMPTS)
        for probe in foreign_probes:
            self.assertEqual(probe.read_bytes(), b"foreign-probe")
            probe.unlink()
        self.assertEqual(placed, self.dl / "Clip.mp4")
        self.assertEqual(placed.read_bytes(), b"probe-exhausted-payload")
        self.assertEqual(list(self.dl.glob(".bvd-partial-*")), [])
        self.assertFalse(src.exists())

    def test_exdev_exhausted_renameat2_probes_still_place_atomically(self):
        from bvd import downloads

        src = self.src_dir / "rename-probe-exhausted.mp4"
        src.write_bytes(b"rename-probe-exhausted-payload")
        foreign_probes: list[Path] = []
        placed_targets: list[Path] = []

        def link_exdev_then_eperm(link_src, _link_dst):
            if Path(link_src).parent == self.src_dir:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            raise OSError(errno.EPERM, "Operation not permitted")

        def fake_rename_noreplace(r_src, r_dst):
            r_dst = Path(r_dst)
            if r_dst.name.endswith(".probe"):
                r_dst.write_bytes(b"foreign-probe")
                foreign_probes.append(r_dst)
                raise FileExistsError(errno.EEXIST, "File exists", str(r_dst))
            if r_dst.exists():
                raise FileExistsError(errno.EEXIST, "File exists", str(r_dst))
            os.rename(r_src, r_dst)
            placed_targets.append(r_dst)

        with mock.patch("bvd.downloads.os.link", side_effect=link_exdev_then_eperm), \
             mock.patch("bvd.downloads._rename_noreplace", side_effect=fake_rename_noreplace), \
             mock.patch("bvd.downloads._copy_exclusive", wraps=downloads._copy_exclusive) as copy_spy:
            placed = place_file(src, self.dl, "Clip")

        copy_spy.assert_not_called()
        self.assertEqual(len(foreign_probes), downloads._PROBE_ATTEMPTS)
        for probe in foreign_probes:
            self.assertEqual(probe.read_bytes(), b"foreign-probe")
            probe.unlink()
        self.assertEqual(placed_targets, [self.dl / "Clip.mp4"])
        self.assertEqual(placed, self.dl / "Clip.mp4")
        self.assertEqual(placed.read_bytes(), b"rename-probe-exhausted-payload")
        self.assertEqual(list(self.dl.glob(".bvd-partial-*")), [])
        self.assertFalse(src.exists())

    def test_concurrent_non_hardlink_same_stem_preserves_bytes_and_distinct_paths(self):
        from bvd.downloads import _rename_noreplace

        for mode in ("same_fs_renameat2", "xfs_renameat2", "exclusive_copy"):
            with self.subTest(mode=mode):
                dl = self.dl / f"conc-{mode}"
                dl.mkdir()
                payloads = [bytes([0x41 + i]) * (128 * 1024) for i in range(4)]
                sources = []
                for i, payload in enumerate(payloads):
                    src = self.src_dir / f"{mode}-{i}.mp4"
                    src.write_bytes(payload)
                    sources.append(src)

                barrier = threading.Barrier(len(sources), timeout=10)
                waited = threading.local()
                real_copyfile = shutil.copyfile
                real_copyfileobj = shutil.copyfileobj

                def synced_rename(r_src, r_dst):
                    if not getattr(waited, "done", False):
                        waited.done = True
                        barrier.wait()
                    return _rename_noreplace(r_src, r_dst)

                def synced_copyfile(c_src, c_dst, *args, **kwargs):
                    barrier.wait()
                    return real_copyfile(c_src, c_dst, *args, **kwargs)

                def synced_copyfileobj(in_f, out_f, *args, **kwargs):
                    barrier.wait()
                    return real_copyfileobj(in_f, out_f, *args, **kwargs)

                def link_side_effect(link_src, _link_dst):
                    if mode == "xfs_renameat2" and Path(link_src).parent == self.src_dir:
                        raise OSError(errno.EXDEV, "EXDEV")
                    raise OSError(errno.EPERM, "EPERM")

                results: list[Path] = []
                errors: list[BaseException] = []
                lock = threading.Lock()

                def worker(src: Path):
                    try:
                        placed = place_file(src, dl, "My Video")
                        with lock:
                            results.append(placed)
                    except BaseException as exc:  # noqa: BLE001
                        with lock:
                            errors.append(exc)

                patches = [mock.patch("bvd.downloads.os.link", side_effect=link_side_effect)]
                if mode == "same_fs_renameat2":
                    patches.append(mock.patch("bvd.downloads._rename_noreplace", side_effect=synced_rename))
                elif mode == "xfs_renameat2":
                    patches.append(mock.patch("bvd.downloads.shutil.copyfile", side_effect=synced_copyfile))
                else:
                    patches.append(mock.patch("bvd.downloads._RENAMEAT2", None))
                    patches.append(mock.patch("bvd.downloads.shutil.copyfileobj", side_effect=synced_copyfileobj))

                with contextlib.ExitStack() as stack:
                    for p in patches:
                        stack.enter_context(p)
                    threads = [threading.Thread(target=worker, args=(src,)) for src in sources]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(timeout=15)

                self.assertEqual(errors, [])
                self.assertEqual(len(results), len(sources))
                self.assertEqual(len(set(results)), len(sources))
                expected_names = {"My Video.mp4", "My Video (1).mp4", "My Video (2).mp4", "My Video (3).mp4"}
                self.assertEqual({p.name for p in results}, expected_names)
                self.assertEqual({p.read_bytes() for p in results}, set(payloads))
                self.assertEqual(list(dl.glob(".bvd-partial-*")), [])
                self.assertEqual(sorted(p.name for p in dl.iterdir()), sorted(expected_names))
                for src in sources:
                    self.assertFalse(src.exists())

    def test_all_placement_paths_skip_dangling_symlinks_and_symlink_loops(self):
        real_link = os.link
        modes = (
            "same_fs_hardlink",
            "xfs_hardlink",
            "same_fs_renameat2",
            "xfs_renameat2",
            "same_fs_exclusive_copy",
            "xfs_exclusive_copy",
        )
        symlink_kinds = (
            ("dangling", "missing-target.mp4"),
            ("loop", "Clip.mp4"),
        )

        for mode in modes:
            for symlink_kind, link_target in symlink_kinds:
                with self.subTest(mode=mode, symlink_kind=symlink_kind):
                    dl = self.dl / f"{mode}-{symlink_kind}"
                    dl.mkdir()
                    broken = dl / "Clip.mp4"
                    broken.symlink_to(link_target)

                    src = self.src_dir / f"{mode}-{symlink_kind}.mp4"
                    payload = f"video-{mode}-{symlink_kind}".encode()
                    src.write_bytes(payload)

                    def link_side_effect(link_src, link_dst, _mode=mode):
                        if _mode == "same_fs_hardlink":
                            return real_link(link_src, link_dst)
                        if _mode == "xfs_hardlink":
                            if Path(link_src).parent == self.src_dir:
                                raise OSError(errno.EXDEV, "EXDEV")
                            return real_link(link_src, link_dst)
                        if _mode in ("xfs_renameat2", "xfs_exclusive_copy") and Path(link_src).parent == self.src_dir:
                            raise OSError(errno.EXDEV, "EXDEV")
                        raise OSError(errno.EPERM, "Operation not permitted")

                    patches = [mock.patch("bvd.downloads.os.link", side_effect=link_side_effect)]
                    if mode in ("same_fs_exclusive_copy", "xfs_exclusive_copy"):
                        patches.append(mock.patch("bvd.downloads._RENAMEAT2", None))

                    with contextlib.ExitStack() as stack:
                        for p in patches:
                            stack.enter_context(p)
                        placed = place_file(src, dl, "Clip")

                    self.assertEqual(placed, dl / "Clip (1).mp4")
                    self.assertEqual(placed.read_bytes(), payload)
                    self.assertTrue(broken.is_symlink())
                    self.assertEqual(os.readlink(broken), link_target)
                    self.assertEqual(list(dl.glob(".bvd-partial-*")), [])
                    self.assertFalse(src.exists())

    def test_placement_retry_cap_fails_cleanly_across_all_paths(self):
        from bvd.downloads import _rename_noreplace

        real_link = os.link
        real_open = os.open
        cap = 5

        cases = (
            "same_fs_hardlink",
            "xfs_hardlink",
            "same_fs_renameat2",
            "xfs_renameat2",
            "exclusive_copy",
        )
        for mode in cases:
            with self.subTest(mode=mode):
                dl = self.dl / f"cap-{mode}"
                dl.mkdir()
                src = self.src_dir / f"cap-{mode}.mp4"
                src.write_bytes(b"keep-source")
                attempts = 0

                def link_side_effect(link_src, link_dst, _mode=mode):
                    nonlocal attempts
                    if _mode == "same_fs_hardlink":
                        attempts += 1
                        raise FileExistsError(errno.EEXIST, "File exists", str(link_dst))
                    if _mode == "xfs_hardlink":
                        if Path(link_src).parent == self.src_dir:
                            raise OSError(errno.EXDEV, "EXDEV")
                        if Path(link_dst).suffix != ".mp4":
                            return real_link(link_src, link_dst)
                        attempts += 1
                        raise FileExistsError(errno.EEXIST, "File exists", str(link_dst))
                    if _mode == "xfs_renameat2" and Path(link_src).parent == self.src_dir:
                        raise OSError(errno.EXDEV, "EXDEV")
                    raise OSError(errno.EPERM, "Operation not permitted")

                def rename_exists(r_src, r_dst):
                    nonlocal attempts
                    if Path(r_dst).suffix != ".mp4":
                        return _rename_noreplace(r_src, r_dst)
                    attempts += 1
                    raise FileExistsError(errno.EEXIST, "File exists", str(r_dst))

                def open_exists(path, flags, file_mode=0o777):
                    nonlocal attempts
                    if Path(path).parent == dl and Path(path).suffix == ".mp4" and (flags & os.O_EXCL):
                        attempts += 1
                        raise FileExistsError(errno.EEXIST, "File exists", str(path))
                    return real_open(path, flags, file_mode)

                patches = [
                    mock.patch("bvd.downloads._MAX_PLACE_ATTEMPTS", cap),
                    mock.patch("bvd.downloads.os.link", side_effect=link_side_effect),
                ]
                if mode in ("same_fs_renameat2", "xfs_renameat2"):
                    patches.append(mock.patch("bvd.downloads._rename_noreplace", side_effect=rename_exists))
                elif mode == "exclusive_copy":
                    patches.append(mock.patch("bvd.downloads._RENAMEAT2", None))
                    patches.append(mock.patch("bvd.downloads.os.open", side_effect=open_exists))

                with contextlib.ExitStack() as stack:
                    for p in patches:
                        stack.enter_context(p)
                    with self.assertRaises(FileExistsError) as ctx:
                        place_file(src, dl, "Clip")

                self.assertEqual(ctx.exception.errno, errno.EEXIST)
                self.assertEqual(attempts, cap)
                self.assertTrue(src.exists())
                self.assertEqual(src.read_bytes(), b"keep-source")
                self.assertEqual(list(dl.glob(".bvd-partial-*")), [])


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


class PipeLinesTest(unittest.TestCase):
    def test_bare_carriage_returns_end_lines_even_split_across_reads(self):
        from bvd.downloads import _iter_pipe_lines

        r, w = os.pipe()
        with os.fdopen(r, "rb", buffering=0) as stream:
            os.write(w, b"a\rb\nc\r")
            os.write(w, b"\nd")
            os.close(w)
            self.assertEqual(list(_iter_pipe_lines(stream)), ["a\n", "b\n", "c\n", "d"])
