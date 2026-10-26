import json
import os
import queue
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from bvd.downloads import DownloadManager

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

    def tearDown(self):
        self.manager.cancel_all()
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

    def test_concurrent_same_title_get_distinct_names(self):
        self.start("dl-ok", "a")
        self.start("dl-ok", "b")
        paths = {wait_for(self.events, "done")[-1]["path"], wait_for(self.events, "done")[-1]["path"]}
        self.assertEqual(paths, {str(self.dl / "Clip.mp4"), str(self.dl / "Clip (1).mp4")})


if __name__ == "__main__":
    unittest.main()
