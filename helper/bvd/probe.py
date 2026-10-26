"""Probe a URL with yt-dlp -J and summarize it for the popup."""

import re

_LOGIN = re.compile(r"Sign in|Private video|members-only|This video is private", re.IGNORECASE)
_DRM = re.compile(r"\bDRM\b")
_MAX_ERROR = 300


def parse_probe(info: dict, kind: str, fallback_title: str | None = None) -> dict:
    formats = info.get("formats") or []
    clear = [f for f in formats if not f.get("has_drm")]
    heights = sorted({f["height"] for f in clear if f.get("height") and f.get("vcodec") != "none"}, reverse=True)
    title = (fallback_title or info.get("title") or "") if kind == "stream" else (info.get("title") or "")
    return {
        "isPlaylist": info.get("_type") == "playlist",
        "title": title,
        "thumbnail": info.get("thumbnail") or None,
        "duration": info.get("duration") or None,
        "extractor": info.get("extractor_key") or info.get("extractor") or "",
        "live": bool(info.get("is_live")) or info.get("live_status") in ("is_live", "is_upcoming"),
        "drm": bool(formats) and not clear,
        "heights": heights,
        "childUrls": [f["url"] for f in formats if (f.get("protocol") or "").startswith("m3u8") and f.get("url")],
        "useCookies": False,
    }


def needs_login(output: str) -> bool:
    return bool(_LOGIN.search(output))


def is_drm_error(output: str) -> bool:
    return bool(_DRM.search(output))


def short_error(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR:")]
    if errors:
        text = errors[-1][len("ERROR:"):].strip()
    elif lines:
        text = lines[-1]
    else:
        return "yt-dlp failed"
    return text if len(text) <= _MAX_ERROR else text[:_MAX_ERROR - 1] + "…"
