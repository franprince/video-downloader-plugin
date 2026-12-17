"""yt-dlp command lines for probing and downloading."""

import ipaddress
import json
import socket
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path

from .netguard import is_public_ip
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


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _normalized_origin(parsed: urllib.parse.SplitResult) -> tuple[str, str, int] | None:
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    hostname = parsed.hostname
    if not hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    effective_port = port if port is not None else _default_port(scheme)
    host = hostname.lower()
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return None
    return scheme, host, effective_port


def _is_local_or_private_host(host: str) -> bool:
    host_no_dot = host.rstrip(".")
    if not host_no_dot or host_no_dot == "localhost" or host_no_dot.endswith(".localhost"):
        return True
    bare_host = host_no_dot.split("%", 1)[0]
    try:
        ipaddress.ip_address(bare_host)
    except ValueError:
        if bare_host.isascii():
            try:
                packed = socket.inet_aton(bare_host)
            except OSError:
                packed = None
            if packed is not None and not is_public_ip(str(ipaddress.IPv4Address(packed))):
                return True
        return False
    return not is_public_ip(bare_host)


def sanitize_referer(referer: object, target_url: str | None = None) -> str | None:
    """Enforce strict-origin-when-cross-origin Referer sanitization.

    Rejects non-HTTP(S) schemes, localhost/.localhost, non-public IP literals, and
    HTTPS-to-HTTP downgrades; strips userinfo and fragments; and reduces cross-origin
    values to origin plus trailing slash.
    """
    if not isinstance(referer, str) or not referer:
        return None
    if any(ch in referer for ch in _FORBIDDEN_HEADER_CHARS):
        return None
    try:
        parsed = urllib.parse.urlsplit(referer)
    except ValueError:
        return None
    ref_origin = _normalized_origin(parsed)
    if ref_origin is None:
        return None
    scheme, host, effective_port = ref_origin
    if _is_local_or_private_host(host):
        return None
    host_fmt = f"[{host}]" if ":" in host else host
    netloc = host_fmt if effective_port == _default_port(scheme) else f"{host_fmt}:{effective_port}"
    origin_str = f"{scheme}://{netloc}"

    if target_url is not None:
        if not isinstance(target_url, str) or not target_url:
            return None
        try:
            target_parsed = urllib.parse.urlsplit(target_url)
        except ValueError:
            return None
        target_origin = _normalized_origin(target_parsed)
        if target_origin is None:
            return None
        target_scheme = target_origin[0]
        if scheme == "https" and target_scheme == "http":
            return None
        if ref_origin != target_origin:
            return f"{origin_str}/"

    path = parsed.path or "/"
    return urllib.parse.urlunsplit((scheme, netloc, path, parsed.query, ""))


def _url_origin(url: object) -> tuple[str, str, int] | None:
    if not isinstance(url, str) or not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    return _normalized_origin(parsed)


def sanitize_headers_for_target(
    headers: Mapping[str, str],
    from_url: str,
    to_url: str,
) -> dict[str, str]:
    """Sanitize Referer and strip Origin when transitioning across origins or downgrading HTTPS->HTTP.

    Preserves headers verbatim when from_url and to_url share the same normalized origin.
    """
    from_origin = _url_origin(from_url)
    to_origin = _url_origin(to_url)
    if from_origin is not None and to_origin is not None and from_origin == to_origin:
        return dict(headers)

    sanitized: dict[str, str] = {}
    for name, value in headers.items():
        lower = name.lower()
        if lower == "origin":
            continue
        if lower == "referer":
            cleaned = sanitize_referer(value, to_url)
            if cleaned is not None:
                sanitized[name] = cleaned
            continue
        sanitized[name] = value
    return sanitized


def validate_headers(
    headers: object,
    referer: object = None,
    target_url: str | None = None,
    source_url: str | None = None,
) -> tuple[dict[str, str], str | None]:
    """Validate and canonicalize request headers and referer against the allowlist.

    Returns (extra_headers, referer) where extra_headers maps canonical non-Referer
    allowlisted header names (Origin, User-Agent) to validated values, and referer is
    the sanitized Referer value (from headers if present, else the referer argument)
    or None.

    When source_url is provided and differs in origin from target_url (including
    HTTPS-to-HTTP downgrades), captured Referer headers are re-sanitized for
    target_url and Origin is stripped.
    """
    raw_referer = _validate_header_string(referer, "referer") if referer is not None else None
    header_referer: str | None = None
    extra: dict[str, str] = {}
    if headers is not None:
        if not isinstance(headers, Mapping):
            raise ValueError("invalid headers: expected mapping")
        for raw_name, raw_value in headers.items():
            name = _validate_header_string(raw_name, "header name")
            canonical = _ALLOWED_HEADERS.get(name.lower())
            if canonical is None:
                raise ValueError(f"disallowed header: {name}")
            value = _validate_header_string(raw_value, f"header {canonical!r} value")
            if canonical == "Referer":
                header_referer = value
            else:
                extra[canonical] = value
    same_origin = True
    if source_url is not None:
        src_origin = _url_origin(source_url)
        dst_origin = _url_origin(target_url)
        same_origin = src_origin is not None and dst_origin is not None and src_origin == dst_origin
    if not same_origin:
        extra.pop("Origin", None)
        effective_referer = header_referer if header_referer is not None else raw_referer
        validated_referer = sanitize_referer(effective_referer, target_url) if effective_referer is not None else None
        return extra, validated_referer
    # A Referer captured from the browser's own request is replayed as sent; only the one the
    # extension builds (the embedding page for an iframe player) is reduced like a browser would.
    if header_referer is not None:
        return extra, header_referer
    validated_referer = sanitize_referer(raw_referer, target_url) if raw_referer is not None else None
    return extra, validated_referer


def _validate_height(height: object) -> int | None:
    if height is None:
        return None
    if not isinstance(height, int) or isinstance(height, bool) or height <= 0:
        raise ValueError(f"invalid height: {height!r}")
    return height


def validate_download_request(req: dict) -> None:
    """Raise ValueError if the request fields that end up on the yt-dlp command line are invalid."""
    validate_headers(req.get("headers"), req.get("referer"), target_url=req.get("url"))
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
    extra_headers, referer = validate_headers(req.get("headers"), req.get("referer"), target_url=req.get("url"))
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
