"""The native messaging host: read requests from Brave, dispatch, reply."""

import contextlib
import hashlib
import json
import logging
import os
import queue
import shutil
import signal
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import BinaryIO

from .downloads import DownloadManager, sweep_stale_work_dirs
from .env import cache_dir, downloads_dir, find_tools
from .framing import FramingError, MessageTooLarge, encode_message, read_message, write_encoded_message
from .hls import close_hls_pool
from . import matching
from .probe import run_probe
from .proxy import SSRFGuardProxy
from .reveal import reveal
from .thumbnail import close_thumbnail_pool, fetch_thumbnail

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
PROBE_WORKERS = 4
MAX_PENDING_PROBES = 8
REVEAL_WORKERS = 2
THUMBNAIL_WORKERS = 4
WRITER_JOIN_TIMEOUT = 5.0
PROBE_JOIN_TIMEOUT = 5.0


def _hashable_field(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _resolve_strict_path(path: Path, missing_message: str) -> Path:
    try:
        return path.resolve(strict=True)
    except FileNotFoundError as e:
        raise ValueError(missing_message) from e
    except PermissionError as e:
        raise ValueError("Permission denied accessing the file.") from e
    except (OSError, RuntimeError) as e:
        raise ValueError("Could not access the file.") from e


def _probe_dedup_key(msg: dict) -> tuple | None:
    """Key for sharing one yt-dlp probe between identical concurrent requests, or None to run alone.

    Runs on the reader loop, so a malformed message must not raise here: it just isn't shared."""
    try:
        return _compute_probe_dedup_key(msg)
    except Exception:  # noqa: BLE001 - e.g. unsortable header values; probe it on its own
        return None


def _compute_probe_dedup_key(msg: dict) -> tuple | None:
    if bool(msg.get("incognito")):
        return None
    url = msg.get("url")
    if not isinstance(url, str) or not url:
        return None
    raw_cookies = msg.get("cookies")
    if isinstance(raw_cookies, list):
        canon_cookies: object = sorted(
            json.dumps(cookie, sort_keys=True, separators=(",", ":"), default=str)
            for cookie in raw_cookies
        )
    else:
        canon_cookies = raw_cookies
    raw_headers = msg.get("headers")
    if isinstance(raw_headers, dict):
        canon_headers: object = sorted((str(k).lower(), v) for k, v in raw_headers.items())
    else:
        canon_headers = raw_headers
    auth_payload = json.dumps(
        {
            "cookies": canon_cookies,
            "headers": canon_headers,
            "referer": msg.get("referer"),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    auth_digest = hashlib.sha256(auth_payload.encode("utf-8")).hexdigest()
    return (
        url,
        _hashable_field(msg.get("kind")),
        _hashable_field(msg.get("streamKind")),
        _hashable_field(msg.get("extractor")),
        _hashable_field(msg.get("cookieStoreId")),
        auth_digest,
    )


class _ProbeJob:
    def __init__(self, msg: dict, key: tuple | None):
        self.msg = msg
        self.key = key
        self.waiters: dict[object, object] = {msg.get("id"): msg.get("title")}
        self.cancel_event = threading.Event()
        self.started = False


class Host:
    def __init__(self, inp: BinaryIO, out: BinaryIO, *, ytdlp_cmd: Sequence[str], downloads_dir: Path,
                 work_dir: Path, max_probe_workers: int = PROBE_WORKERS,
                 max_pending_probes: int = MAX_PENDING_PROBES):
        self._in = inp
        self._out = out
        self._ytdlp_cmd = list(ytdlp_cmd)
        self._downloads_dir = downloads_dir
        self._work_dir = work_dir
        self._out_queue: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self._out_closed = threading.Event()
        self._writer_thread = threading.Thread(target=self._writer_loop, name="stdout-writer", daemon=True)
        self._writer_thread.start()
        self._hello_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hello")
        self._match_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="match")
        self._reveal_pool = ThreadPoolExecutor(max_workers=REVEAL_WORKERS, thread_name_prefix="reveal")
        self._thumbnail_pool = ThreadPoolExecutor(max_workers=THUMBNAIL_WORKERS, thread_name_prefix="thumb")
        self._max_pending_probes = max_pending_probes
        self._probe_cond = threading.Condition()
        self._probe_queue: deque[_ProbeJob] = deque()
        self._probe_active = 0
        self._probe_shutdown = False
        self._in_flight_by_url: dict[tuple, _ProbeJob] = {}
        self._jobs_by_id: dict[object, _ProbeJob] = {}
        self._probe_threads = [
            threading.Thread(target=self._probe_worker, name=f"probe-{i}", daemon=True)
            for i in range(max_probe_workers)
        ]
        for thread in self._probe_threads:
            thread.start()
        self._proxy = SSRFGuardProxy()
        self._manager = DownloadManager(self._send, downloads_dir, work_dir, ytdlp_cmd, proxy_url=self._proxy.url)
        self._inline: dict[str, Callable[[dict], dict]] = {
            "download": self._download,
            "cancel": self._cancel,
            "cancel_probe": self._cancel_probe,
        }

    def run(self) -> int:
        try:
            while True:
                try:
                    msg = read_message(self._in)
                except (FramingError, ValueError) as e:
                    log.error("bad message from the browser, stopping: %s", e)
                    break
                if msg is None:
                    break
                if isinstance(msg, dict):
                    self._dispatch(msg)
                else:
                    log.error("ignoring a message that isn't a JSON object")
        finally:
            # Also runs on SIGTERM (see main), so no yt-dlp outlives the helper.
            # Mask SIGTERM while tearing down (including on stdin EOF or framing error) so a
            # follow-up SIGTERM from the browser cannot abort cleanup before work_dir is removed.
            prev_sigterm = None
            if threading.current_thread() is threading.main_thread():
                prev_sigterm = signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                # Stop yt-dlp for downloads and probes first, then give a file being placed a short
                # wait: Brave may kill the helper about 2 s after closing the pipe.
                self._manager.cancel_all(join=False)
                self._shutdown_probes()
                self._manager.join_threads()
                close_hls_pool()
                self._proxy.close()
                self._thumbnail_pool.shutdown(wait=True, cancel_futures=True)
                close_thumbnail_pool()
                self._reveal_pool.shutdown(wait=True, cancel_futures=True)
                self._match_pool.shutdown(wait=True, cancel_futures=True)
                self._hello_pool.shutdown(wait=True, cancel_futures=True)
                self._shutdown_writer()
                shutil.rmtree(self._work_dir, ignore_errors=True)
            finally:
                if prev_sigterm is not None and prev_sigterm is not _handle_sigterm:
                    signal.signal(signal.SIGTERM, prev_sigterm)
        return 0

    def _writer_loop(self) -> None:
        while True:
            body = self._out_queue.get()
            if body is None:
                return
            try:
                write_encoded_message(self._out, body)
            except OSError as e:  # The browser went away.
                log.warning("could not write to the browser: %s", e)
                self._out_closed.set()
                return

    def _shutdown_writer(self) -> None:
        self._out_queue.put(None)
        self._writer_thread.join(timeout=WRITER_JOIN_TIMEOUT)
        self._out_closed.set()

    def _send(self, obj: dict) -> None:
        if self._out_closed.is_set():
            return
        try:
            body = encode_message(obj)
        except MessageTooLarge:
            log.error("dropping oversized message %s", obj.get("id", obj.get("event")))
            if "id" not in obj:
                return
            body = encode_message({"id": obj["id"], "ok": False, "error": "reply too large"})
        if not self._out_closed.is_set():
            self._out_queue.put(body)

    def _dispatch(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind in self._inline:
            self._reply(msg, self._inline[kind])
        elif kind == "hello":
            self._hello_pool.submit(self._reply, msg, self._hello)
        elif kind == "match":
            self._match_pool.submit(self._reply, msg, self._match)
        elif kind == "probe":
            self._submit_probe(msg)
        elif kind == "reveal":
            self._reveal_pool.submit(self._reply, msg, self._reveal)
        elif kind == "fetch_thumbnail":
            self._thumbnail_pool.submit(self._reply, msg, self._fetch_thumbnail)
        else:
            self._send({"id": msg.get("id"), "ok": False, "error": f"unknown request type: {kind}"})

    def _reply(self, msg: dict, handler: Callable[[dict], dict]) -> None:
        try:
            body = handler(msg)
        except Exception as e:
            log.exception("%s failed", msg.get("type"))
            body = {"ok": False, "error": str(e) or type(e).__name__}
        self._send({"id": msg.get("id"), "ok": True, **body})

    def _submit_probe(self, msg: dict) -> None:
        req_id = msg.get("id")
        key = _probe_dedup_key(msg)
        rejected = False
        with self._probe_cond:
            if self._probe_shutdown:
                rejected = True
            elif key is not None and key in self._in_flight_by_url:
                job = self._in_flight_by_url[key]
                job.waiters[req_id] = msg.get("title")
                self._jobs_by_id[req_id] = job
            elif self._probe_active + len(self._probe_queue) >= self._max_pending_probes:
                rejected = True
            else:
                job = _ProbeJob(msg, key)
                if key is not None:
                    self._in_flight_by_url[key] = job
                self._jobs_by_id[req_id] = job
                if msg.get("priority"):
                    self._probe_queue.appendleft(job)
                else:
                    self._probe_queue.append(job)
                self._probe_cond.notify()
        if rejected:
            self._send({"id": req_id, "ok": False, "error": "probe queue full"})

    def _probe_worker(self) -> None:
        while True:
            with self._probe_cond:
                while not self._probe_queue and not self._probe_shutdown:
                    self._probe_cond.wait()
                if self._probe_shutdown:
                    return
                job = self._probe_queue.popleft()
                if job.cancel_event.is_set() or not job.waiters:
                    continue
                job.started = True
                self._probe_active += 1
            is_stream = job.msg.get("kind") == "stream"
            probe_msg = job.msg
            if is_stream and "title" in probe_msg:
                probe_msg = {k: v for k, v in probe_msg.items() if k != "title"}
            try:
                body = self._probe(probe_msg, job.cancel_event)
            except Exception as e:
                log.exception("probe failed")
                body = {"ok": False, "error": str(e) or type(e).__name__}
            with self._probe_cond:
                self._probe_active -= 1
                if job.key is not None and self._in_flight_by_url.get(job.key) is job:
                    del self._in_flight_by_url[job.key]
                waiters = list(job.waiters.items())
                job.waiters.clear()
                for wid, _ in waiters:
                    if self._jobs_by_id.get(wid) is job:
                        del self._jobs_by_id[wid]
            raw_info = body.get("info") if is_stream and isinstance(body, dict) and body.get("ok", True) else None
            for wid, waiter_title in waiters:
                reply_body = body
                if isinstance(raw_info, dict) and isinstance(waiter_title, str) and waiter_title:
                    reply_body = {**body, "info": {**raw_info, "title": waiter_title}}
                self._send({"id": wid, "ok": True, **reply_body})

    def _cancel_probe_id(self, req_id: object) -> None:
        cancelled = False
        with self._probe_cond:
            job = self._jobs_by_id.pop(req_id, None)
            if job is not None:
                job.waiters.pop(req_id, None)
                cancelled = True
                if not job.waiters:
                    job.cancel_event.set()
                    if job.key is not None and self._in_flight_by_url.get(job.key) is job:
                        del self._in_flight_by_url[job.key]
                    if not job.started:
                        with contextlib.suppress(ValueError):
                            self._probe_queue.remove(job)
        if cancelled:
            self._send({"id": req_id, "ok": False, "error": "Probe cancelled", "cancelled": True})

    def _shutdown_probes(self) -> None:
        with self._probe_cond:
            self._probe_shutdown = True
            for job in list(self._jobs_by_id.values()):
                job.cancel_event.set()
                job.waiters.clear()
            for job in self._probe_queue:
                job.cancel_event.set()
                job.waiters.clear()
            self._probe_queue.clear()
            self._in_flight_by_url.clear()
            self._jobs_by_id.clear()
            self._probe_cond.notify_all()
        deadline = time.monotonic() + PROBE_JOIN_TIMEOUT
        for thread in self._probe_threads:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
            if thread.is_alive():
                log.warning("timed out waiting for probe worker %s to exit", thread.name)

    def _hello(self, msg: dict) -> dict:
        return {"version": PROTOCOL_VERSION, **find_tools(), "downloadDir": str(self._downloads_dir)}

    def _match(self, msg: dict) -> dict:
        return {"extractor": matching.match_url(msg["url"])}

    def _probe(self, msg: dict, cancel_event: threading.Event | None = None) -> dict:
        return run_probe(msg, self._work_dir, self._ytdlp_cmd, cancel_event=cancel_event, proxy_url=self._proxy.url)

    def _download(self, msg: dict) -> dict:
        self._manager.start(msg)
        return {}

    def _cancel(self, msg: dict) -> dict:
        self._manager.cancel(msg["downloadId"])
        return {}

    def _cancel_probe(self, msg: dict) -> dict:
        ids = msg.get("requestIds")
        if ids is None and "requestId" in msg:
            ids = [msg["requestId"]]
        for req_id in ids or []:
            self._cancel_probe_id(req_id)
        return {}

    def _reveal(self, msg: dict) -> dict:
        raw_path = msg.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("reveal path is required")
        downloads_root = _resolve_strict_path(self._downloads_dir, "Downloads folder not found.")
        resolved = _resolve_strict_path(Path(raw_path), "File not found. It may have been moved or deleted.")
        if not resolved.is_relative_to(downloads_root):
            raise ValueError("path is outside downloads directory")
        if not resolved.is_file():
            raise ValueError("path is not a regular file")
        reveal(resolved)
        return {}

    def _fetch_thumbnail(self, msg: dict) -> dict:
        return {"dataUrl": fetch_thumbnail(msg.get("url"))}


def _handle_sigterm(_signum: int, _frame: object) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    sys.exit(0)


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="bvd-helper %(levelname)s %(name)s: %(message)s")
    out = sys.stdout.buffer
    sys.stdout = sys.stderr  # A stray print() must never corrupt the message stream.
    ytdlp_cmd = json.loads(os.environ.get("BVD_YTDLP_CMD") or '["yt-dlp"]')
    target = Path(os.environ["BVD_DOWNLOAD_DIR"]) if os.environ.get("BVD_DOWNLOAD_DIR") else downloads_dir()
    target.mkdir(parents=True, exist_ok=True)
    work_base = cache_dir() / "work"
    sweep_stale_work_dirs(work_base)
    signal.signal(signal.SIGTERM, _handle_sigterm)  # unwinds through Host.run's cleanup
    host = Host(sys.stdin.buffer, out, ytdlp_cmd=ytdlp_cmd, downloads_dir=target,
                work_dir=work_base / str(os.getpid()))
    return host.run()
