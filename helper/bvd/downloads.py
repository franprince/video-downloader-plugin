"""Run yt-dlp downloads, report progress, and support cancelling."""

import logging
import os
import shutil
import signal
import subprocess
import threading
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path

from .commands import build_download_cmd
from .cookiefile import write_cookie_file
from .filenames import sanitize_title, unique_path
from .probe import is_drm_error, short_error
from .progress import ProgressTracker

log = logging.getLogger(__name__)

_KILL_GRACE_SECONDS = 5
DRM_MESSAGE = "DRM-protected — can't be downloaded"


class _Download:
    def __init__(self, req: dict, final: Path, temp: Path):
        self.req = req
        self.final = final
        self.temp = temp
        self.process: subprocess.Popen | None = None
        self.cancelled = False


class DownloadManager:
    def __init__(self, emit: Callable[[dict], None], downloads_dir: Path, work_dir: Path,
                 ytdlp_cmd: Sequence[str] = ("yt-dlp",)):
        self._emit = emit
        self._downloads_dir = downloads_dir
        self._work_dir = work_dir
        self._ytdlp_cmd = list(ytdlp_cmd)
        self._lock = threading.Lock()
        self._active: dict[str, _Download] = {}

    def start(self, req: dict) -> None:
        download_id = req["downloadId"]
        with self._lock:
            # Reserve the name so two downloads of the same title can't pick the same file.
            reserved = {d.final for d in self._active.values()}
            final = unique_path(self._downloads_dir, sanitize_title(req.get("title")), reserved)
            download = _Download(req, final, self._work_dir / download_id)
            self._active[download_id] = download
        threading.Thread(target=self._run, args=(download,), name=f"download-{download_id}", daemon=True).start()

    def cancel(self, download_id: str) -> None:
        with self._lock:
            download = self._active.get(download_id)
            if download:
                download.cancelled = True
                process = download.process
            else:
                process = None
        if process:
            _kill_group(process)

    def cancel_all(self) -> None:
        with self._lock:
            ids = list(self._active)
        for download_id in ids:
            self.cancel(download_id)

    def _send(self, download: _Download, event: dict) -> None:
        self._emit({**event, "downloadId": download.req["downloadId"]})

    def _run(self, download: _Download) -> None:
        try:
            download.temp.mkdir(parents=True, exist_ok=True)
            cookies = download.req.get("cookies") if download.req.get("useCookies") else None
            cookie_path = write_cookie_file(cookies, download.temp) if cookies else None
            ok, output = self._attempt(download, cookie_path, subs=True)
            if not ok and not download.cancelled and "subtitles" in output.lower():
                # A failed subtitle download (e.g. YouTube HTTP 429) shouldn't cost the video.
                ok, output = self._attempt(download, cookie_path, subs=False)
            if download.cancelled:
                self._send(download, {"event": "cancelled"})
            elif not ok:
                self._send(download, {"event": "error", "message": DRM_MESSAGE if is_drm_error(output) else output})
        except Exception as e:
            log.exception("download %s crashed", download.req.get("downloadId"))
            self._send(download, {"event": "error", "message": f"Helper error: {e}"})
        finally:
            shutil.rmtree(download.temp, ignore_errors=True)
            with self._lock:
                self._active.pop(download.req["downloadId"], None)

    def _attempt(self, download: _Download, cookie_path: Path | None, subs: bool) -> tuple[bool, str]:
        """Run yt-dlp once. Returns (succeeded, error message)."""
        cmd = build_download_cmd(download.req, cookie_path, self._downloads_dir, download.temp,
                                 download.final.stem, subs, self._ytdlp_cmd)
        tracker = ProgressTracker()
        other_lines: deque[str] = deque(maxlen=50)
        done = False
        with self._lock:
            if download.cancelled:
                return False, ""
            download.process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
                encoding="utf-8", errors="replace", bufsize=1, start_new_session=True,
                env={**os.environ, "PYTHONUNBUFFERED": "1"})
        with download.process.stdout as stdout:
            for line in stdout:
                event = tracker.feed(line)
                if event is None:
                    other_lines.append(line)
                    continue
                done = done or event["event"] == "done"
                if not download.cancelled:
                    self._send(download, event)
        code = download.process.wait()
        if code == 0 and done:
            return True, ""
        if code == 0:
            return False, "yt-dlp finished without producing a file"
        return False, short_error("".join(other_lines))


def _kill_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=_KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
