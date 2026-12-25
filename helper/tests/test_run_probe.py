import contextlib
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from bvd.cookiefile import (
    build_cookie_jar as real_build_cookie_jar,
    write_cookie_file as real_write_cookie_file,
)
from bvd.hls import fetch_text as real_fetch_text
from bvd.netguard import clear_dns_cache
from bvd.probe import _parse_probe_stdout, is_same_site, run_probe, vimeo_player_url
from tests._http_harness import (
    make_get_handler,
    patch_dns,
    patch_loopback_connect,
    start_http_server,
    start_route_server,
    start_stalled_tcp_server,
)

FAKE = [sys.executable, str(Path(__file__).with_name("fake_ytdlp.py"))]
COOKIE = {"name": "sid", "value": "abc", "domain": ".example.com", "path": "/", "secure": True,
          "httpOnly": False, "hostOnly": False}
LIVE_PLAYLIST = "#EXTM3U\n#EXTINF:6.0,\na.ts\n"


def req(**kw):
    return {"url": "https://www.youtube.com/watch?v=abc", "kind": "site", "streamKind": None, "extractor": "Youtube",
            "referer": None, "headers": {}, "cookies": [COOKIE], "title": None, **kw}


class RunProbeTest(unittest.TestCase):
    def setUp(self):
        clear_dns_cache()
        self.addCleanup(clear_dns_cache)
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name) / "work"
        self.work.mkdir()
        self.log = Path(self._tmp.name) / "calls.log"
        # No real network in unit tests; tests that need a playlist patch fetch_text themselves.
        offline = mock.patch("bvd.probe.fetch_text", side_effect=OSError("no network in tests"))
        offline.start()
        self.addCleanup(offline.stop)
        offline_hls = mock.patch("bvd.probe.probe_hls", return_value=None)
        offline_hls.start()
        self.addCleanup(offline_hls.stop)
        dns = mock.patch(
            "bvd.netguard.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        )
        dns.start()
        self.addCleanup(dns.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def run_probe(self, mode, request, **kw):
        with mock.patch.dict(os.environ, {"FAKE_YTDLP_MODE": mode, "FAKE_YTDLP_LOG": str(self.log)}):
            return run_probe(request, self.work, FAKE, **kw)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_youtube_tries_without_cookies_first(self):
        reply = self.run_probe("probe-login", req())
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["useCookies"])
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--cookies", calls[0])
        self.assertIn("--cookies", calls[1])

    def test_youtube_public_skips_cookies(self):
        absent_work = Path(self._tmp.name) / "absent-work"
        with mock.patch("bvd.probe.write_cookie_file", side_effect=AssertionError("must not write cookie file")), \
             mock.patch.dict(os.environ, {"FAKE_YTDLP_MODE": "probe-ok", "FAKE_YTDLP_LOG": str(self.log)}):
            reply = run_probe(req(), absent_work, FAKE)
        self.assertTrue(reply["ok"])
        self.assertFalse(reply["info"]["useCookies"])
        self.assertFalse(absent_work.exists())
        self.assertEqual(len(self.calls()), 1)
        self.assertNotIn("--cookies", self.calls()[0])

    def test_youtube_login_retry_lazily_writes_and_unlinks_one_cookie_file(self):
        created: list[Path] = []
        modes: list[int] = []

        def spy_write(cookies, directory):
            path = real_write_cookie_file(cookies, directory)
            created.append(path)
            modes.append(path.stat().st_mode & 0o777)
            return path

        with mock.patch("bvd.probe.write_cookie_file", side_effect=spy_write):
            reply = self.run_probe("probe-login", req())
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["useCookies"])
        self.assertEqual(len(created), 1)
        self.assertEqual(modes, [0o600])
        self.assertFalse(created[0].exists())

    def test_other_sites_use_cookies(self):
        reply = self.run_probe("probe-ok", req(extractor="Vimeo", url="https://vimeo.com/1"))
        self.assertTrue(reply["info"]["useCookies"])
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("--cookies", self.calls()[0])

    def test_cookie_file_deleted(self):
        self.run_probe("probe-login", req())
        self.run_probe("probe-ok", req(extractor="Vimeo"))
        self.assertEqual(list(self.work.glob("cookies-*")), [])

    def test_drm_error_flagged(self):
        self.assertEqual(self.run_probe("probe-drm", req(extractor="Vimeo")),
                         {"ok": False, "error": "[generic] x: This video is DRM protected", "drm": True})

    def test_probe_timeout(self):
        self.assertEqual(self.run_probe("hang", req(), timeout=1),
                         {"ok": False, "error": "Timed out while checking this video", "drm": False})

    def test_probe_cancel_terminates_subprocess(self):
        pidfile = Path(self._tmp.name) / "probe.pid"
        cancel = threading.Event()
        result = {}

        def worker():
            with mock.patch.dict(os.environ, {"FAKE_YTDLP_MODE": "hang", "FAKE_YTDLP_LOG": str(self.log),
                                              "FAKE_YTDLP_PIDFILE": str(pidfile)}):
                result["reply"] = run_probe(req(), self.work, FAKE, timeout=30, cancel_event=cancel)

        t = threading.Thread(target=worker)
        t.start()
        deadline = time.monotonic() + 5
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(pidfile.exists(), "fake_ytdlp did not start")
        pid = int(pidfile.read_text())
        started = time.monotonic()
        cancel.set()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(result["reply"], {"ok": False, "error": "Probe cancelled", "drm": False, "cancelled": True})
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_probe_cancel_kills_sigterm_ignoring_child_and_unlinks_cookie(self):
        child_pidfile = Path(self._tmp.name) / "child.pid"
        child_code = (
            "import os, pathlib, signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"pathlib.Path({str(child_pidfile)!r}).write_text(str(os.getpid())); "
            "time.sleep(30)"
        )
        script = (
            "import os, signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: os._exit(0))\n"
            f"subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
            "time.sleep(30)\n"
        )
        cancel = threading.Event()
        result = {}

        def worker():
            result["reply"] = run_probe(
                req(extractor="Vimeo", url="https://vimeo.com/1"),
                self.work,
                [sys.executable, "-c", script],
                timeout=30,
                cancel_event=cancel,
            )

        with mock.patch("bvd.probe._KILL_GRACE_SECONDS", 0.2):
            t = threading.Thread(target=worker)
            t.start()
            deadline = time.monotonic() + 5
            while not child_pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(child_pidfile.exists(), "child script did not start")
            child_pid = int(child_pidfile.read_text())
            try:
                started = time.monotonic()
                cancel.set()
                t.join(timeout=5)
                elapsed = time.monotonic() - started
                self.assertFalse(t.is_alive(), "probe hung after cancel with SIGTERM-ignoring child")
                self.assertGreaterEqual(elapsed, 0.15)
                self.assertLess(elapsed, 2.0)
                self.assertEqual(
                    result["reply"],
                    {"ok": False, "error": "Probe cancelled", "drm": False, "cancelled": True},
                )
                self.assertEqual(list(self.work.glob("cookies-*")), [])
                wait_dead = time.monotonic() + 1.0
                while time.monotonic() < wait_dead:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.01)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child_pid, 9)

    def test_probe_timeout_kills_sigterm_ignoring_child_and_unlinks_cookie(self):
        child_pidfile = Path(self._tmp.name) / "child-timeout.pid"
        child_code = (
            "import os, pathlib, signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"pathlib.Path({str(child_pidfile)!r}).write_text(str(os.getpid())); "
            "time.sleep(30)"
        )
        script = (
            "import os, signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: os._exit(0))\n"
            f"subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
            "time.sleep(30)\n"
        )
        with mock.patch("bvd.probe._KILL_GRACE_SECONDS", 0.2):
            started = time.monotonic()
            reply = run_probe(
                req(extractor="Vimeo", url="https://vimeo.com/1"),
                self.work,
                [sys.executable, "-c", script],
                timeout=0.3,
            )
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.5)
        self.assertEqual(reply, {"ok": False, "error": "Timed out while checking this video", "drm": False})
        self.assertEqual(list(self.work.glob("cookies-*")), [])
        if child_pidfile.exists():
            child_pid = int(child_pidfile.read_text())
            try:
                wait_dead = time.monotonic() + 1.0
                while time.monotonic() < wait_dead:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.01)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child_pid, 9)

    def test_probe_cancel_bounds_pipe_drain_when_detached_child_holds_pipes(self):
        detached_pidfile = Path(self._tmp.name) / "detached.pid"
        script = (
            "import os, pathlib, signal, subprocess, sys, time\n"
            "child = subprocess.Popen([\n"
            "    sys.executable, '-c', 'import time; time.sleep(30)',\n"
            "], start_new_session=True)\n"
            f"pathlib.Path({str(detached_pidfile)!r}).write_text(str(child.pid))\n"
            "signal.signal(signal.SIGTERM, lambda *_: os._exit(0))\n"
            "time.sleep(30)\n"
        )
        cancel = threading.Event()
        result = {}

        def worker():
            result["reply"] = run_probe(
                req(extractor="Vimeo", url="https://vimeo.com/1"),
                self.work,
                [sys.executable, "-c", script],
                timeout=30,
                cancel_event=cancel,
            )

        with (
            mock.patch("bvd.probe._KILL_GRACE_SECONDS", 0.1),
            mock.patch("bvd.probe._PIPE_DRAIN_TIMEOUT_SECONDS", 0.2),
        ):
            t = threading.Thread(target=worker)
            t.start()
            deadline = time.monotonic() + 5
            while not detached_pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(detached_pidfile.exists(), "detached child did not start")
            detached_pid = int(detached_pidfile.read_text())
            try:
                started = time.monotonic()
                cancel.set()
                t.join(timeout=5)
                elapsed = time.monotonic() - started
                self.assertFalse(t.is_alive(), "probe hung on detached child holding pipes")
                self.assertLess(elapsed, 2.0)
                self.assertEqual(
                    result["reply"],
                    {"ok": False, "error": "Probe cancelled", "drm": False, "cancelled": True},
                )
                self.assertEqual(list(self.work.glob("cookies-*")), [])
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(detached_pid, 9)

    def test_reports_the_url_that_worked(self):
        reply = self.run_probe("probe-ok", req(extractor="Vimeo", url="https://vimeo.com/1", referer="https://blog/x"))
        self.assertEqual((reply["info"]["url"], reply["info"]["referer"]), ("https://vimeo.com/1", "https://blog/"))

    def test_vimeo_page_falls_back_to_player_url(self):
        reply = self.run_probe("probe-vimeo", req(extractor="Vimeo", url="https://vimeo.com/76979871"))
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["info"]["url"], "https://player.vimeo.com/video/76979871")
        self.assertEqual(reply["info"]["referer"], "https://vimeo.com/")
        calls = self.calls()
        self.assertEqual([c[-1] for c in calls], ["https://vimeo.com/76979871", "https://player.vimeo.com/video/76979871"])
        self.assertIn("https://vimeo.com/", calls[1])  # sanitized origin sent as --referer

    def test_vimeo_fallback_failure_reports_first_error(self):
        reply = self.run_probe("probe-drm", req(extractor="Vimeo", url="https://vimeo.com/76979871"))
        self.assertEqual(reply["error"], "[generic] x: This video is DRM protected")
        self.assertEqual(len(self.calls()), 2)

    def test_site_with_drm_hls_is_flagged(self):
        drm_playlist = '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://drm",KEYFORMAT="com.apple.streamingkeydelivery"\n#EXTINF:6.0,\na.mp4\n#EXT-X-ENDLIST\n'
        with mock.patch("bvd.probe.fetch_text", return_value=drm_playlist) as fetch:
            reply = self.run_probe("probe-ok", req(extractor="Vimeo", url="https://vimeo.com/1"))
        self.assertTrue(reply["info"]["drm"])
        self.assertFalse(reply["info"]["live"])
        self.assertEqual(fetch.call_args.args[0], "https://c/720.m3u8")

    def test_hls_live_detected(self):
        stream = req(kind="stream", streamKind="hls", extractor=None, url="https://c/master.m3u8", title="Tab")
        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            reply = self.run_probe("probe-ok", stream)
        self.assertTrue(reply["info"]["live"])
        self.assertEqual(reply["info"]["title"], "Tab")
        self.assertEqual(fetch.call_args.args[0], "https://c/720.m3u8")
        self.assertIsNotNone(fetch.call_args.args[2])

    def test_hls_child_url_cross_site_omits_cookies(self):
        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            reply = self.run_probe("probe-ok", req(extractor="Vimeo", url="https://vimeo.com/1"))
        self.assertTrue(reply["ok"])
        self.assertEqual(fetch.call_args.args[0], "https://c/720.m3u8")
        self.assertIsNone(fetch.call_args.args[2])

    def test_hls_child_url_same_site_subdomain_keeps_cookies(self):
        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            info = {"formats": [{"height": 720, "vcodec": "avc1", "protocol": "m3u8_native",
                                 "url": "https://cdn.bitfan.net/720.m3u8"}]}
            from bvd.probe import _add_hls_details
            summary = {"childUrls": ["https://cdn.bitfan.net/720.m3u8"], "live": False, "duration": None, "drm": False}
            cookie_file = self.work / "cookies-test.txt"
            _add_hls_details(summary, info, {"url": "https://www.bitfan.net/live/1", "kind": "stream"}, cookie_file)
        self.assertEqual(fetch.call_args.args[0], "https://cdn.bitfan.net/720.m3u8")
        self.assertEqual(fetch.call_args.args[2], cookie_file)

    def test_hls_child_url_psl_cross_site_omits_cookies_and_same_site_keeps_them(self):
        from bvd.probe import _add_hls_details
        cookie_file = self.work / "cookies-test.txt"

        for req_url, child_url in (
            ("https://attacker.github.io/master.m3u8", "https://victim.github.io/720.m3u8"),
            ("https://evil.com.pl/master.m3u8", "https://bank.com.pl/720.m3u8"),
            ("https://attacker.pages.dev/master.m3u8", "https://victim.pages.dev/720.m3u8"),
        ):
            with self.subTest(req_url=req_url, child_url=child_url):
                with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
                    info = {"formats": [{"height": 720, "vcodec": "avc1", "protocol": "m3u8_native", "url": child_url}]}
                    summary = {"childUrls": [child_url], "live": False, "duration": None, "drm": False}
                    _add_hls_details(summary, info, {"url": req_url, "kind": "stream"}, cookie_file)
                self.assertEqual(fetch.call_args.args[0], child_url)
                self.assertIsNone(fetch.call_args.args[2])

        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            child_url = "https://cdn.example.com.pl/720.m3u8"
            info = {"formats": [{"height": 720, "vcodec": "avc1", "protocol": "m3u8_native", "url": child_url}]}
            summary = {"childUrls": [child_url], "live": False, "duration": None, "drm": False}
            _add_hls_details(summary, info, {"url": "https://www.example.com.pl/watch", "kind": "stream"}, cookie_file)
        self.assertEqual(fetch.call_args.args[0], child_url)
        self.assertEqual(fetch.call_args.args[2], cookie_file)

    def test_rejects_non_public_urls_without_spawning_ytdlp(self):
        cases = (
            "http://127.0.0.1/video.m3u8",
            "http://[::1]/video.m3u8",
            "http://[::ffff:127.0.0.1]/video.m3u8",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/stream.m3u8",
            "http://172.16.0.1/stream.m3u8",
            "http://192.168.1.1/stream.m3u8",
            "http://[fc00::1]/stream.m3u8",
            "http://[fe80::1]/stream.m3u8",
            "file:///etc/passwd",
        )
        for url in cases:
            with self.subTest(url=url):
                reply = self.run_probe("probe-ok", req(url=url))
                self.assertFalse(reply["ok"])
                self.assertFalse(reply["drm"])
                self.assertIn("refusing", reply["error"])
        self.assertFalse(self.log.exists())

    def test_rejects_hostname_resolving_to_private_ip_without_spawning_ytdlp(self):
        with mock.patch("bvd.netguard.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 80))]):
            reply = self.run_probe("probe-ok", req(url="http://rebind.example/video.m3u8"))
        self.assertFalse(reply["ok"])
        self.assertIn("non-public", reply["error"])
        self.assertFalse(self.log.exists())

    def test_rejects_disallowed_headers_and_control_chars_without_spawning_ytdlp(self):
        cases = (
            req(headers={"X-Injected": "val\r\nX-Extra: 1"}),
            req(referer="https://vimeo.com/page\r\nX-Ref: 1"),
            req(headers={"Origin": "https://vimeo.com\x00"}),
        )
        for bad_req in cases:
            with self.subTest(bad_req=bad_req):
                reply = self.run_probe("probe-ok", bad_req)
                self.assertFalse(reply["ok"])
                self.assertFalse(reply["drm"])
        self.assertFalse(self.log.exists())

    def test_hls_details_validates_and_canonicalizes_headers(self):
        from bvd.probe import _add_hls_details

        info = {"formats": [{"height": 720, "vcodec": "avc1", "protocol": "m3u8_native",
                             "url": "https://cdn.bitfan.net/720.m3u8"}]}
        summary = {"childUrls": ["https://cdn.bitfan.net/720.m3u8"], "live": False, "duration": None, "drm": False}

        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            _add_hls_details(
                summary,
                info,
                {
                    "url": "https://www.bitfan.net/live/1",
                    "kind": "stream",
                    "headers": {"origin": "https://bitfan.net", "user-agent": "UA"},
                    "referer": "https://www.bitfan.net/live/1",
                },
                None,
            )
        self.assertEqual(
            fetch.call_args.args[1],
            {"Origin": "https://bitfan.net", "User-Agent": "UA", "Referer": "https://www.bitfan.net/"},
        )

        with mock.patch("bvd.probe.fetch_text") as fetch:
            _add_hls_details(
                summary,
                info,
                {
                    "url": "https://www.bitfan.net/live/1",
                    "kind": "stream",
                    "headers": {"X-Injected": "1"},
                    "referer": "https://www.bitfan.net/live/1",
                },
                None,
            )
        fetch.assert_not_called()

        with mock.patch("bvd.probe.fetch_text") as fetch:
            _add_hls_details(
                summary,
                info,
                {
                    "url": "https://www.bitfan.net/live/1",
                    "kind": "stream",
                    "headers": {},
                    "referer": "https://www.bitfan.net/live/1\r\nX-Ref: 1",
                },
                None,
            )
        fetch.assert_not_called()

    def test_hls_details_skips_non_public_format_url(self):
        with mock.patch("bvd.probe.fetch_text") as fetch, \
             mock.patch("bvd.netguard.socket.getaddrinfo",
                        side_effect=lambda host, port, **_kw: [(2, 1, 6, "", ("127.0.0.1" if host == "c" else "93.184.216.34", port))]):
            reply = self.run_probe("probe-ok", req(extractor="Vimeo", url="https://vimeo.com/1"))
        self.assertTrue(reply["ok"])
        fetch.assert_not_called()

    def test_mixed_protocol_site_probe_skips_hls_fetch(self):
        mixed_info = {
            "title": "Clip",
            "extractor_key": "Youtube",
            "duration": 60,
            "formats": [
                {"height": 720, "vcodec": "avc1", "protocol": "https", "url": "https://cdn.example/720.mp4"},
                {"height": 720, "vcodec": "avc1", "protocol": "m3u8_native", "url": "https://cdn.example/720.m3u8"},
            ],
        }
        with mock.patch("bvd.probe._ytdlp_json", return_value=(mixed_info, "")), \
             mock.patch("bvd.probe.fetch_text") as fetch, \
             mock.patch("bvd.probe.validate_public_url", return_value=("93.184.216.34",)) as validate_url:
            reply = run_probe(req(url="https://www.youtube.com/watch?v=abc"), self.work, FAKE)
        self.assertTrue(reply["ok"])
        self.assertFalse(reply["info"]["drm"])
        self.assertEqual(reply["info"]["childUrls"], ["https://cdn.example/720.m3u8"])
        fetch.assert_not_called()
        validate_url.assert_called_once_with("https://www.youtube.com/watch?v=abc")

    def test_already_drm_site_probe_skips_hls_fetch(self):
        drm_info = {
            "title": "Protected",
            "extractor_key": "Vimeo",
            "duration": 60,
            "formats": [
                {"height": 720, "vcodec": "avc1", "protocol": "m3u8_native",
                 "url": "https://cdn.example/720.m3u8", "has_drm": True},
            ],
        }
        with mock.patch("bvd.probe._ytdlp_json", return_value=(drm_info, "")), \
             mock.patch("bvd.probe.fetch_text") as fetch, \
             mock.patch("bvd.probe.validate_public_url", return_value=("93.184.216.34",)) as validate_url:
            reply = run_probe(req(extractor="Vimeo", url="https://vimeo.com/1"), self.work, FAKE)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["drm"])
        fetch.assert_not_called()
        validate_url.assert_called_once_with("https://vimeo.com/1")

    def test_hls_only_heightless_site_probe_still_checks_drm(self):
        audio_only_info = {
            "title": "Audio HLS",
            "extractor_key": "Vimeo",
            "duration": 60,
            "formats": [
                {"vcodec": "none", "protocol": "m3u8_native", "url": "https://cdn.example/audio.m3u8"},
            ],
        }
        drm_playlist = '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://drm",KEYFORMAT="com.apple.streamingkeydelivery"\n#EXTINF:6.0,\na.mp4\n#EXT-X-ENDLIST\n'
        with mock.patch("bvd.probe._ytdlp_json", return_value=(audio_only_info, "")), \
             mock.patch("bvd.probe.fetch_text", return_value=drm_playlist) as fetch:
            reply = run_probe(req(extractor="Vimeo", url="https://vimeo.com/1"), self.work, FAKE)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["drm"])
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], "https://cdn.example/audio.m3u8")

    def test_stream_probe_fetches_when_missing_live_or_duration_and_skips_when_complete(self):
        mixed_info = {
            "title": "Stream",
            "formats": [
                {"height": 720, "vcodec": "avc1", "protocol": "https", "url": "https://cdn.example/720.mp4"},
                {"height": 720, "vcodec": "avc1", "protocol": "m3u8_native", "url": "https://cdn.example/720.m3u8"},
            ],
        }
        stream_req = req(kind="stream", streamKind="hls", extractor=None, url="https://cdn.example/master.m3u8")
        with mock.patch("bvd.probe._ytdlp_json", return_value=(mixed_info, "")), \
             mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            reply = run_probe(stream_req, self.work, FAKE)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["live"])
        fetch.assert_called_once()

        complete_info = {**mixed_info, "is_live": True, "duration": 120}
        with mock.patch("bvd.probe._ytdlp_json", return_value=(complete_info, "")), \
             mock.patch("bvd.probe.fetch_text") as fetch:
            reply = run_probe(stream_req, self.work, FAKE)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["live"])
        self.assertEqual(reply["info"]["duration"], 120)
        fetch.assert_not_called()

    def test_cancelled_probe_raises_before_hls_guard(self):
        from bvd.probe import _Cancelled, _add_hls_details

        cancel = threading.Event()
        cancel.set()
        mixed_info = {
            "formats": [
                {"height": 720, "vcodec": "avc1", "protocol": "https", "url": "https://cdn.example/720.mp4"},
                {"height": 720, "vcodec": "avc1", "protocol": "m3u8_native", "url": "https://cdn.example/720.m3u8"},
            ],
        }
        summary = {"childUrls": ["https://cdn.example/720.m3u8"], "live": False, "duration": 60, "drm": False}
        with self.assertRaises(_Cancelled):
            _add_hls_details(summary, mixed_info, {"url": "https://www.youtube.com/watch?v=abc", "kind": "site"},
                             None, cancel_event=cancel)

    def test_probe_passes_proxy_only_via_env(self):
        proxy = "http://bvd:testsecret@127.0.0.1:44444"
        seen_env = {}
        real_popen = __import__("subprocess").Popen

        def spy_popen(cmd, *args, **kwargs):
            seen_env.update(kwargs.get("env") or {})
            return real_popen(cmd, *args, **kwargs)

        with mock.patch("bvd.probe.subprocess.Popen", side_effect=spy_popen):
            reply = self.run_probe("probe-ok", req(extractor="Vimeo", url="https://vimeo.com/1"), proxy_url=proxy)
        self.assertTrue(reply["ok"])
        call = self.calls()[0]
        self.assertIn("--ignore-config", call)
        self.assertNotIn("--proxy", call)
        self.assertFalse(any("testsecret" in arg or proxy in arg for arg in call))
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            self.assertEqual(seen_env.get(key), proxy)
        self.assertEqual(seen_env.get("NO_PROXY"), "")
        self.assertEqual(seen_env.get("no_proxy"), "")

    def test_hls_probe_runs_single_dns_lookup_per_unique_url(self):
        port = start_http_server(self, make_get_handler(LIVE_PLAYLIST.encode("utf-8")))

        # Direct HLS probe: req["url"] == selected playlist URL -> 1 DNS lookup total.
        direct_lookups = []

        direct_req = req(kind="stream", streamKind="hls", extractor=None,
                         url=f"http://stream.example:{port}/live.m3u8", cookies=[])
        with mock.patch("bvd.probe.fetch_text", side_effect=real_fetch_text), \
             mock.patch("bvd.probe._ytdlp_json", return_value=({"title": "Live", "formats": []}, "")), \
             patch_dns(default_ip="93.184.216.34", recorded_hosts=direct_lookups), \
             patch_loopback_connect(port):
            reply = run_probe(direct_req, self.work, FAKE)

        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["live"])
        self.assertEqual(direct_lookups, ["stream.example"])

        # Child-URL HLS probe: 2 distinct URLs -> 2 DNS lookups total (1 per unique URL).
        child_lookups = []

        child_info = {
            "title": "Clip",
            "formats": [{"height": 720, "vcodec": "avc1", "protocol": "m3u8_native",
                         "url": f"http://cdn.example:{port}/720.m3u8"}],
        }
        child_req = req(kind="stream", streamKind="hls", extractor=None,
                        url="http://site.example/watch", cookies=[])
        with mock.patch("bvd.probe.fetch_text", side_effect=real_fetch_text), \
             mock.patch("bvd.probe._ytdlp_json", return_value=(child_info, "")), \
             patch_dns(default_ip="93.184.216.34", recorded_hosts=child_lookups), \
             patch_loopback_connect(port):
            reply = run_probe(child_req, self.work, FAKE)

        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["live"])
        self.assertEqual(child_lookups, ["site.example", "cdn.example"])

    def test_probe_cancel_interrupts_stalled_hls_fetch(self):
        port, accepted, release = start_stalled_tcp_server(self)

        cancel = threading.Event()
        result = {}
        stream_req = req(kind="stream", streamKind="hls", extractor=None,
                         url=f"http://stalled.example:{port}/live.m3u8", cookies=[])

        def worker():
            result["reply"] = run_probe(stream_req, self.work, FAKE, timeout=30, cancel_event=cancel)

        with mock.patch("bvd.probe.fetch_text", side_effect=real_fetch_text), \
             mock.patch("bvd.probe._ytdlp_json", return_value=({"title": "Live", "formats": []}, "")), \
             patch_dns(default_ip="93.184.216.34"), \
             patch_loopback_connect(port):
            t = threading.Thread(target=worker)
            t.start()
            self.assertTrue(accepted.wait(timeout=2.0), "server did not accept HLS connection")
            started = time.monotonic()
            cancel.set()
            t.join(timeout=2.0)
            elapsed = time.monotonic() - started
            release.set()

        self.assertFalse(t.is_alive())
        self.assertLess(elapsed, 0.2)
        self.assertEqual(result["reply"], {"ok": False, "error": "Probe cancelled", "drm": False, "cancelled": True})

    def test_single_video_probe_summary(self):
        reply = self.run_probe("probe-ok", req())
        self.assertTrue(reply["ok"])
        self.assertFalse(reply["info"]["isPlaylist"])
        self.assertEqual(reply["info"]["title"], "Clip")
        self.assertEqual(reply["info"]["extractor"], "Youtube")
        self.assertEqual(reply["info"]["duration"], 60)
        self.assertEqual(reply["info"]["heights"], [720])
        self.assertEqual(reply["info"]["childUrls"], ["https://c/720.m3u8"])

    def test_playlist_probe_takes_precedence_over_entry_line(self):
        reply = self.run_probe("probe-playlist", req(url="https://www.youtube.com/playlist?list=PL123"))
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["isPlaylist"])
        self.assertEqual(reply["info"]["title"], "My Playlist")
        self.assertEqual(reply["info"]["extractor"], "YoutubeTab")

    def test_empty_and_null_formats_probe(self):
        for mode in ("probe-empty-formats", "probe-null-formats"):
            with self.subTest(mode=mode):
                reply = self.run_probe(mode, req())
                self.assertTrue(reply["ok"])
                self.assertEqual(reply["info"]["title"], "Clip")
                self.assertEqual(reply["info"]["heights"], [])
                self.assertFalse(reply["info"]["drm"])
                self.assertEqual(reply["info"]["childUrls"], [])

    def test_unreadable_probe_stdout_returns_error(self):
        reply = self.run_probe("probe-unreadable", req())
        self.assertEqual(reply, {"ok": False, "error": "yt-dlp returned unreadable output", "drm": False})

    def test_run_probe_sanitizes_referer_in_summary_and_ytdlp_cmd(self):
        # Same-origin strips credentials and fragment while keeping path/query.
        reply = self.run_probe(
            "probe-ok",
            req(
                extractor="Vimeo",
                url="https://vimeo.com/1",
                referer="https://user:pass@vimeo.com:443/watch?k=v#frag",
            ),
        )
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["info"]["referer"], "https://vimeo.com/watch?k=v")
        self.assertIn("https://vimeo.com/watch?k=v", self.calls()[-1])

        # Local or HTTPS->HTTP downgrade drops Referer from command and summary.
        reply_local = self.run_probe(
            "probe-ok",
            req(extractor="Vimeo", url="https://vimeo.com/1", referer="http://127.0.0.1:8080/secret"),
        )
        self.assertTrue(reply_local["ok"])
        self.assertIsNone(reply_local["info"]["referer"])
        self.assertNotIn("--referer", self.calls()[-1])

        reply_downgrade = self.run_probe(
            "probe-ok",
            req(extractor="Vimeo", url="http://example.com/video", referer="https://example.com/private"),
        )
        self.assertTrue(reply_downgrade["ok"])
        self.assertIsNone(reply_downgrade["info"]["referer"])
        self.assertNotIn("--referer", self.calls()[-1])

    def test_hls_details_drops_downgraded_referer_and_preserves_same_origin_sanitized(self):
        from bvd.probe import _add_hls_details

        # HTTPS referer targeting HTTP child playlist -> Referer omitted.
        info_http = {"formats": [{"height": 720, "vcodec": "avc1", "protocol": "m3u8_native",
                                  "url": "http://cdn.bitfan.net/720.m3u8"}]}
        summary_http = {"childUrls": ["http://cdn.bitfan.net/720.m3u8"], "live": False, "duration": None, "drm": False}
        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            _add_hls_details(
                summary_http,
                info_http,
                {"url": "https://www.bitfan.net/live/1", "kind": "stream", "referer": "https://www.bitfan.net/live/1"},
                None,
            )
        self.assertNotIn("Referer", fetch.call_args.args[1])

        # Same-origin child playlist -> strips userinfo and fragment, keeps path/query.
        info_same = {"formats": [{"height": 720, "vcodec": "avc1", "protocol": "m3u8_native",
                                  "url": "https://www.bitfan.net/hls/720.m3u8"}]}
        summary_same = {"childUrls": ["https://www.bitfan.net/hls/720.m3u8"], "live": False, "duration": None, "drm": False}
        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            _add_hls_details(
                summary_same,
                info_same,
                {
                    "url": "https://www.bitfan.net/live/1",
                    "kind": "stream",
                    "referer": "https://user:pass@www.bitfan.net/live/1?t=9#frag",
                },
                None,
            )
        self.assertEqual(fetch.call_args.args[1]["Referer"], "https://www.bitfan.net/live/1?t=9")

    def test_hls_details_sends_captured_headers_to_child_playlists_unchanged(self):
        # The page's player requests variants itself, with the page's Referer and Origin, on any
        # host: they aren't redirects, so nothing is reduced or dropped (see probe_hls).
        from bvd.probe import _add_hls_details

        marker_referer = "https://origin-a.test/private/watch?token=INERT_MARKER_TOKEN"
        marker_origin = "https://origin-a.test"
        captured = {"Referer": marker_referer, "Origin": marker_origin, "User-Agent": "UA/1"}

        # Cross-origin HTTPS->HTTP child.
        info_http = {"formats": [{"height": 720, "vcodec": "avc1", "protocol": "m3u8_native",
                                  "url": "http://origin-b.test/child.m3u8"}]}
        summary_http = {"childUrls": ["http://origin-b.test/child.m3u8"], "live": False, "duration": None, "drm": False}
        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            _add_hls_details(
                summary_http,
                info_http,
                {"url": "https://origin-a.test/master.m3u8", "kind": "stream", "headers": captured},
                None,
            )
        self.assertEqual(fetch.call_args.args[1], captured)

        # Cross-origin HTTPS->HTTPS child.
        info_https = {"formats": [{"height": 720, "vcodec": "avc1", "protocol": "m3u8_native",
                                   "url": "https://origin-b.test/child.m3u8"}]}
        summary_https = {"childUrls": ["https://origin-b.test/child.m3u8"], "live": False, "duration": None, "drm": False}
        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            _add_hls_details(
                summary_https,
                info_https,
                {"url": "https://origin-a.test/master.m3u8", "kind": "stream", "headers": captured},
                None,
            )
        self.assertEqual(fetch.call_args.args[1], captured)

        # Same-origin child.
        info_same = {"formats": [{"height": 720, "vcodec": "avc1", "protocol": "m3u8_native",
                                  "url": "https://origin-a.test/child.m3u8"}]}
        summary_same = {"childUrls": ["https://origin-a.test/child.m3u8"], "live": False, "duration": None, "drm": False}
        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            _add_hls_details(
                summary_same,
                info_same,
                {"url": "https://origin-a.test/master.m3u8", "kind": "stream", "headers": captured},
                None,
            )
        self.assertEqual(fetch.call_args.args[1], captured)

    def test_vimeo_fallback_sanitizes_captured_referer_and_drops_origin(self):
        reply = self.run_probe(
            "probe-vimeo",
            req(
                extractor="Vimeo",
                url="https://vimeo.com/76979871",
                headers={
                    "Referer": "https://vimeo.com/private/76979871?token=INERT_MARKER_TOKEN",
                    "Origin": "https://vimeo.com",
                    "User-Agent": "UA/1",
                },
            ),
        )
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["info"]["url"], "https://player.vimeo.com/video/76979871")
        self.assertEqual(reply["info"]["referer"], "https://vimeo.com/")
        fallback_cmd = self.calls()[1]
        self.assertIn("https://vimeo.com/", fallback_cmd)
        self.assertFalse(any("INERT_MARKER_TOKEN" in arg for arg in fallback_cmd))
        self.assertFalse(any(arg.startswith("Origin:") for arg in fallback_cmd))
        self.assertIn("User-Agent:UA/1", fallback_cmd)

    def test_youtube_login_retry_receives_remaining_budget_and_skips_when_exhausted(self):
        now = [100.0]
        seen_timeouts: list[float] = []

        def fake_ytdlp(cmd, timeout, cancel_event=None, *, proxy_url=None):
            seen_timeouts.append(timeout)
            if len(seen_timeouts) == 1:
                now[0] += 3.2
                return None, "ERROR: Sign in to confirm your age"
            return {"title": "Clip", "extractor_key": "Youtube", "formats": []}, ""

        with mock.patch("bvd.probe.time.monotonic", side_effect=lambda: now[0]), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=fake_ytdlp):
            reply = run_probe(req(), self.work, FAKE, timeout=5.0, proxy_url="http://127.0.0.1:1")

        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["useCookies"])
        self.assertEqual(len(seen_timeouts), 2)
        self.assertAlmostEqual(seen_timeouts[0], 5.0)
        self.assertAlmostEqual(seen_timeouts[1], 1.8)

        # When the first attempt exhausts the deadline, skip writing cookies and spawning the retry.
        now = [200.0]
        seen_timeouts.clear()

        def exhausting_ytdlp(cmd, timeout, cancel_event=None, *, proxy_url=None):
            seen_timeouts.append(timeout)
            now[0] += 5.0
            return None, "ERROR: Sign in to confirm your age"

        with mock.patch("bvd.probe.time.monotonic", side_effect=lambda: now[0]), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=exhausting_ytdlp), \
             mock.patch("bvd.probe.write_cookie_file", side_effect=AssertionError("must not write cookie file")):
            reply = run_probe(req(), self.work, FAKE, timeout=5.0, proxy_url="http://127.0.0.1:1")

        self.assertEqual(reply, {"ok": False, "error": "Timed out while checking this video", "drm": False})
        self.assertEqual(seen_timeouts, [5.0])

    def test_vimeo_fallback_receives_remaining_budget_and_skips_when_exhausted(self):
        vimeo_req = req(extractor="Vimeo", url="https://vimeo.com/76979871")
        now = [100.0]
        seen_timeouts: list[float] = []

        def fake_ytdlp(cmd, timeout, cancel_event=None, *, proxy_url=None):
            seen_timeouts.append(timeout)
            if len(seen_timeouts) == 1:
                now[0] += 3.5
                return None, "ERROR: Unable to extract"
            return {"title": "Clip", "extractor_key": "Vimeo", "formats": []}, ""

        with mock.patch("bvd.probe.time.monotonic", side_effect=lambda: now[0]), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=fake_ytdlp):
            reply = run_probe(vimeo_req, self.work, FAKE, timeout=5.0, proxy_url="http://127.0.0.1:1")

        self.assertTrue(reply["ok"])
        self.assertEqual(reply["info"]["url"], "https://player.vimeo.com/video/76979871")
        self.assertEqual(len(seen_timeouts), 2)
        self.assertAlmostEqual(seen_timeouts[0], 5.0)
        self.assertAlmostEqual(seen_timeouts[1], 1.5)

        # When the primary attempt exhausts the deadline, skip spawning the fallback subprocess.
        now = [200.0]
        seen_timeouts.clear()

        def exhausting_ytdlp(cmd, timeout, cancel_event=None, *, proxy_url=None):
            seen_timeouts.append(timeout)
            now[0] += 5.5
            return None, "ERROR: Unable to extract"

        with mock.patch("bvd.probe.time.monotonic", side_effect=lambda: now[0]), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=exhausting_ytdlp):
            reply = run_probe(vimeo_req, self.work, FAKE, timeout=5.0, proxy_url="http://127.0.0.1:1")

        self.assertEqual(reply, {"ok": False, "error": "Timed out while checking this video", "drm": False})
        self.assertEqual(seen_timeouts, [5.0])

    def test_add_hls_details_bounds_fetch_text_timeout_and_returns_early_when_exhausted(self):
        from bvd.probe import _add_hls_details

        hls_info = {
            "title": "Clip",
            "extractor_key": "Vimeo",
            "duration": 60,
            "formats": [
                {"height": 720, "vcodec": "avc1", "protocol": "m3u8_native", "url": "https://c/720.m3u8"},
            ],
        }
        vimeo_req = req(extractor="Vimeo", url="https://vimeo.com/1")

        # Remaining budget < 15s is passed directly to fetch_text.
        now = [100.0]

        def slow_ytdlp(cmd, timeout, cancel_event=None, *, proxy_url=None):
            now[0] += 2.75
            return hls_info, ""

        with mock.patch("bvd.probe.time.monotonic", side_effect=lambda: now[0]), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=slow_ytdlp), \
             mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            reply = run_probe(vimeo_req, self.work, FAKE, timeout=4.0, proxy_url="http://127.0.0.1:1")

        self.assertTrue(reply["ok"])
        fetch.assert_called_once()
        self.assertAlmostEqual(fetch.call_args.kwargs["timeout"], 1.25)

        # Remaining budget > 15s preserves the 15s cap on playlist fetches.
        now = [200.0]

        def fast_ytdlp(cmd, timeout, cancel_event=None, *, proxy_url=None):
            now[0] += 1.0
            return hls_info, ""

        with mock.patch("bvd.probe.time.monotonic", side_effect=lambda: now[0]), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=fast_ytdlp), \
             mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            reply = run_probe(vimeo_req, self.work, FAKE, timeout=30.0, proxy_url="http://127.0.0.1:1")

        self.assertTrue(reply["ok"])
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.kwargs["timeout"], 15)

        # Exhausted deadline skips fetch_text while returning the valid probe summary.
        now = [300.0]

        def deadline_ytdlp(cmd, timeout, cancel_event=None, *, proxy_url=None):
            now[0] += 4.0
            return hls_info, ""

        with mock.patch("bvd.probe.time.monotonic", side_effect=lambda: now[0]), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=deadline_ytdlp), \
             mock.patch("bvd.probe.fetch_text", side_effect=AssertionError("fetch_text must not run")) as fetch:
            reply = run_probe(vimeo_req, self.work, FAKE, timeout=4.0, proxy_url="http://127.0.0.1:1")

        self.assertTrue(reply["ok"])
        self.assertEqual(reply["info"]["title"], "Clip")
        fetch.assert_not_called()

        # TimeoutError inside fetch_text is caught and returns the probe summary cleanly.
        now = [400.0]

        def half_budget_ytdlp(cmd, timeout, cancel_event=None, *, proxy_url=None):
            now[0] += 2.0
            return hls_info, ""

        with mock.patch("bvd.probe.time.monotonic", side_effect=lambda: now[0]), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=half_budget_ytdlp), \
             mock.patch("bvd.probe.fetch_text", side_effect=TimeoutError("timed out")) as fetch:
            reply = run_probe(vimeo_req, self.work, FAKE, timeout=4.0, proxy_url="http://127.0.0.1:1")

        self.assertTrue(reply["ok"])
        self.assertEqual(reply["info"]["title"], "Clip")
        fetch.assert_called_once()
        self.assertAlmostEqual(fetch.call_args.kwargs["timeout"], 2.0)

        # Direct callers omitting timeout preserve default fetch_text behavior.
        summary = {"childUrls": ["https://c/720.m3u8"], "live": False, "duration": 60, "drm": False}
        with mock.patch("bvd.probe.fetch_text", return_value=LIVE_PLAYLIST) as fetch:
            _add_hls_details(summary, hls_info, vimeo_req, None)
        fetch.assert_called_once()
        self.assertNotIn("timeout", fetch.call_args.kwargs)


class ParseProbeStdoutTest(unittest.TestCase):
    def test_parses_video_and_filters_non_dict_formats(self):
        stdout = 'noise line\nBVD-PROBE {"title": "Clip"} [{"height": 720, "vcodec": "avc1"}, null, "bad"]\n'
        parsed = _parse_probe_stdout(stdout)
        self.assertEqual(parsed, {"title": "Clip", "formats": [{"height": 720, "vcodec": "avc1"}]})

    def test_coerces_null_or_missing_formats_to_empty_list(self):
        self.assertEqual(_parse_probe_stdout('BVD-PROBE {"title": "A"} null\n'), {"title": "A", "formats": []})
        self.assertEqual(_parse_probe_stdout('BVD-PROBE {"title": "B"}\n'), {"title": "B", "formats": []})
        # yt-dlp's placeholder for a missing field is not JSON.
        self.assertEqual(_parse_probe_stdout('BVD-PROBE {"title": "C"} NA\n'), {"title": "C", "formats": []})

    def test_playlist_line_sets_type_and_overrides_video_line(self):
        stdout = 'BVD-PROBE {"title": "Entry 1"} []\nBVD-PROBE-PLAYLIST {"title": "List"}\n'
        parsed = _parse_probe_stdout(stdout)
        self.assertEqual(parsed, {"title": "List", "_type": "playlist"})

    def test_returns_none_on_unreadable_or_malformed_stdout(self):
        self.assertIsNone(_parse_probe_stdout(""))
        self.assertIsNone(_parse_probe_stdout("BVD-PROBE {broken json\n"))
        self.assertIsNone(_parse_probe_stdout("BVD-PROBE [1, 2, 3]\n"))
        self.assertIsNone(_parse_probe_stdout("BVD-PROBE-PLAYLIST \"not-a-dict\"\n"))


class IsSameSiteTest(unittest.TestCase):
    def test_same_site_and_cross_site(self):
        self.assertTrue(is_same_site("https://www.bitfan.net/live/1", "https://cdn.bitfan.net/a.m3u8"))
        self.assertTrue(is_same_site("https://www.foo.co.uk/a", "https://cdn.foo.co.uk/b"))
        self.assertTrue(is_same_site("http://127.0.0.1:8000/a", "http://127.0.0.1:9000/b"))
        self.assertTrue(is_same_site("http://localhost:8000/a", "http://localhost:9000/b"))
        self.assertTrue(is_same_site("http://[::1]:8000/a", "http://[::1]:9000/b"))

        self.assertFalse(is_same_site("http://www.bitfan.net/live/1", "https://cdn.bitfan.net/a.m3u8"))
        self.assertFalse(is_same_site("https://vimeo.com/1", "https://c/720.m3u8"))
        self.assertFalse(is_same_site("https://foo.co.uk/a", "https://bar.co.uk/b"))
        self.assertFalse(is_same_site("http://127.0.0.1/a", "http://127.0.0.2/b"))
        self.assertFalse(is_same_site("https://attacker.example/", "http://127.0.0.1:8080/protected.m3u8"))
        self.assertFalse(is_same_site(None, "https://bitfan.net/a"))
        self.assertFalse(is_same_site("file:///etc/passwd", "file:///etc/hosts"))

    def test_psl_private_icann_wildcards_exceptions_bare_and_idn(self):
        # Private hosting suffixes
        self.assertFalse(is_same_site("https://attacker.github.io/master.m3u8", "https://victim.github.io/720.m3u8"))
        self.assertTrue(is_same_site("https://a.victim.github.io/master.m3u8", "https://b.victim.github.io/720.m3u8"))
        self.assertFalse(is_same_site("https://attacker.pages.dev/a", "https://victim.pages.dev/b"))
        self.assertTrue(is_same_site("https://www.victim.pages.dev/a", "https://cdn.victim.pages.dev/b"))
        self.assertFalse(is_same_site("https://attacker.netlify.app/a", "https://victim.netlify.app/b"))
        self.assertFalse(is_same_site("https://attacker.herokuapp.com/a", "https://victim.herokuapp.com/b"))

        # Unlisted ICANN ccSLDs
        self.assertFalse(is_same_site("https://evil.com.pl/master.m3u8", "https://bank.com.pl/720.m3u8"))
        self.assertTrue(is_same_site("https://www.example.com.pl/watch", "https://cdn.example.com.pl/720.m3u8"))
        self.assertFalse(is_same_site("https://evil.co.th/a", "https://bank.co.th/b"))
        self.assertTrue(is_same_site("https://www.example.co.th/a", "https://cdn.example.co.th/b"))

        # Wildcard (*.ck, *.kawasaki.jp) and exception (!www.ck, !city.kawasaki.jp) rules
        self.assertFalse(is_same_site("https://a.foo.ck/x", "https://b.foo.ck/y"))
        self.assertTrue(is_same_site("https://sub1.a.foo.ck/x", "https://sub2.a.foo.ck/y"))
        self.assertTrue(is_same_site("https://www.ck/x", "https://sub.www.ck/y"))
        self.assertTrue(is_same_site("https://a.www.ck/x", "https://b.www.ck/y"))
        self.assertFalse(is_same_site("https://www.ck/x", "https://other.ck/y"))
        self.assertFalse(is_same_site("https://a.other.kawasaki.jp/x", "https://b.other.kawasaki.jp/y"))
        self.assertTrue(is_same_site("https://city.kawasaki.jp/x", "https://cdn.city.kawasaki.jp/y"))

        # Bare public suffixes never match any other host
        self.assertFalse(is_same_site("https://github.io/a", "https://attacker.github.io/b"))
        self.assertFalse(is_same_site("https://co.uk/a", "https://foo.co.uk/b"))
        self.assertFalse(is_same_site("https://github.io/a", "https://co.uk/b"))
        self.assertFalse(is_same_site("https://foo.ck/a", "https://a.foo.ck/b"))
        self.assertFalse(is_same_site("https://foo.ck/a", "https://bar.ck/b"))
        self.assertTrue(is_same_site("https://github.io/a", "https://github.io/b"))

        # IDN / punycode normalization and trailing dots
        self.assertTrue(is_same_site("https://a.食狮.公司.cn/x", "https://b.食狮.公司.cn/y"))
        self.assertTrue(is_same_site("https://a.食狮.公司.cn/x", "https://b.xn--85x722f.xn--55qx5d.cn./y"))
        self.assertFalse(is_same_site("https://evil.公司.cn/x", "https://bank.公司.cn/y"))
        self.assertFalse(is_same_site("https://ATTACKER.GITHUB.IO./page", "https://victim.github.io/video.m3u8"))


class VimeoPlayerUrlTest(unittest.TestCase):
    def test_rewrites(self):
        cases = {
            "https://vimeo.com/76979871": "https://player.vimeo.com/video/76979871",
            "https://www.vimeo.com/123?share=copy": "https://player.vimeo.com/video/123",
            "https://vimeo.com/123456/abcdef1234": "https://player.vimeo.com/video/123456?h=abcdef1234",
            "https://vimeo.com/channels/staffpicks/76979871": "https://player.vimeo.com/video/76979871",
            "https://player.vimeo.com/video/1": None,
            "https://vimeo.com/channels/staffpicks": None,
            "https://www.youtube.com/watch?v=abc": None,
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(vimeo_player_url(url), expected)


class HlsFastPathProbeTest(unittest.TestCase):
    def setUp(self):
        clear_dns_cache()
        self.addCleanup(clear_dns_cache)
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name) / "work"
        self.work.mkdir()
        self.log = Path(self._tmp.name) / "calls.log"

    def tearDown(self):
        self._tmp.cleanup()

    def test_direct_media_hls_probe_single_request_zero_subprocesses_and_no_proxy(self):
        vod = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\na.ts\n#EXTINF:4.5,\nb.ts\n#EXT-X-ENDLIST\n"
        port, hits = start_route_server(self, {"/stream.m3u8": (200, {}, vod.encode())})
        url = f"http://93.184.216.34:{port}/stream.m3u8"
        stream_req = req(
            kind="stream",
            streamKind="hls",
            extractor=None,
            url=url,
            title="Live Tab",
            referer="https://page.example/watch",
            cookies=[],
        )

        with patch_loopback_connect(port), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=AssertionError("yt-dlp must not be spawned")), \
             mock.patch("bvd.probe.SSRFGuardProxy", side_effect=AssertionError("proxy must not be started")):
            reply = run_probe(stream_req, self.work, FAKE)

        self.assertEqual(hits, ["/stream.m3u8"])
        self.assertEqual(reply, {
            "ok": True,
            "info": {
                "isPlaylist": False,
                "title": "Live Tab",
                "thumbnail": None,
                "duration": 10.5,
                "extractor": "Generic",
                "live": False,
                "drm": False,
                "heights": [],
                "childUrls": [url],
                "useCookies": False,
                "url": url,
                "referer": None,
            },
        })

    def test_master_hls_probe_resolves_after_redirect_zero_subprocesses_and_no_proxy(self):
        master = (
            b"#EXTM3U\n"
            b"#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            b"720.m3u8\n"
            b"#EXT-X-STREAM-INF:BANDWIDTH=2500,RESOLUTION=1920x1080\n"
            b"1080.m3u8\n"
        )
        routes = {}
        port, hits = start_route_server(self, routes)
        routes["/entry.m3u8"] = (302, {"Location": f"http://93.184.216.35:{port}/cdn/master.m3u8"}, b"")
        routes["/cdn/master.m3u8"] = (200, {}, master)
        routes["/cdn/1080.m3u8"] = (200, {}, LIVE_PLAYLIST.encode())
        url = f"http://93.184.216.34:{port}/entry.m3u8"
        stream_req = req(
            kind="stream",
            streamKind="hls",
            extractor=None,
            url=url,
            title=None,
            referer="http://page.example/watch?secret=1#frag",
            cookies=[],
        )

        with patch_loopback_connect(port), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=AssertionError("yt-dlp must not be spawned")), \
             mock.patch("bvd.probe.SSRFGuardProxy", side_effect=AssertionError("proxy must not be started")):
            reply = run_probe(stream_req, self.work, FAKE)

        self.assertEqual(hits, ["/entry.m3u8", "/cdn/master.m3u8", "/cdn/1080.m3u8"])
        self.assertEqual(reply, {
            "ok": True,
            "info": {
                "isPlaylist": False,
                "title": "entry",
                "thumbnail": None,
                "duration": 6.0,
                "extractor": "Generic",
                "live": True,
                "drm": False,
                "heights": [1080, 720],
                "childUrls": [
                    f"http://93.184.216.35:{port}/cdn/720.m3u8",
                    f"http://93.184.216.35:{port}/cdn/1080.m3u8",
                ],
                "useCookies": False,
                "url": url,
                "referer": "http://page.example/",
            },
        })

    def test_non_m3u8_and_http_403_fall_back_to_ytdlp(self):
        routes = {
            "/not-hls.m3u8": (200, {}, b"<html>not hls</html>"),
            "/blocked.m3u8": (403, {}, b"forbidden"),
        }
        port, _hits = start_route_server(self, routes)
        for path in ("/not-hls.m3u8", "/blocked.m3u8"):
            with self.subTest(path=path):
                if self.log.exists():
                    self.log.unlink()
                stream_req = req(
                    kind="stream",
                    streamKind="hls",
                    extractor=None,
                    url=f"http://93.184.216.34:{port}{path}",
                    title="Fallback Tab",
                    cookies=[],
                )
                with patch_loopback_connect(port), \
                     patch_dns(default_ip="93.184.216.34"), \
                     mock.patch("bvd.probe.fetch_text", side_effect=OSError("no network in tests")), \
                     mock.patch.dict(os.environ, {"FAKE_YTDLP_MODE": "probe-ok", "FAKE_YTDLP_LOG": str(self.log)}):
                    reply = run_probe(stream_req, self.work, FAKE)
                self.assertTrue(reply["ok"])
                self.assertEqual(reply["info"]["title"], "Fallback Tab")
                self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_ssrf_value_error_in_master_variant_does_not_fall_back_to_ytdlp(self):
        evil_master = (
            b"#EXTM3U\n"
            b"#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            b"http://127.0.0.1:8080/secret.m3u8\n"
        )
        port, _hits = start_route_server(self, {"/evil.m3u8": (200, {}, evil_master)})
        stream_req = req(
            kind="stream",
            streamKind="hls",
            extractor=None,
            url=f"http://93.184.216.34:{port}/evil.m3u8",
            cookies=[],
        )
        with patch_loopback_connect(port), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=AssertionError("yt-dlp must not be spawned")), \
             mock.patch("bvd.probe.SSRFGuardProxy", side_effect=AssertionError("proxy must not be started")):
            reply = run_probe(stream_req, self.work, FAKE)
        self.assertFalse(reply["ok"])
        self.assertFalse(reply["drm"])
        self.assertIn("non-public", reply["error"])

    def test_cancel_during_in_process_hls_fetch_aborts_without_spawning_ytdlp(self):
        port, accepted, release = start_stalled_tcp_server(self)

        cancel = threading.Event()
        result = {}
        stream_req = req(
            kind="stream",
            streamKind="hls",
            extractor=None,
            url=f"http://93.184.216.34:{port}/stalled.m3u8",
            cookies=[],
        )

        def worker():
            result["reply"] = run_probe(stream_req, self.work, FAKE, timeout=30, cancel_event=cancel)

        with patch_loopback_connect(port), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=AssertionError("yt-dlp must not be spawned")), \
             mock.patch("bvd.probe.SSRFGuardProxy", side_effect=AssertionError("proxy must not be started")):
            t = threading.Thread(target=worker)
            t.start()
            self.assertTrue(accepted.wait(timeout=2.0), "server did not accept connection")
            started = time.monotonic()
            cancel.set()
            t.join(timeout=2.0)
            elapsed = time.monotonic() - started
            release.set()

        self.assertFalse(t.is_alive())
        self.assertLess(elapsed, 0.2)
        self.assertEqual(result["reply"], {"ok": False, "error": "Probe cancelled", "drm": False, "cancelled": True})

    def test_cancel_during_variant_fetch_aborts_without_spawning_ytdlp(self):
        master_body = (
            b"#EXTM3U\n"
            b"#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
            b"720.m3u8\n"
        )
        master_resp = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Length: " + str(len(master_body)).encode() + b"\r\n\r\n"
            + master_body
        )
        port, variant_accepted, release = start_stalled_tcp_server(
            self,
            canned_responses={b"GET /master.m3u8": master_resp},
            max_connections=2,
        )

        cancel = threading.Event()
        result = {}
        stream_req = req(
            kind="stream",
            streamKind="hls",
            extractor=None,
            url=f"http://93.184.216.34:{port}/master.m3u8",
            cookies=[],
        )

        def worker():
            result["reply"] = run_probe(stream_req, self.work, FAKE, timeout=30, cancel_event=cancel)

        with patch_loopback_connect(port), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=AssertionError("yt-dlp must not be spawned")), \
             mock.patch("bvd.probe.SSRFGuardProxy", side_effect=AssertionError("proxy must not be started")):
            t = threading.Thread(target=worker)
            t.start()
            self.assertTrue(variant_accepted.wait(timeout=2.0), "server did not accept variant connection")
            started = time.monotonic()
            cancel.set()
            t.join(timeout=2.0)
            elapsed = time.monotonic() - started
            release.set()

        self.assertFalse(t.is_alive())
        self.assertLess(elapsed, 0.2)
        self.assertEqual(result["reply"], {"ok": False, "error": "Probe cancelled", "drm": False, "cancelled": True})

    def test_in_process_direct_hls_probe_reuses_single_dns_lookup(self):
        port, hits = start_route_server(self, {"/live.m3u8": (200, {}, LIVE_PLAYLIST.encode())})
        lookups: list[str] = []

        stream_req = req(
            kind="stream",
            streamKind="hls",
            extractor=None,
            url=f"http://stream.example:{port}/live.m3u8",
            cookies=[],
        )
        with patch_loopback_connect(port), \
             patch_dns(default_ip="93.184.216.34", recorded_hosts=lookups), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=AssertionError("yt-dlp must not be spawned")), \
             mock.patch("bvd.probe.SSRFGuardProxy", side_effect=AssertionError("proxy must not be started")):
            reply = run_probe(stream_req, self.work, FAKE)

        self.assertTrue(reply["ok"])
        self.assertTrue(reply["info"]["live"])
        self.assertEqual(hits, ["/live.m3u8"])
        self.assertEqual(lookups, ["stream.example"])

    def test_timeout_during_in_process_hls_fetch_does_not_fall_back_to_ytdlp(self):
        stream_req = req(
            kind="stream",
            streamKind="hls",
            extractor=None,
            url="http://93.184.216.34/slow.m3u8",
            cookies=[],
        )
        with mock.patch("bvd.hls.fetch_text_with_url", side_effect=TimeoutError("timed out")), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=AssertionError("yt-dlp must not be spawned")), \
             mock.patch("bvd.probe.SSRFGuardProxy", side_effect=AssertionError("proxy must not be started")):
            reply = run_probe(stream_req, self.work, FAKE, timeout=1)
        self.assertEqual(reply, {"ok": False, "error": "Timed out while checking this video", "drm": False})

    def test_authenticated_in_process_hls_probe_succeeds_without_yt_dlp_or_cookie_writes(self):
        received: list[tuple[str, str | None]] = []
        routes: dict[str, bytes] = {}

        port = start_http_server(
            self,
            make_get_handler(
                routes,
                on_request=lambda h: received.append((h.path, h.headers.get("Cookie"))),
            ),
        )
        routes["/same-master.m3u8"] = (
            f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\nhttp://cdn.bitfan.net:{port}/720.m3u8\n"
        ).encode()
        routes["/cross-master.m3u8"] = (
            f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\nhttp://other.example:{port}/720.m3u8\n"
        ).encode()
        routes["/720.m3u8"] = (LIVE_PLAYLIST + "#EXT-X-ENDLIST\n").encode()

        cookies = [
            {"name": "sid", "value": "abc", "domain": ".bitfan.net", "path": "/", "secure": False,
             "httpOnly": True, "hostOnly": False},
            {"name": "other", "value": "nope", "domain": ".other.example", "path": "/", "secure": False,
             "httpOnly": False, "hostOnly": False},
        ]

        absent_work = Path(self._tmp.name) / "absent-hls-work"
        blocked = {"yt_dlp": None, "yt_dlp.cookies": None}
        with mock.patch.dict(sys.modules, blocked), \
             patch_dns({
                 "www.bitfan.net": "93.184.216.34",
                 "cdn.bitfan.net": "93.184.216.34",
                 "other.example": "93.184.216.34",
             }), \
             patch_loopback_connect(port), \
             mock.patch("bvd.probe.write_cookie_file", side_effect=AssertionError("must not write cookie file")), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=AssertionError("yt-dlp must not be spawned")), \
             mock.patch("bvd.probe.SSRFGuardProxy", side_effect=AssertionError("proxy must not be started")):
            # Same-site master + variant
            same_req = req(
                kind="stream",
                streamKind="hls",
                extractor=None,
                url=f"http://www.bitfan.net:{port}/same-master.m3u8",
                cookies=cookies,
            )
            with mock.patch("bvd.probe.build_cookie_jar", wraps=real_build_cookie_jar) as build_jar:
                reply = run_probe(same_req, absent_work, FAKE)
            self.assertTrue(reply["ok"])
            self.assertTrue(reply["info"]["useCookies"])
            self.assertEqual(reply["info"]["heights"], [720])
            self.assertFalse(absent_work.exists())
            self.assertEqual(build_jar.call_count, 1)
            self.assertEqual(received, [("/same-master.m3u8", "sid=abc"), ("/720.m3u8", "sid=abc")])

            # Cross-site variant omits cookies
            received.clear()
            cross_req = req(
                kind="stream",
                streamKind="hls",
                extractor=None,
                url=f"http://www.bitfan.net:{port}/cross-master.m3u8",
                cookies=cookies,
            )
            with mock.patch("bvd.probe.build_cookie_jar", wraps=real_build_cookie_jar) as build_jar:
                reply = run_probe(cross_req, absent_work, FAKE)
            self.assertTrue(reply["ok"])
            self.assertTrue(reply["info"]["useCookies"])
            self.assertEqual(build_jar.call_count, 1)
            self.assertEqual(received, [("/cross-master.m3u8", "sid=abc"), ("/720.m3u8", None)])

    def test_non_hls_streams_stay_on_ytdlp_path(self):
        for stream_kind in ("dash", "mp4"):
            with self.subTest(streamKind=stream_kind):
                stream_req = req(
                    kind="stream",
                    streamKind=stream_kind,
                    extractor=None,
                    url="http://93.184.216.34/video.mpd",
                    cookies=[],
                )
                with mock.patch("bvd.probe.probe_hls", side_effect=AssertionError("probe_hls must not run")), \
                     mock.patch("bvd.netguard.socket.getaddrinfo",
                                return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]), \
                     mock.patch("bvd.probe.fetch_text", side_effect=OSError("no network in tests")), \
                     mock.patch.dict(os.environ, {"FAKE_YTDLP_MODE": "probe-ok", "FAKE_YTDLP_LOG": str(self.log)}):
                    reply = run_probe(stream_req, self.work, FAKE)
                self.assertTrue(reply["ok"])

    def test_hls_fast_path_sends_captured_headers_to_cross_origin_variant(self):
        from bvd.hls import close_hls_pool

        seen = []
        marker_referer = "https://origin-a.test/private/watch?token=INERT_MARKER_TOKEN"
        marker_origin = "https://origin-a.test"

        class HeaderCaptureHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                seen.append((
                    self.path,
                    self.headers.get("Host"),
                    self.headers.get("Referer"),
                    self.headers.get("Origin"),
                ))
                if self.path == "/master.m3u8":
                    body = (
                        "#EXTM3U\n"
                        "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n"
                        f"http://origin-b.test:{port}/variant.m3u8\n"
                    ).encode()
                else:
                    body = b"#EXTM3U\n#EXTINF:6.0,\nseg0.ts\n#EXT-X-ENDLIST\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        port = start_http_server(self, HeaderCaptureHandler, server_cls=http.server.ThreadingHTTPServer)
        self.addCleanup(close_hls_pool)

        with patch_dns({"origin-a.test": "93.184.216.34", "origin-b.test": "93.184.216.35"}), \
             patch_loopback_connect(port), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=AssertionError("yt-dlp must not be spawned")):
            reply = run_probe(
                req(
                    kind="stream",
                    streamKind="hls",
                    extractor=None,
                    url=f"http://origin-a.test:{port}/master.m3u8",
                    headers={"Referer": marker_referer, "Origin": marker_origin},
                ),
                self.work,
                FAKE,
            )

        self.assertTrue(reply["ok"])
        self.assertEqual(
            seen,
            [
                ("/master.m3u8", f"origin-a.test:{port}", marker_referer, marker_origin),
                ("/variant.m3u8", f"origin-b.test:{port}", marker_referer, marker_origin),
            ],
        )


if __name__ == "__main__":
    unittest.main()
