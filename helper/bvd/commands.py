"""yt-dlp command lines for probing and downloading."""

from collections.abc import Sequence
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

# Highest resolution first; at equal resolution prefer H.264 + AAC.
_SORT_TAIL = "fps,vcodec:h264,acodec:aac"

# Only permit public HTTP/HTTPS media protocols (including our Bilibili HTTP range plugin).
# yt-dlp wants the "?" (also accept entries without the field) after the operator.
ALLOWED_PROTOCOLS_FILTER = (
    "protocol~=?^(?:https?|m3u8|m3u8_native|http_dash_segments|bvd_http_ranges)"
    r"(?:\+(?:https?|m3u8|m3u8_native|http_dash_segments|bvd_http_ranges))*$"
)
FFMPEG_PROTOCOL_WHITELIST = "ffmpeg_i:-protocol_whitelist http,https,tcp,tls,crypto,httpproxy"


def _base_args(req: dict, cookie_path: Path | None, ytdlp_cmd: Sequence[str],
               proxy_url: str | None = None) -> list[str]:
    args = [*ytdlp_cmd, "--ignore-config", "--js-runtimes", "node", "--no-playlist", "--no-warnings"]
    args += ["--plugin-dirs", str(PLUGIN_DIR)]
    args += ["--match-filters", ALLOWED_PROTOCOLS_FILTER]
    args += ["--downloader-args", FFMPEG_PROTOCOL_WHITELIST]
    if proxy_url:
        args += ["--proxy", proxy_url]
    if cookie_path:
        args += ["--cookies", str(cookie_path)]
    referer = req.get("referer")
    for name, value in (req.get("headers") or {}).items():
        if name.lower() == "referer":
            referer = value
        else:
            args += ["--add-headers", f"{name}:{value}"]
    if referer:
        args += ["--referer", referer]
    if req.get("kind") == "stream":
        args.append("--force-generic-extractor")
    return args


def build_probe_cmd(req: dict, cookie_path: Path | None, ytdlp_cmd: Sequence[str] = ("yt-dlp",),
                    proxy_url: str | None = None) -> list[str]:
    return [
        *_base_args(req, cookie_path, ytdlp_cmd, proxy_url=proxy_url),
        # No --ignore-no-formats-error: it would turn yt-dlp's DRM and sign-in errors into
        # warnings, and run_probe relies on those errors (DRM flag, YouTube cookie retry).
        "--skip-download", "--quiet",
        "--flat-playlist", "--playlist-end", "1",
        "--print", PROBE_PRINT, "--print", PROBE_PLAYLIST_PRINT,
        "--", req["url"],
    ]


def build_download_cmd(req: dict, cookie_path: Path | None, work: Path, subs: bool,
                       ytdlp_cmd: Sequence[str] = ("yt-dlp",),
                       proxy_url: str | None = None) -> list[str]:
    """yt-dlp writes `work/video.mp4`; the caller moves it into Downloads under the real title.

    The title never goes into -o: yt-dlp expands $VARS and ~ there, and its temp names
    (<stem>.f<format_id>.mp4.part-Frag<N>.part) could overflow 255 bytes with long titles.
    """
    height = req.get("height")
    sort = f"res:{height},{_SORT_TAIL}" if height else f"res,{_SORT_TAIL}"
    args = _base_args(req, cookie_path, ytdlp_cmd, proxy_url=proxy_url) + [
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
