"""Run yt-dlp downloads, report progress, and support cancelling."""

import errno
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path

from .commands import build_download_cmd
from .cookiefile import write_cookie_file
from .filenames import sanitize_title, unique_path
from .netguard import validate_public_url
from .probe import is_drm_error, short_error
from .progress import ProgressTracker

log = logging.getLogger(__name__)

_KILL_GRACE_SECONDS = 5
DRM_MESSAGE = "DRM-protected — can't be downloaded"


class _Download:
    def __init__(self, req: dict, temp: Path):
        self.req = req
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
            download = _Download(req, self._work_dir / download_id)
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
            processes = []
            for download in self._active.values():
                download.cancelled = True
                if download.process is not None:
                    processes.append(download.process)
        _kill_groups(processes)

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
            else:
                final = place_file(Path(output), self._downloads_dir, sanitize_title(download.req.get("title")))
                self._send(download, {"event": "done", "path": str(final)})
        except Exception as e:
            log.exception("download %s crashed", download.req.get("downloadId"))
            self._send(download, {"event": "error", "message": f"Helper error: {e}"})
        finally:
            shutil.rmtree(download.temp, ignore_errors=True)
            with self._lock:
                self._active.pop(download.req["downloadId"], None)

    def _attempt(self, download: _Download, cookie_path: Path | None, subs: bool) -> tuple[bool, str]:
        """Run yt-dlp once. Returns (True, path of the finished file) or (False, error message)."""
        try:
            validate_public_url(download.req["url"])
        except ValueError as e:
            log.warning("refusing to download %s: %s", download.req.get("url"), e)
            return False, str(e)
        cmd = build_download_cmd(download.req, cookie_path, download.temp, subs, self._ytdlp_cmd)
        tracker = ProgressTracker()
        other_lines: deque[str] = deque(maxlen=50)
        done_path = None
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
                if event["event"] == "done":
                    done_path = event["path"]  # still in the temp dir; reported once it's placed
                elif not download.cancelled:
                    self._send(download, event)
        code = download.process.wait()
        if code == 0 and done_path:
            return True, done_path
        if code == 0:
            return False, "yt-dlp finished without producing a file"
        return False, short_error("".join(other_lines))


def place_file(src: Path, directory: Path, stem: str) -> Path:
    """Move src into directory as "<stem>.mp4" (or "<stem> (N).mp4"), never overwriting anything.

    os.link fails if the target exists, so picking a free name and claiming it is atomic.
    """
    while True:
        target = unique_path(directory, stem)
        try:
            os.link(src, target)
        except FileExistsError:
            continue
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
            # ~/.cache and Downloads are on different filesystems: copy next to the target first.
            partial = directory / f".{target.name}.bvd-partial"
            try:
                shutil.copyfile(src, partial)
                os.link(partial, target)
            except FileExistsError:
                continue
            finally:
                partial.unlink(missing_ok=True)
        src.unlink(missing_ok=True)
        return target


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sweep_stale_work_dirs(base: Path) -> None:
    """Remove leftovers of helpers that died mid-download. Each helper works in base/<its pid>."""
    if not base.is_dir():
        return
    for child in base.iterdir():
        if child.is_dir() and child.name.isdigit() and _pid_alive(int(child.name)):
            continue
        log.info("removing stale work files %s", child)
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def _kill_groups(processes: Sequence[subprocess.Popen]) -> None:
    if not processes:
        return
    alive = []
    for process in processes:
        if process.poll() is not None:
            continue
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        alive.append(process)
    if not alive:
        return
    deadline = time.monotonic() + _KILL_GRACE_SECONDS
    survivors = []
    for process in alive:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            survivors.append(process)
    for process in survivors:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for process in survivors:
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass


def _kill_group(process: subprocess.Popen) -> None:
    _kill_groups([process])
