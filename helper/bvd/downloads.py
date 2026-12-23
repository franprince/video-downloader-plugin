"""Run yt-dlp downloads, report progress, and support cancelling."""

import codecs
import contextlib
import ctypes
import errno
import io
import logging
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from .commands import build_download_cmd, validate_download_request
from .cookiefile import write_cookie_file
from .filenames import sanitize_title, unique_path
from .netguard import validate_public_url
from .probe import is_drm_error, short_error
from .procgroup import (
    escalate_kill,
    escalate_kill_all,
    is_process_group_alive,
    release_process_group,
    signal_process_group,
    track_process_group,
)
from .progress import ProgressTracker
from .proxy import SSRFGuardProxy, proxy_env, redact_proxy_credentials

log = logging.getLogger(__name__)

_KILL_GRACE_SECONDS = 5
# Brave kills a native host about 2 s after closing its pipe, so a file still being placed at
# shutdown gets a short wait, after yt-dlp and the probes have been stopped.
_THREAD_JOIN_GRACE_SECONDS = 1.5
_PIPE_DRAIN_TIMEOUT_SECONDS = 1.0
_PIPE_POLL_INTERVAL = 0.05
_MAX_CANCEL_TOMBSTONES = 256
_DOWNLOAD_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,128}\Z")
DRM_MESSAGE = "DRM-protected — can't be downloaded"


class _Download:
    def __init__(self, req: dict, temp: Path):
        self.req = req
        self.temp = temp
        self.process: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self.cancelled = False
        # Only a cancel the user asked for, not cancel_all() at helper shutdown: a file that
        # finishes just as the browser closes is still placed and kept.
        self.user_cancelled = False
        self.kill_started = False


class DownloadManager:
    def __init__(self, emit: Callable[[dict], None], downloads_dir: Path, work_dir: Path,
                 ytdlp_cmd: Sequence[str] = ("yt-dlp",), *, proxy_url: str | None = None):
        self._emit = emit
        self._downloads_dir = downloads_dir
        self._work_dir = work_dir
        self._ytdlp_cmd = list(ytdlp_cmd)
        self._proxy_url = proxy_url
        self._lock = threading.Lock()
        self._active: dict[str, _Download] = {}
        self._cancelled_before_start: OrderedDict[str, None] = OrderedDict()

    def start(self, req: dict) -> None:
        download_id = req.get("downloadId")
        temp_dir = _resolve_download_temp(download_id, self._work_dir)
        with self._lock:
            if download_id in self._active:
                raise ValueError(f"download already active: {download_id}")
            if download_id in self._cancelled_before_start:
                del self._cancelled_before_start[download_id]
                cancelled_early = True
            else:
                cancelled_early = False
                download = _Download(req, temp_dir)
                thread = threading.Thread(
                    target=self._run,
                    args=(download,),
                    name=f"download-{download_id}",
                    daemon=True,
                )
                download.thread = thread
                thread.start()
                self._active[download_id] = download
        if cancelled_early:
            self._emit({"event": "cancelled", "downloadId": download_id})
            return

    def cancel(self, download_id: str) -> None:
        process = None
        with self._lock:
            download = self._active.get(download_id)
            if download:
                download.cancelled = True
                download.user_cancelled = True
                if download.process is not None and not download.kill_started:
                    download.kill_started = True
                    process = download.process
            elif isinstance(download_id, str) and _DOWNLOAD_ID_RE.fullmatch(download_id):
                self._cancelled_before_start[download_id] = None
                self._cancelled_before_start.move_to_end(download_id)
                while len(self._cancelled_before_start) > _MAX_CANCEL_TOMBSTONES:
                    self._cancelled_before_start.popitem(last=False)
        if process is not None:
            signal_process_group(process, signal.SIGTERM)
            threading.Thread(
                target=escalate_kill,
                args=(process, _KILL_GRACE_SECONDS),
                name=f"kill-{download_id}",
                daemon=True,
            ).start()

    def cancel_all(self, *, join: bool = True) -> None:
        """Stop every yt-dlp. With join, also wait (bounded) for the download threads; the host
        passes join=False and calls join_threads() after stopping the probes."""
        processes: list[subprocess.Popen] = []
        to_signal: list[subprocess.Popen] = []
        with self._lock:
            for download in self._active.values():
                download.cancelled = True
                if download.process is not None:
                    processes.append(download.process)
                    if not download.kill_started:
                        download.kill_started = True
                        to_signal.append(download.process)
        for process in to_signal:
            signal_process_group(process, signal.SIGTERM)
        escalate_kill_all(processes, _KILL_GRACE_SECONDS, wait_after_kill=True)
        if join:
            self.join_threads()

    def join_threads(self) -> None:
        """Wait, up to _THREAD_JOIN_GRACE_SECONDS in all, for download threads still running (a
        file being placed) so the host doesn't delete their work folder under them."""
        with self._lock:
            threads = [d.thread for d in self._active.values() if d.thread is not None]
        current = threading.current_thread()
        join_deadline = time.monotonic() + _THREAD_JOIN_GRACE_SECONDS
        for thread in threads:
            if thread is current:
                continue
            remaining = join_deadline - time.monotonic()
            if remaining > 0:
                thread.join(timeout=remaining)
            if thread.is_alive():
                log.warning("download thread %s did not finish within %.1fs during shutdown",
                            thread.name, _THREAD_JOIN_GRACE_SECONDS)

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
            with self._lock:
                cancelled = download.cancelled
                user_cancelled = download.user_cancelled
            if user_cancelled or (not ok and cancelled):
                self._send(download, {"event": "cancelled"})
            elif not ok:
                self._send(download, {"event": "error", "message": DRM_MESSAGE if is_drm_error(output) else output})
            else:
                try:
                    done_file = _validate_done_path(output, download.temp)
                except ValueError as e:
                    log.warning("rejecting output path %r for download %s: %s",
                                output, download.req.get("downloadId"), e)
                    self._send(download, {"event": "error", "message": str(e)})
                else:
                    with self._lock:
                        cancelled_before_place = download.user_cancelled
                    if cancelled_before_place:
                        self._send(download, {"event": "cancelled"})
                    else:
                        final = place_file(done_file, self._downloads_dir, sanitize_title(download.req.get("title")))
                        with self._lock:
                            cancelled_after_place = download.user_cancelled
                        if cancelled_after_place:
                            try:
                                final.unlink(missing_ok=True)
                            except OSError as e:
                                log.warning("could not remove cancelled output %s for %s: %s",
                                            final, download.req.get("downloadId"), e)
                            self._send(download, {"event": "cancelled"})
                        else:
                            self._send(download, {"event": "done", "path": str(final)})
        except Exception as e:
            log.exception("download %s crashed", download.req.get("downloadId"))
            self._send(download, {"event": "error", "message": f"Helper error: {e}"})
        finally:
            if _is_safe_work_child(download.temp, self._work_dir):
                shutil.rmtree(download.temp, ignore_errors=True)
            else:
                log.warning("refusing to remove unsafe download temp path %s for %s",
                            download.temp, download.req.get("downloadId"))
            with self._lock:
                self._active.pop(download.req["downloadId"], None)

    def _attempt(self, download: _Download, cookie_path: Path | None, subs: bool) -> tuple[bool, str]:
        """Run yt-dlp once. Returns (True, path of the finished file) or (False, error message)."""
        try:
            validate_public_url(download.req["url"])
            validate_download_request(download.req)  # before a proxy is started for it
        except ValueError as e:
            log.warning("refusing to download %s: %s", download.req.get("url"), e)
            return False, str(e)
        ephemeral_proxy = SSRFGuardProxy() if self._proxy_url is None else None
        active_proxy_url = self._proxy_url if self._proxy_url is not None else ephemeral_proxy.url
        try:
            cmd = build_download_cmd(download.req, cookie_path, download.temp, subs, self._ytdlp_cmd)
            tracker = ProgressTracker()
            other_lines: deque[str] = deque(maxlen=50)
            done_path = None
            with self._lock:
                if download.cancelled:
                    return False, ""
                download.process = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True,
                    encoding="utf-8", errors="replace", bufsize=1, start_new_session=True,
                    env={**proxy_env(active_proxy_url), "PYTHONUNBUFFERED": "1"})
                track_process_group(download.process)
            stderr_lines: deque[str] = deque(maxlen=50)
            stderr_stop = threading.Event()
            stderr_thread = threading.Thread(
                target=_drain_stream,
                args=(download.process.stderr, stderr_lines, stderr_stop),
                name=f"stderr-{download.req['downloadId']}",
                daemon=True,
            )
            stderr_thread.start()
            cancel_deadline: float | None = None
            group_dead_deadline: float | None = None

            def get_stdout_deadline() -> float | None:
                nonlocal cancel_deadline, group_dead_deadline
                if not download.cancelled:
                    return None
                now = time.monotonic()
                if cancel_deadline is None:
                    cancel_deadline = now + _KILL_GRACE_SECONDS + _PIPE_DRAIN_TIMEOUT_SECONDS
                if (
                    group_dead_deadline is None
                    and download.process.poll() is not None
                    and not is_process_group_alive(download.process)
                ):
                    group_dead_deadline = min(cancel_deadline, now + _PIPE_DRAIN_TIMEOUT_SECONDS)
                return group_dead_deadline if group_dead_deadline is not None else cancel_deadline

            try:
                with download.process.stdout as stdout:
                    for line in _iter_pipe_lines(stdout, get_deadline=get_stdout_deadline):
                        event = tracker.feed(line)
                        if event is None:
                            other_lines.append(line)
                            continue
                        if event["event"] == "done":
                            done_path = event["path"]  # still in the temp dir; reported once it's placed
                        elif not download.cancelled:
                            self._send(download, event)
            finally:
                if download.cancelled:
                    stderr_stop.set()
                    stderr_thread.join(timeout=_PIPE_DRAIN_TIMEOUT_SECONDS)
                else:
                    stderr_thread.join()
            if download.cancelled:
                try:
                    download.process.wait(timeout=_PIPE_DRAIN_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    signal_process_group(download.process, signal.SIGKILL)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        download.process.wait(timeout=_PIPE_DRAIN_TIMEOUT_SECONDS)
                if download.process.poll() is not None:
                    release_process_group(download.process)
                return False, ""
            code = download.process.wait()
            release_process_group(download.process)
            if code == 0 and done_path:
                return True, done_path
            if code == 0:
                return False, "yt-dlp finished without producing a file"
            output = redact_proxy_credentials("".join(other_lines) + "".join(stderr_lines), active_proxy_url)
            return False, short_error(output)
        finally:
            if ephemeral_proxy is not None:
                ephemeral_proxy.close()


def _resolve_download_temp(download_id: object, work_dir: Path) -> Path:
    """Validate downloadId and return its direct child directory inside work_dir."""
    if not isinstance(download_id, str) or not _DOWNLOAD_ID_RE.fullmatch(download_id):
        raise ValueError("invalid downloadId")
    work_root = work_dir.resolve()
    raw_candidate = work_root / download_id
    if raw_candidate.is_symlink():
        raise ValueError("invalid downloadId: temp path is a symlink")
    candidate = raw_candidate.resolve()
    if candidate.parent != work_root or not candidate.is_relative_to(work_root):
        raise ValueError("invalid downloadId: temp path escapes work_dir")
    return candidate


def _is_safe_work_child(path: Path, work_dir: Path) -> bool:
    """Return True only if path is a non-symlink direct child inside resolved work_dir."""
    try:
        if path.is_symlink():
            return False
        work_root = work_dir.resolve()
        resolved = path.resolve()
    except OSError:
        return False
    return resolved.parent == work_root and resolved.is_relative_to(work_root)


def _iter_pipe_lines(
    stream,
    *,
    get_deadline: Callable[[], float | None] | None = None,
    stop_event: threading.Event | None = None,
) -> Iterator[str]:
    """Yield UTF-8 lines from a pipe stream without blocking past a cancel deadline or stop event."""
    fd = stream.fileno()
    # yt-dlp may end a progress line with a bare "\r"; translate it (and "\r\n", even split
    # across reads) to "\n".
    decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True)
    buf = ""
    with selectors.DefaultSelector() as sel:
        sel.register(fd, selectors.EVENT_READ)
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            timeout = _PIPE_POLL_INTERVAL
            if get_deadline is not None:
                deadline = get_deadline()
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    timeout = min(timeout, remaining)
            if not sel.select(timeout):
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                buf += decoder.decode(b"", final=True)
                if buf:
                    yield buf
                break
            buf += decoder.decode(chunk)
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                yield line + "\n"


def _drain_stream(stream, sink: deque[str], stop_event: threading.Event | None = None) -> None:
    with stream:
        for line in _iter_pipe_lines(stream, stop_event=stop_event):
            sink.append(line)


def _validate_done_path(output: str, temp_dir: Path) -> Path:
    """Ensure yt-dlp's reported output is a regular, non-symlink file inside temp_dir."""
    if not output:
        raise ValueError("yt-dlp reported an empty output path")
    raw = Path(output)
    if raw.is_symlink():
        raise ValueError("yt-dlp reported a symlink output path")
    try:
        temp_root = temp_dir.resolve(strict=True)
        resolved = raw.resolve(strict=True)
        mode = resolved.lstat().st_mode
    except OSError as e:
        raise ValueError("yt-dlp reported an unreadable output path") from e
    if not resolved.is_relative_to(temp_root):
        raise ValueError("yt-dlp reported an output path outside the download directory")
    if not stat.S_ISREG(mode):
        raise ValueError("yt-dlp reported a non-regular output file")
    return resolved


_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_HARDLINK_UNSUPPORTED_ERRNOS = frozenset({
    errno.EPERM,
    errno.EOPNOTSUPP,
    errno.ENOTSUP,
    errno.EMLINK,
})
_RENAME_NOREPLACE_UNSUPPORTED_ERRNOS = frozenset({
    errno.EINVAL,
    errno.ENOSYS,
    errno.EOPNOTSUPP,
    errno.ENOTSUP,
})
_MAX_PLACE_ATTEMPTS = 1000


def _placement_retry_exhausted(directory: Path, stem: str) -> FileExistsError:
    return FileExistsError(
        errno.EEXIST,
        f"Could not place file after {_MAX_PLACE_ATTEMPTS} attempts",
        str(directory / f"{stem}.mp4"),
    )


def _load_renameat2():
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        fn = libc.renameat2
    except (AttributeError, OSError):
        return None
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    return fn


_RENAMEAT2 = _load_renameat2()


def _rename_noreplace(src: Path, dst: Path) -> None:
    """Atomically rename src to dst without overwriting an existing file via Linux renameat2."""
    if _RENAMEAT2 is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS), str(src), None, str(dst))
    ctypes.set_errno(0)
    if _RENAMEAT2(_AT_FDCWD, os.fsencode(src), _AT_FDCWD, os.fsencode(dst), _RENAME_NOREPLACE) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(src), None, str(dst))


def _place_with_renameat2(src: Path, directory: Path, stem: str) -> Path | None:
    """Atomically rename src into directory using RENAME_NOREPLACE, or return None if unsupported."""
    for _ in range(_MAX_PLACE_ATTEMPTS):
        target = unique_path(directory, stem)
        try:
            _rename_noreplace(src, target)
        except FileExistsError:
            continue
        except OSError as e:
            if e.errno in _RENAME_NOREPLACE_UNSUPPORTED_ERRNOS:
                return None
            raise
        return target
    raise _placement_retry_exhausted(directory, stem)


def _copy_exclusive(src: Path, directory: Path, stem: str) -> Path:
    """Claim a unique target with O_CREAT | O_EXCL and copy src bytes into it."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    for _ in range(_MAX_PLACE_ATTEMPTS):
        target = unique_path(directory, stem)
        try:
            fd = os.open(target, flags, 0o666)
        except FileExistsError:
            continue
        break
    else:
        raise _placement_retry_exhausted(directory, stem)
    out_f = None
    try:
        out_f = os.fdopen(fd, "wb")
        with out_f, open(src, "rb") as in_f:
            shutil.copyfileobj(in_f, out_f)
    except BaseException:
        if out_f is None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            target.unlink(missing_ok=True)
        raise
    # Some filesystems (FAT, some network mounts) refuse chmod; the copy is still good.
    with contextlib.suppress(OSError):
        shutil.copymode(src, target)
    return target


_PROBE_ATTEMPTS = 8


def _place_across_filesystems(src: Path, directory: Path, stem: str) -> Path:
    """Copy src into a unique hidden staging file in directory, then atomically place it."""
    fd, partial_name = tempfile.mkstemp(dir=directory, prefix=".bvd-partial-", suffix=".tmp")
    partial = Path(partial_name)
    probe_created: Path | None = None
    need_copy_fallback = False
    try:
        os.close(fd)
        placement_mode: str | None = None
        hardlink_unsupported = False
        for attempt in range(_PROBE_ATTEMPTS):
            suffix = ".probe" if attempt == 0 else f".{attempt}.probe"
            probe = partial.with_name(f"{partial.name}{suffix}")
            try:
                os.link(partial, probe)
            except FileExistsError:
                continue
            except OSError as e:
                if e.errno not in _HARDLINK_UNSUPPORTED_ERRNOS:
                    raise
                hardlink_unsupported = True
                break
            probe_created = probe
            probe.unlink(missing_ok=True)
            probe_created = None
            placement_mode = "link"
            break
        else:
            # Every probe name was taken by someone else: that proves nothing about hard-link
            # support, so keep the atomic path (its own loop falls back on unsupported errors).
            placement_mode = "link"

        if hardlink_unsupported:
            for attempt in range(_PROBE_ATTEMPTS):
                suffix = ".probe" if attempt == 0 else f".{attempt}.probe"
                probe = partial.with_name(f"{partial.name}{suffix}")
                try:
                    _rename_noreplace(partial, probe)
                except FileExistsError:
                    continue
                except OSError as e:
                    if e.errno not in _RENAME_NOREPLACE_UNSUPPORTED_ERRNOS:
                        raise
                    break
                partial = probe
                placement_mode = "renameat2"
                break
            else:
                # Name collisions are not evidence that renameat2 is unsupported; keep it atomic.
                placement_mode = "renameat2"

        if placement_mode is None:
            need_copy_fallback = True
        else:
            shutil.copyfile(src, partial)
            # Some filesystems (FAT, some network mounts) refuse chmod; the copy is still good.
            with contextlib.suppress(OSError):
                shutil.copymode(src, partial)
            if placement_mode == "link":
                for _ in range(_MAX_PLACE_ATTEMPTS):
                    target = unique_path(directory, stem)
                    try:
                        os.link(partial, target)
                    except FileExistsError:
                        continue
                    except OSError as e:
                        if e.errno not in _HARDLINK_UNSUPPORTED_ERRNOS:
                            raise
                        placed = _place_with_renameat2(partial, directory, stem)
                        if placed is not None:
                            target = placed
                        else:
                            need_copy_fallback = True
                    break
                else:
                    raise _placement_retry_exhausted(directory, stem)
            else:
                placed = _place_with_renameat2(partial, directory, stem)
                if placed is not None:
                    target = placed
                else:
                    need_copy_fallback = True
    finally:
        if probe_created is not None:
            with contextlib.suppress(OSError):
                probe_created.unlink(missing_ok=True)
        partial.unlink(missing_ok=True)
    if need_copy_fallback:
        target = _copy_exclusive(src, directory, stem)
    src.unlink(missing_ok=True)
    return target


def place_file(src: Path, directory: Path, stem: str) -> Path:
    """Move src into directory as "<stem>.mp4" (or "<stem> (N).mp4"), never overwriting anything.

    Prefers os.link (atomic, never overwrites). On filesystems without hard links (FAT, exFAT,
    SMB, FUSE), falls back to Linux renameat2(RENAME_NOREPLACE), and finally to an exclusive-create
    (O_CREAT | O_EXCL) copy when renameat2 is also unsupported.
    """
    for _ in range(_MAX_PLACE_ATTEMPTS):
        target = unique_path(directory, stem)
        try:
            os.link(src, target)
        except FileExistsError:
            continue
        except OSError as e:
            if e.errno == errno.EXDEV:
                # ~/.cache and Downloads are on different filesystems: stage once in a unique file.
                return _place_across_filesystems(src, directory, stem)
            if e.errno not in _HARDLINK_UNSUPPORTED_ERRNOS:
                raise
            break
        src.unlink(missing_ok=True)
        return target
    else:
        raise _placement_retry_exhausted(directory, stem)

    try:
        placed = _place_with_renameat2(src, directory, stem)
    except OSError as e:
        if e.errno == errno.EXDEV:
            return _place_across_filesystems(src, directory, stem)
        raise
    if placed is not None:
        return placed

    target = _copy_exclusive(src, directory, stem)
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
