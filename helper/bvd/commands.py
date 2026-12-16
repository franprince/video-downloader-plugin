"""yt-dlp command lines for probing and downloading."""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from .ytdlp_plugins import PLUGIN_DIR

# These three produce the lines ProgressTracker parses.
PROGRESS_TEMPLATE = ("download:BVD-PROGRESS %(info.format_id)j "
                     "%(progress.{status,downloaded_bytes,total_bytes,total_bytes_estimate,speed,eta,"
                     "fragment_index,fragment_count})j")
PARTS_PRINT = "before_dl:BVD-PARTS %(format_id)j %(requested_formats.:.{format_id,filesize,filesize_approx})j"
DONE_PRINT = "after_move:BVD-DONE %(filepath)j"

# Projected probe templates parsed by probe._parse_probe_stdout.
PROBE_PRINT = (
    "video:BVD-PROBE "
    "%(.{_type,title,thumbnail,duration,extractor_key,extractor,is_live,live_status})j "
    "%(formats.:.{has_drm,height,vcodec,protocol,url})j"
)
PROBE_PLAYLIST_PRINT = (
    "playlist:BVD-PROBE-PLAYLIST "
    "%(.{_type,title,thumbnail,duration,extractor_key,extractor,is_live,live_status})j"
)

_JSON_DECODER = json.JSONDecoder()


def decode_json_value(text: str) -> tuple[object, int]:
    """Decode one JSON value from the start of text, returning (value, end_index)."""
    return _JSON_DECODER.raw_decode(text)


def parse_json_values(text: str) -> list:
    """Parse whitespace-separated JSON values, e.g. '\"133\" {\"status\": ...}'."""
    values, pos = [], 0
    while True:
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text):
            return values
        value, pos = _JSON_DECODER.raw_decode(text, pos)
        values.append(value)

# Highest resolution first; at equal resolution prefer H.264 + AAC.
_SORT_TAIL = "fps,vcodec:h264,acodec:aac"

# Replay header allowlist matching extension/lib/request.js.
_ALLOWED_HEADERS = {
    "referer": "Referer",
    "origin": "Origin",
    "user-agent": "User-Agent",
}
_FORBIDDEN_HEADER_CHARS = ("\r", "\n", "\x00")


def _validate_header_string(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"invalid {label}: expected string")
    if any(ch in value for ch in _FORBIDDEN_HEADER_CHARS):
        raise ValueError(f"invalid {label}: contains control characters")
    return value


def validate_headers(headers: object, referer: object = None) -> tuple[dict[str, str], str | None]:
    """Validate and canonicalize request headers and referer against the allowlist.

    Returns (extra_headers, referer) where extra_headers maps canonical non-Referer
    allowlisted header names (Origin, User-Agent) to validated values, and referer is
    the validated Referer value (from headers if present, else the referer argument)
    or None.
    """
    validated_referer = _validate_header_string(referer, "referer") if referer is not None else None
    if headers is None:
        return {}, validated_referer
    if not isinstance(headers, Mapping):
        raise ValueError("invalid headers: expected mapping")
    extra: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        name = _validate_header_string(raw_name, "header name")
        canonical = _ALLOWED_HEADERS.get(name.lower())
        if canonical is None:
            raise ValueError(f"disallowed header: {name}")
        value = _validate_header_string(raw_value, f"header {canonical!r} value")
        if canonical == "Referer":
            validated_referer = value
        else:
            extra[canonical] = value
    return extra, validated_referer


def _validate_height(height: object) -> int | None:
    if height is None:
        return None
    if not isinstance(height, int) or isinstance(height, bool) or height <= 0:
        raise ValueError(f"invalid height: {height!r}")
    return height


def validate_download_request(req: dict) -> None:
    """Raise ValueError if the request fields that end up on the yt-dlp command line are invalid."""
    validate_headers(req.get("headers"), req.get("referer"))
    _validate_height(req.get("height"))


# Only permit public HTTP/HTTPS media protocols (including our Bilibili HTTP range plugin).
# Exclude `m3u8` (which selects FFmpegFD); HLS streams must use `m3u8_native` (HlsFD).
# yt-dlp wants the "?" (also accept entries without the field) after the operator.
ALLOWED_PROTOCOLS_FILTER = (
    "protocol~=?^(?:https?|m3u8_native|http_dash_segments|bvd_http_ranges)"
    r"(?:\+(?:https?|m3u8_native|http_dash_segments|bvd_http_ranges))*$"
)
FFMPEG_PROTOCOL_WHITELIST = "ffmpeg_i:-protocol_whitelist file,pipe,crypto,data"


def _base_args(req: dict, cookie_path: Path | None, ytdlp_cmd: Sequence[str]) -> list[str]:
    args = [*ytdlp_cmd, "--ignore-config", "--js-runtimes", "node", "--no-playlist", "--no-warnings"]
    args += ["--plugin-dirs", str(PLUGIN_DIR)]
    args += ["--hls-prefer-native"]
    args += ["--match-filters", ALLOWED_PROTOCOLS_FILTER]
    args += ["--downloader-args", FFMPEG_PROTOCOL_WHITELIST]
    if cookie_path:
        args += ["--cookies", str(cookie_path)]
    extra_headers, referer = validate_headers(req.get("headers"), req.get("referer"))
    for name, value in extra_headers.items():
        args += ["--add-headers", f"{name}:{value}"]
    if referer:
        args += ["--referer", referer]
    if req.get("kind") == "stream":
        args.append("--force-generic-extractor")
    return args


def build_probe_cmd(req: dict, cookie_path: Path | None, ytdlp_cmd: Sequence[str] = ("yt-dlp",)) -> list[str]:
    return [
        *_base_args(req, cookie_path, ytdlp_cmd),
        # No --ignore-no-formats-error: it would turn yt-dlp's DRM and sign-in errors into
        # warnings, and run_probe relies on those errors (DRM flag, YouTube cookie retry).
        "--skip-download", "--quiet",
        "--flat-playlist", "--playlist-end", "1",
        "--print", PROBE_PRINT, "--print", PROBE_PLAYLIST_PRINT,
        "--", req["url"],
    ]


def build_download_cmd(req: dict, cookie_path: Path | None, work: Path, subs: bool,
                       ytdlp_cmd: Sequence[str] = ("yt-dlp",)) -> list[str]:
    """yt-dlp writes `work/video.mp4`; the caller moves it into Downloads under the real title.

    The title never goes into -o: yt-dlp expands $VARS and ~ there, and its temp names
    (<stem>.f<format_id>.mp4.part-Frag<N>.part) could overflow 255 bytes with long titles.
    """
    height = _validate_height(req.get("height"))
    sort = f"res:{height},{_SORT_TAIL}" if height is not None else f"res,{_SORT_TAIL}"
    args = _base_args(req, cookie_path, ytdlp_cmd) + [
        "-f", "bv*+ba/b", "-S", sort,
        "--merge-output-format", "mp4", "--remux-video", "mp4",
        "-N", "8", "--embed-metadata",
        "--no-overwrites", "--no-mtime", "--no-simulate",
        "--newline", "--quiet", "--progress", "--progress-delta", "0.5",
        "--progress-template", PROGRESS_TEMPLATE,
        "--print", PARTS_PRINT, "--print", DONE_PRINT,
        "-P", f"home:{work}", "-P", f"temp:{work / 'parts'}",
        "-o", "video.%(ext)s",
    ]
    if subs:
        # Real subtitles only. Bilibili's danmaku XML is a comment feed, which
        # ffmpeg cannot embed as subtitles. Automatic captions stay off too.
        args += ["--embed-subs", "--sub-langs", "all,-live_chat,-danmaku"]
    return [*args, "--", req["url"]]
