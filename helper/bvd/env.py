"""Where things live on this machine, and which tools are installed."""

import os
import shutil
import subprocess
from pathlib import Path


def find_tools() -> dict:
    ytdlp = None
    if shutil.which("yt-dlp"):
        try:
            ytdlp = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True,
                                   timeout=15).stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            ytdlp = None
    return {"ytDlp": ytdlp, "ffmpeg": bool(shutil.which("ffmpeg")), "node": bool(shutil.which("node"))}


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
