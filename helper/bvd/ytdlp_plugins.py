"""Use the same repository-local yt-dlp fixes for matching and subprocesses."""

from functools import cache
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins"


@cache
def load_plugins() -> None:
    from yt_dlp.globals import plugin_dirs
    from yt_dlp.plugins import load_all_plugins

    directory = str(PLUGIN_DIR)
    if directory not in plugin_dirs.value:
        plugin_dirs.value = [*plugin_dirs.value, directory]
    load_all_plugins()
