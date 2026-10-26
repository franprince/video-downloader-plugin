"""Small HLS playlist reader: live or finished, and total duration."""

import http.cookiejar
import re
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
    if cookie_path:
        from yt_dlp.cookies import YoutubeDLCookieJar  # handles #HttpOnly_ lines and 0 = session

        jar = YoutubeDLCookieJar(str(cookie_path))
        jar.load()
    else:
        jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    request = urllib.request.Request(url, headers=dict(headers or {}))
    with opener.open(request, timeout=timeout) as response:
        return response.read(_MAX_BYTES).decode("utf-8", "replace")
