"""Does yt-dlp have a dedicated extractor for this URL? A local check, no network."""

from functools import cache

from .ytdlp_plugins import load_plugins


@cache
def _extractors() -> list:
    from yt_dlp.extractor import gen_extractor_classes  # about 0.3 s, so load once

    load_plugins()
    return [c for c in gen_extractor_classes() if c.ie_key() != "Generic"]


def match_url(url: str) -> str | None:
    if not url.startswith(("http://", "https://")):
        return None
    for extractor in _extractors():
        if extractor.suitable(url):
            # Use yt-dlp's own pick (the first match). Playlist-only pages fall through,
            # so they never trigger a network probe.
            if getattr(extractor, "_RETURN_TYPE", None) in ("video", "any") and extractor.working():
                return extractor.ie_key()
            return None
    return None
