"""Output filenames: keep the title as it is, minus what Linux can't store."""

import os
import re
from pathlib import Path

# ext4 allows 255 bytes per name. 200 leaves room for " (99)" and ".mp4"
# (cross-filesystem staging uses a short ".bvd-partial-<random>.tmp" name).
DEFAULT_MAX_BYTES = 200

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SPACES = re.compile(r"\s+")


def _tidy(text: str) -> str:
    return text.strip().strip(".").strip()


def sanitize_title(title: str | None, max_bytes: int = DEFAULT_MAX_BYTES) -> str:
    text = (title or "").replace("/", "-")
    text = _CONTROL.sub(" ", text)
    text = _tidy(_SPACES.sub(" ", text))
    text = _tidy(text.encode("utf-8")[:max_bytes].decode("utf-8", "ignore"))
    return text or "video"


def unique_path(directory: Path, stem: str) -> Path:
    candidate = directory / f"{stem}.mp4"
    n = 1
    while os.path.lexists(candidate):
        candidate = directory / f"{stem} ({n}).mp4"
        n += 1
    return candidate

