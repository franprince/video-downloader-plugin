"""Where things live on this machine, and which tools are installed."""

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

_TOOLS_CACHE_TTL = 60.0
_tools_cache_lock = threading.Lock()
_tools_cache: tuple[str, float, dict] | None = None


def clear_tools_cache() -> None:
    global _tools_cache
    with _tools_cache_lock:
        _tools_cache = None


def find_tools() -> dict:
    global _tools_cache
    path_env = os.environ.get("PATH", "")
    now = time.monotonic()
    with _tools_cache_lock:
        if _tools_cache is not None:
            cached_path, cached_at, cached_result = _tools_cache
            if cached_path == path_env and (now - cached_at) < _TOOLS_CACHE_TTL:
                return dict(cached_result)

    ytdlp = None
    if shutil.which("yt-dlp"):
        try:
            ytdlp = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True,
                                   timeout=15).stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            ytdlp = None
    result = {"ytDlp": ytdlp, "ffmpeg": bool(shutil.which("ffmpeg")), "node": bool(shutil.which("node"))}
    if ytdlp is not None:
        with _tools_cache_lock:
            _tools_cache = (path_env, time.monotonic(), dict(result))
    return result


def downloads_dir() -> Path:
    try:
        out = subprocess.run(["xdg-user-dir", "DOWNLOAD"], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    path = Path(out) if out else None
    if path is None or path == Path.home():  # xdg-user-dir answers $HOME when the dir isn't configured
        return Path.home() / "Downloads"
    return path


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "brave-video-downloader"
