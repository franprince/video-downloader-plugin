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
