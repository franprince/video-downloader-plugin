"""Show a file in the file manager (Dolphin) with it selected."""

import logging
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)


def reveal_command(path: Path) -> list[str]:
    # as_uri() percent-encodes quotes, so the URI is safe inside the GVariant string.
    return ["gdbus", "call", "--session", "--dest", "org.freedesktop.FileManager1",
            "--object-path", "/org/freedesktop/FileManager1", "--method", "org.freedesktop.FileManager1.ShowItems",
            f"['{path.as_uri()}']", ""]


def reveal(path: Path) -> None:
    try:
        subprocess.run(reveal_command(path), check=True, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("FileManager1.ShowItems failed (%s), opening the folder instead", e)
        parent = path.parent
        if not parent.is_dir():
            raise ValueError("Parent folder not found.") from e
        try:
            subprocess.Popen(["xdg-open", str(parent)], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as popen_err:
            raise RuntimeError("Could not open file manager.") from popen_err
