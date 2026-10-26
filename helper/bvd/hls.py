"""Small HLS playlist reader: live or finished, and total duration."""

import http.cookiejar
import re
import urllib.parse
import urllib.request
from pathlib import Path

_EXTINF = re.compile(r"^#EXTINF:\s*([0-9.]+)", re.MULTILINE)
_MAX_BYTES = 2 * 1024 * 1024


def hls_summary(text: str) -> dict:
    if "#EXT-X-STREAM-INF" in text:
        return {"master": True, "live": False, "duration": None}
    durations = [float(d) for d in _EXTINF.findall(text)]
    finished = "#EXT-X-ENDLIST" in text or "#EXT-X-PLAYLIST-TYPE:VOD" in text
    return {"master": False, "live": not finished, "duration": round(sum(durations), 3) if durations else None}


def fetch_text(url: str, headers: dict, cookie_path: Path | None, timeout: float = 15) -> str:
    # The URL can come from a remote playlist, so only plain web fetches are allowed:
    # no file:, ftp: or data: URLs, not even through a redirect.
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise ValueError(f"refusing to fetch non-HTTP URL: {url[:100]}")
    if cookie_path:
        from yt_dlp.cookies import YoutubeDLCookieJar  # handles #HttpOnly_ lines and 0 = session

        jar = YoutubeDLCookieJar(str(cookie_path))
        jar.load()
    else:
        jar = http.cookiejar.CookieJar()
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(),
                    urllib.request.HTTPRedirectHandler(), urllib.request.HTTPDefaultErrorHandler(),
                    urllib.request.HTTPErrorProcessor(), urllib.request.HTTPCookieProcessor(jar)):
        opener.add_handler(handler)
    request = urllib.request.Request(url, headers=dict(headers or {}))
    with opener.open(request, timeout=timeout) as response:
        return response.read(_MAX_BYTES).decode("utf-8", "replace")
