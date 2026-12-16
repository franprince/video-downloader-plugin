"""The native messaging host: read requests from Brave, dispatch, reply."""

import json
import logging
import os
import shutil
import signal
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import BinaryIO

from .downloads import DownloadManager, sweep_stale_work_dirs
from .env import cache_dir, downloads_dir, find_tools
from .framing import FramingError, MessageTooLarge, read_message, write_message
from .matching import match_url
from .probe import run_probe
from .reveal import reveal

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1


class Host:
    def __init__(self, inp: BinaryIO, out: BinaryIO, *, ytdlp_cmd: Sequence[str], downloads_dir: Path,
                 work_dir: Path):
        self._in = inp
        self._out = out
        self._ytdlp_cmd = list(ytdlp_cmd)
        self._downloads_dir = downloads_dir
        self._work_dir = work_dir
        self._write_lock = threading.Lock()
        self._probe_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="probe")
        self._reveal_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="reveal")
        self._cancel_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="cancel")
        self._manager = DownloadManager(self._send, downloads_dir, work_dir, ytdlp_cmd)
        self._inline: dict[str, Callable[[dict], dict]] = {
            "hello": self._hello, "match": self._match, "download": self._download}
        self._background: dict[str, tuple[Callable[[dict], dict], ThreadPoolExecutor]] = {
            "probe": (self._probe, self._probe_pool),
            "reveal": (self._reveal, self._reveal_pool),
            "cancel": (self._cancel, self._cancel_pool),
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
            self._manager.cancel_all()
            self._probe_pool.shutdown(wait=True, cancel_futures=True)
            self._reveal_pool.shutdown(wait=True, cancel_futures=True)
            self._cancel_pool.shutdown(wait=True, cancel_futures=True)
            shutil.rmtree(self._work_dir, ignore_errors=True)
        return 0

    def _send(self, obj: dict) -> None:
        with self._write_lock:
            try:
                write_message(self._out, obj)
            except MessageTooLarge:
                log.error("dropping oversized message %s", obj.get("id", obj.get("event")))
                if "id" in obj:
                    write_message(self._out, {"id": obj["id"], "ok": False, "error": "reply too large"})
            except OSError as e:  # The browser went away.
                log.warning("could not write to the browser: %s", e)

    def _dispatch(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind in self._inline:
            self._reply(msg, self._inline[kind])
        elif kind in self._background:
            handler, pool = self._background[kind]
            pool.submit(self._reply, msg, handler)
        else:
            self._send({"id": msg.get("id"), "ok": False, "error": f"unknown request type: {kind}"})

    def _reply(self, msg: dict, handler: Callable[[dict], dict]) -> None:
        try:
            body = handler(msg)
        except Exception as e:
            log.exception("%s failed", msg.get("type"))
            body = {"ok": False, "error": str(e) or type(e).__name__}
        self._send({"id": msg.get("id"), "ok": True, **body})

    def _hello(self, msg: dict) -> dict:
        return {"version": PROTOCOL_VERSION, **find_tools(), "downloadDir": str(self._downloads_dir)}

    def _match(self, msg: dict) -> dict:
        return {"extractor": match_url(msg["url"])}

    def _probe(self, msg: dict) -> dict:
        return run_probe(msg, self._work_dir, self._ytdlp_cmd)

    def _download(self, msg: dict) -> dict:
        self._manager.start(msg)
        return {}

    def _cancel(self, msg: dict) -> dict:
        self._manager.cancel(msg["downloadId"])
        return {}

    def _reveal(self, msg: dict) -> dict:
        reveal(Path(msg["path"]))
        return {}


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="bvd-helper %(levelname)s %(name)s: %(message)s")
    out = sys.stdout.buffer
    sys.stdout = sys.stderr  # A stray print() must never corrupt the message stream.
    ytdlp_cmd = json.loads(os.environ.get("BVD_YTDLP_CMD") or '["yt-dlp"]')
    target = Path(os.environ["BVD_DOWNLOAD_DIR"]) if os.environ.get("BVD_DOWNLOAD_DIR") else downloads_dir()
    target.mkdir(parents=True, exist_ok=True)
    work_base = cache_dir() / "work"
    sweep_stale_work_dirs(work_base)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # unwinds through Host.run's cleanup
    host = Host(sys.stdin.buffer, out, ytdlp_cmd=ytdlp_cmd, downloads_dir=target,
                work_dir=work_base / str(os.getpid()))
    return host.run()
