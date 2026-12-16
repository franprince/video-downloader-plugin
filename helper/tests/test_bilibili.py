"""Exercise the selected extractor against Bilibili's new HTML/API split."""

import copy
import json
import re
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from yt_dlp import YoutubeDL
from yt_dlp.downloader.http import HttpFD
from yt_dlp.utils import DownloadError, ExtractorError

from bvd.matching import _extractors

URL = "https://www.bilibili.com/video/BV1xx411c7mD/"
VIDEO = {
    "bvid": "BV1xx411c7mD", "aid": 170001, "cid": 11, "title": "Bilibili clip",
    "pic": "https://example.com/cover.jpg", "owner": {"name": "Uploader", "mid": 42},
    "pages": [{"cid": 11, "page": 1, "part": "First"}, {"cid": 22, "page": 2, "part": "Second"}],
}
PLAYINFO = {"dash": {"video": []}, "timelength": 60000}
FORMATS = [{"format_id": "720", "height": 720, "url": "https://example.com/video.mp4"}]


class BilibiliTest(unittest.TestCase):
    def extract(self, url=URL, *, response=None, webpage="<html><body>Video player</body></html>"):
        cls = next(c for c in _extractors() if c.ie_key() == "BiliBili")
        ie = cls(YoutubeDL({"quiet": True, "noplaylist": True}))
        detail = response if response is not None else {"data": {"View": copy.deepcopy(VIDEO)}}
        patches = {
            "_download_webpage_handle": mock.Mock(return_value=(webpage, SimpleNamespace(url=url))),
            "_sign_wbi": mock.Mock(side_effect=lambda query, _: query),
            "_download_json": mock.Mock(return_value=detail),
            "_download_playinfo": mock.Mock(return_value=PLAYINFO),
            "extract_formats": mock.Mock(return_value=FORMATS),
            "_get_chapters": mock.Mock(return_value=None),
            "extract_subtitles": mock.Mock(return_value={}),
            "extract_comments": mock.Mock(return_value=None),
        }
        with mock.patch.multiple(ie, **patches):
            result = ie._real_extract(url)
        return result, patches

    def test_missing_initial_state_uses_video_api(self):
        result, calls = self.extract()
        self.assertEqual(result["title"], "Bilibili clip p01 First")
        self.assertEqual(result["formats"], FORMATS)
        self.assertEqual(result["thumbnail"], VIDEO["pic"])
        self.assertEqual(result["uploader"], "Uploader")
        self.assertEqual(calls["_download_playinfo"].call_args.args[:2], (VIDEO["bvid"], 11))

    def test_requested_part_keeps_its_audio_and_video(self):
        result, calls = self.extract(URL + "?p=2")
        self.assertEqual(result["id"], "BV1xx411c7mD_p2")
        self.assertEqual(result["title"], "Bilibili clip p02 Second")
        self.assertEqual(calls["_download_playinfo"].call_args.args[:2], (VIDEO["bvid"], 22))

    def test_localized_video_uses_same_api(self):
        result, _ = self.extract(URL.replace("/video/", "/en/video/"))
        self.assertEqual(result["formats"], FORMATS)

    def test_existing_initial_state_still_works(self):
        webpage = "<script>window.__INITIAL_STATE__=" + json.dumps({"videoData": VIDEO}) + ";</script>"
        result, calls = self.extract(webpage=webpage)
        self.assertEqual(result["formats"], FORMATS)
        calls["_download_json"].assert_not_called()

    def test_api_bangumi_redirect_is_preserved(self):
        url = "https://www.bilibili.com/bangumi/play/ep477122"
        result, calls = self.extract(response={"data": {"View": {"redirect_url": url}}})
        self.assertEqual(result["url"], url)
        self.assertEqual(result["ie_key"], "BiliBiliBangumi")
        calls["_download_playinfo"].assert_not_called()

    def test_missing_api_video_data_is_an_error(self):
        with self.assertRaises(ExtractorError):
            self.extract(response={"code": -404, "data": None})

    def test_rate_limit_is_preserved(self):
        with self.assertRaisesRegex(ExtractorError, "rate limit"):
            self.extract(webpage='<script>window._riskdata_={"v_voucher":"test"};</script>')


class BilibiliTransferTest(unittest.TestCase):
    def test_failed_range_does_not_produce_a_completed_file(self):
        data = b"x" * (2 * 1024 * 1024 + 137)

        class MediaServer(BaseHTTPRequestHandler):
            def do_GET(self):
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
                start = int(match[1]) if match else 0
                end = min(int(match[2]) if match and match[2] else len(data) - 1, len(data) - 1)
                if start == 1024 * 1024 and end - start + 1 > 131072:
                    self.send_error(503)
                    return
                self.send_response(206 if match else 200)
                self.send_header("Content-Length", str(end - start + 1))
                if match:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.end_headers()
                self.wfile.write(data[start:end + 1])

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), MediaServer)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp, YoutubeDL({
                "quiet": True, "noprogress": True, "format": "bv*", "fragment_retries": 0, "retries": 0,
                "outtmpl": str(Path(tmp) / "video.%(ext)s"),
            }) as ydl:
                cls = next(c for c in _extractors() if c.ie_key() == "BiliBili")
                formats = cls(ydl).extract_formats({"dash": {"video": [{
                    "id": 80, "baseUrl": f"http://127.0.0.1:{server.server_port}/video.m4s",
                    "mimeType": "video/mp4", "codecs": "avc1", "height": 1080, "size": len(data),
                }]}})
                with self.assertRaises(DownloadError):
                    ydl.process_ie_result({"id": "missing", "title": "Video", "extractor_key": "BiliBili", "formats": formats})
                self.assertFalse((Path(tmp) / "video.mp4").exists())
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_uncached_media_uses_parallel_ranges_without_changing_bytes(self):
        pattern = bytes(range(251))
        size = 3 * 1024 * 1024 + 137
        data = (pattern * (size // len(pattern) + 1))[:size]
        lock = threading.Lock()
        active = peak = 0

        class MediaServer(BaseHTTPRequestHandler):
            def do_GET(self):
                nonlocal active, peak
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
                start = int(match[1]) if match else 0
                end = min(int(match[2]) if match and match[2] else size - 1, size - 1)
                is_download = end - start + 1 > 131072
                if is_download:
                    with lock:
                        active += 1
                        peak = max(peak, active)
                try:
                    self.send_response(206 if match else 200)
                    self.send_header("Content-Length", str(end - start + 1))
                    if match:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.end_headers()
                    for offset in range(start, end + 1, 65536):
                        self.wfile.write(data[offset:min(offset + 65536, end + 1)])
                        if is_download:
                            time.sleep(0.005)
                finally:
                    if is_download:
                        with lock:
                            active -= 1

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), MediaServer)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp, YoutubeDL({
                "quiet": True, "noprogress": True, "format": "bv*", "outtmpl": str(Path(tmp) / "video.%(ext)s"),
            }) as ydl:
                cls = next(c for c in _extractors() if c.ie_key() == "BiliBili")
                formats = cls(ydl).extract_formats({"dash": {"video": [{
                    "id": 80, "baseUrl": f"http://127.0.0.1:{server.server_port}/video.m4s",
                    "mimeType": "video/mp4", "codecs": "avc1", "height": 1080, "size": size,
                }]}})
                ydl.process_ie_result({"id": "parallel", "title": "Video", "extractor_key": "BiliBili", "formats": formats})
                self.assertEqual((Path(tmp) / "video.mp4").read_bytes(), data)
            self.assertGreaterEqual(peak, 2, "Sequential range requests still inherit the per-connection slowdown")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_long_media_is_downloaded_in_bounded_ranges(self):
        data = b"x" * (9 * 1024 * 1024)
        ranges = []

        class MediaServer(BaseHTTPRequestHandler):
            def do_GET(self):
                requested = self.headers.get("Range")
                ranges.append(requested)
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", requested or "")
                start = int(match[1]) if match else 0
                end = min(int(match[2]) if match and match[2] else len(data) - 1, len(data) - 1)
                self.send_response(206 if match else 200)
                self.send_header("Content-Length", str(end - start + 1))
                if match:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.end_headers()
                self.wfile.write(data[start:end + 1])

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), MediaServer)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp, YoutubeDL({"quiet": True, "noprogress": True}) as ydl:
                cls = next(c for c in _extractors() if c.ie_key() == "BiliBili")
                formats = cls(ydl).extract_formats({"dash": {"video": [{
                    "id": 80, "baseUrl": f"http://127.0.0.1:{server.server_port}/video.m4s",
                    "mimeType": "video/mp4", "codecs": "avc1", "height": 1080,
                }]}})
                target = Path(tmp) / "video.mp4"
                self.assertTrue(HttpFD(ydl, ydl.params).download(str(target), formats[0])[0])
                self.assertEqual(target.read_bytes(), data)
            self.assertGreaterEqual(len(ranges), 2, "Bilibili's long response needs separate bounded requests")
            for requested in ranges:
                match = re.fullmatch(r"bytes=(\d+)-(\d+)", requested or "")
                self.assertIsNotNone(match, "Bilibili media requests must have a bounded byte range")
                self.assertLessEqual(int(match[2]) - int(match[1]) + 1, 8 * 1024 * 1024)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_dash_formats_probe_mirrors_concurrently_in_shared_pool(self):
        from bvd.ytdlp_plugins import load_plugins
        load_plugins()
        from yt_dlp_plugins.extractor import _bilibili_http

        video_size = 2 * 1024 * 1024 + 500
        audio_size = 1024 * 1024 + 250
        chunk = 1024 * 1024
        barrier = threading.Barrier(2, timeout=2.0)
        barrier_passed = threading.Event()
        seen_headers = []
        headers_lock = threading.Lock()

        class MediaServer(BaseHTTPRequestHandler):
            def do_GET(self):
                with headers_lock:
                    seen_headers.append(dict(self.headers.items()))
                is_video = self.path.startswith("/video/")
                base_size = video_size if is_video else audio_size
                total_size = base_size + 123 if self.path.endswith("/mismatch") else base_size
                if self.path.endswith("/slow"):
                    try:
                        if barrier.wait() == 0:
                            barrier_passed.set()
                    except threading.BrokenBarrierError:
                        self.send_error(504)
                        return
                    time.sleep(0.15)
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
                start = int(match[1]) if match else 0
                end = min(int(match[2]) if match and match[2] else total_size - 1, total_size - 1)
                length = end - start + 1
                self.send_response(206 if match else 200)
                self.send_header("Content-Length", str(length))
                if match:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
                self.end_headers()
                self.wfile.write(b"x" * length)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), MediaServer)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with YoutubeDL({"quiet": True, "noprogress": True}) as ydl:
                pp = _bilibili_http._BilibiliRangesPP(ydl)
                video_fmt = {
                    "format_id": "30080",
                    "url": f"{base}/video/slow",
                    "_bvd_backup_urls": [f"{base}/video/fast", f"{base}/video/mismatch", f"{base}/video/slow"],
                    "protocol": "https",
                    "filesize": video_size,
                    "downloader_options": {"http_chunk_size": 8 * 1024 * 1024},
                }
                audio_fmt = {
                    "format_id": "30280",
                    "url": f"{base}/audio/slow",
                    "_bvd_backup_urls": [f"{base}/audio/fast", f"{base}/audio/mismatch"],
                    "protocol": "https",
                    "filesize": audio_size,
                    "downloader_options": {"http_chunk_size": 8 * 1024 * 1024},
                }
                info = {
                    "extractor_key": "BiliBili",
                    "http_headers": {
                        "Referer": "https://www.bilibili.com/",
                        "Cookie": "SESSDATA=secret",
                        "Authorization": "Bearer secret",
                    },
                    "requested_formats": [video_fmt, audio_fmt],
                }
                _, updated = pp.run(info)

            self.assertTrue(barrier_passed.is_set(), "Video and audio slow mirrors did not probe concurrently")
            self.assertEqual(updated["protocol"], "bvd_http_ranges+bvd_http_ranges")
            self.assertEqual(video_fmt["url"], f"{base}/video/fast")
            self.assertEqual(audio_fmt["url"], f"{base}/audio/fast")
            self.assertEqual(video_fmt["protocol"], "bvd_http_ranges")
            self.assertEqual(audio_fmt["protocol"], "bvd_http_ranges")
            self.assertEqual(video_fmt["filesize"], video_size)
            self.assertEqual(audio_fmt["filesize"], audio_size)
            self.assertNotIn("http_chunk_size", video_fmt["downloader_options"])
            self.assertNotIn("http_chunk_size", audio_fmt["downloader_options"])
            self.assertEqual(video_fmt["fragments"], [
                {"url": f"{base}/video/fast", "byte_range": {"start": 0, "end": chunk}},
                {"url": f"{base}/video/fast", "byte_range": {"start": chunk, "end": 2 * chunk}},
                {"url": f"{base}/video/fast", "byte_range": {"start": 2 * chunk, "end": video_size}},
            ])
            self.assertEqual(audio_fmt["fragments"], [
                {"url": f"{base}/audio/fast", "byte_range": {"start": 0, "end": chunk}},
                {"url": f"{base}/audio/fast", "byte_range": {"start": chunk, "end": audio_size}},
            ])
            for hdrs in seen_headers:
                lower = {k.lower(): v for k, v in hdrs.items()}
                self.assertEqual(lower.get("referer"), "https://www.bilibili.com/")
                self.assertNotIn("cookie", lower)
                self.assertNotIn("authorization", lower)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_partial_probe_failure_preserves_failed_format_and_skips_ineligible(self):
        from bvd.ytdlp_plugins import load_plugins
        load_plugins()
        from yt_dlp_plugins.extractor import _bilibili_http

        audio_size = 512 * 1024

        class MediaServer(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/video/"):
                    self.send_error(503)
                    return
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
                start = int(match[1]) if match else 0
                end = min(int(match[2]) if match and match[2] else audio_size - 1, audio_size - 1)
                length = end - start + 1
                self.send_response(206 if match else 200)
                self.send_header("Content-Length", str(length))
                if match:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{audio_size}")
                self.end_headers()
                self.wfile.write(b"a" * length)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), MediaServer)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with YoutubeDL({"quiet": True, "noprogress": True}) as ydl:
                pp = _bilibili_http._BilibiliRangesPP(ydl)
                video_fmt = {
                    "url": f"{base}/video/broken",
                    "_bvd_backup_urls": [f"{base}/video/broken2"],
                    "protocol": "https",
                    "filesize": 1024 * 1024,
                    "downloader_options": {"http_chunk_size": 8 * 1024 * 1024},
                }
                audio_fmt = {
                    "url": f"{base}/audio/ok",
                    "protocol": "https",
                    "filesize": audio_size,
                    "downloader_options": {"http_chunk_size": 8 * 1024 * 1024},
                }
                info = {
                    "extractor_key": "BiliBili",
                    "requested_formats": [video_fmt, audio_fmt],
                }
                _, updated = pp.run(info)
                self.assertEqual(updated["protocol"], "https+bvd_http_ranges")
                self.assertEqual(video_fmt["url"], f"{base}/video/broken")
                self.assertEqual(video_fmt["protocol"], "https")
                self.assertNotIn("fragments", video_fmt)
                self.assertEqual(video_fmt["downloader_options"]["http_chunk_size"], 8 * 1024 * 1024)
                self.assertEqual(audio_fmt["protocol"], "bvd_http_ranges")
                self.assertNotIn("http_chunk_size", audio_fmt["downloader_options"])

                ineligible_info = {
                    "extractor_key": "BiliBili",
                    "requested_formats": [
                        {"url": f"{base}/already", "protocol": "https", "fragments": [{"url": f"{base}/already"}]},
                        {"url": f"{base}/hls", "protocol": "m3u8_native"},
                    ],
                }
                with mock.patch.object(_bilibili_http, "ThreadPoolExecutor") as pool_mock:
                    _, updated_ineligible = pp.run(ineligible_info)
                pool_mock.assert_not_called()
                self.assertEqual(updated_ineligible["protocol"], "https+m3u8_native")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


class BilibiliHelperIntegrationTest(unittest.TestCase):
    def test_localized_bilibili_probe_passes_netguard_plugins_cookies_and_thumbnail(self):
        from bvd.probe import run_probe
        from bvd.ytdlp_plugins import PLUGIN_DIR

        localized_url = "https://www.bilibili.com/en/video/BV1xx411c7mD/"
        captured = {}

        def fake_ytdlp_json(cmd, timeout, cancel_event=None, **kwargs):
            captured["cmd"] = cmd
            return {
                "title": "Bilibili clip",
                "thumbnail": "http://i0.hdslb.com/bfs/archive/cover.jpg",
                "duration": 80,
                "extractor_key": "BiliBili",
                "formats": [
                    {"format_id": "30080", "height": 1080, "vcodec": "avc1", "protocol": "https",
                     "url": "https://upos-sz-mirrorcos.bilivideo.com/video.m4s"},
                    {"format_id": "30280", "vcodec": "none", "acodec": "mp4a", "protocol": "https",
                     "url": "https://upos-sz-mirrorcos.bilivideo.com/audio.m4s"},
                ],
            }, ""

        public_addr = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch("bvd.netguard.socket.getaddrinfo", return_value=public_addr), \
             mock.patch("bvd.probe._ytdlp_json", side_effect=fake_ytdlp_json):
            req = {
                "url": localized_url,
                "kind": "site",
                "extractor": "BiliBili",
                "cookies": [{"name": "SESSDATA", "value": "tok", "domain": ".bilibili.com", "path": "/"}],
            }
            res = run_probe(req, Path(tmp))

        self.assertTrue(res["ok"], res)
        info = res["info"]
        self.assertEqual(info["extractor"], "BiliBili")
        self.assertEqual(info["thumbnail"], "http://i0.hdslb.com/bfs/archive/cover.jpg")
        self.assertEqual(info["heights"], [1080])
        self.assertTrue(info["useCookies"])
        self.assertEqual(info["url"], localized_url)
        cmd = captured["cmd"]
        self.assertIn("--plugin-dirs", cmd)
        self.assertEqual(cmd[cmd.index("--plugin-dirs") + 1], str(PLUGIN_DIR))
        self.assertIn("--cookies", cmd)

    def test_localized_bilibili_download_passes_netguard_plugins_and_excludes_danmaku(self):
        import sys
        from bvd.downloads import DownloadManager
        from bvd.ytdlp_plugins import PLUGIN_DIR

        localized_url = "https://www.bilibili.com/en/video/BV1xx411c7mD/"
        events = []
        done = threading.Event()

        def emit(event):
            events.append(event)
            if event.get("event") in ("done", "error", "cancelled"):
                done.set()

        fake_script = (
            "import json, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "home = next(a.split(':', 1)[1] for a in args if a.startswith('home:'))\n"
            "out = pathlib.Path(home) / 'video.mp4'\n"
            "out.write_bytes(b'ftypmp42')\n"
            "print('BVD-PARTS \"30080+30280\" [{\"format_id\":\"30080\",\"filesize\":100}]', flush=True)\n"
            "print('BVD-DONE ' + json.dumps(str(out)), flush=True)\n"
        )
        public_addr = [(2, 1, 6, "", ("93.184.216.34", 443))]
        captured_cmds = []
        real_build = __import__("bvd.downloads", fromlist=["build_download_cmd"]).build_download_cmd

        def spy_build(*args, **kwargs):
            cmd = real_build(*args, **kwargs)
            captured_cmds.append(cmd)
            return cmd

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dl_dir = root / "downloads"
            work_dir = root / "work"
            dl_dir.mkdir()
            script_path = root / "fake_bili_ytdlp.py"
            script_path.write_text(fake_script, encoding="utf-8")
            mgr = DownloadManager(emit, dl_dir, work_dir, ytdlp_cmd=[sys.executable, str(script_path)])
            with mock.patch("bvd.netguard.socket.getaddrinfo", return_value=public_addr), \
                 mock.patch("bvd.downloads.build_download_cmd", side_effect=spy_build):
                mgr.start({
                    "downloadId": "bili-1",
                    "url": localized_url,
                    "kind": "site",
                    "extractor": "BiliBili",
                    "title": "Bilibili clip",
                    "headers": {},
                    "cookies": [{"name": "SESSDATA", "value": "tok", "domain": ".bilibili.com", "path": "/"}],
                    "useCookies": True,
                    "height": 1080,
                })
                self.assertTrue(done.wait(timeout=10), "download did not finish")

            self.assertEqual(len(captured_cmds), 1)
            cmd = captured_cmds[0]
            self.assertEqual(cmd[cmd.index("--plugin-dirs") + 1], str(PLUGIN_DIR))
            self.assertEqual(cmd[cmd.index("--sub-langs") + 1], "all,-live_chat,-danmaku")
            self.assertIn("--cookies", cmd)
            done_event = next((e for e in events if e.get("event") == "done"), None)
            self.assertIsNotNone(done_event, events)
            self.assertEqual(Path(done_event["path"]).read_bytes(), b"ftypmp42")

