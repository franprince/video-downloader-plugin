"""Fail closed if yt-dlp tries to delegate network downloads to FFmpegFD.

Remote media fetches must stay inside yt-dlp's Python HTTP stack so they are
routed through SSRFGuardProxy. FFmpegPostProcessor (local remuxing, merging,
metadata, and subtitle embedding) is unaffected.
"""

import os
import re

from yt_dlp.downloader.external import FFmpegFD
from yt_dlp.utils import DownloadError

_PIPE_RE = re.compile(r"\Apipe:(?:\d+)?\Z")
_SCHEME_RE = re.compile(r"\A[A-Za-z][A-Za-z0-9+.,-]*:")
_WINDOWS_DRIVE_RE = re.compile(r"\A[A-Za-z]:[\\/]")

_NETWORK_PROTOCOLS = frozenset({
    "http",
    "https",
    "m3u8",
    "m3u8_native",
    "http_dash_segments",
    "http_dash_segments_generator",
    "ftp",
    "ftps",
    "rtmp",
    "rtmpe",
    "rtmp_ffmpeg",
    "rtsp",
    "mms",
    "mmsh",
    "ism",
    "f4m",
    "websocket_frag",
})


def _is_local_ffmpeg_input(fmt: dict, fallback_protocol: str | None = None) -> bool:
    protocol = fmt.get("protocol") or fallback_protocol or ""
    if isinstance(protocol, str) and protocol:
        for proto in protocol.split("+"):
            if proto.strip().lower() in _NETWORK_PROTOCOLS:
                return False

    url = fmt.get("url")
    if not isinstance(url, str):
        return False
    stripped = url.strip()
    if not stripped:
        return False
    if stripped == "-" or _PIPE_RE.fullmatch(stripped):
        return True
    if "://" in stripped or stripped.startswith("//"):
        return False
    if _SCHEME_RE.match(stripped):
        if os.name == "nt" and _WINDOWS_DRIVE_RE.match(stripped):
            return True
        return False
    return True


def _reject_network_inputs(info_dict: dict) -> None:
    formats = info_dict.get("requested_formats") or [info_dict]
    fallback_protocol = info_dict.get("protocol")
    for fmt in formats:
        if not isinstance(fmt, dict) or not _is_local_ffmpeg_input(fmt, fallback_protocol):
            raise DownloadError(
                "Refusing to download network media with ffmpeg; "
                "this stream requires features unsupported by the native downloader"
            )


def _install_guard() -> None:
    if getattr(FFmpegFD, "_bvd_network_guard_installed", False):
        return

    orig_real_download = FFmpegFD.real_download
    orig_call_downloader = FFmpegFD._call_downloader

    def guarded_real_download(self, filename, info_dict):
        _reject_network_inputs(info_dict)
        return orig_real_download(self, filename, info_dict)

    def guarded_call_downloader(self, tmpfilename, info_dict):
        _reject_network_inputs(info_dict)
        return orig_call_downloader(self, tmpfilename, info_dict)

    FFmpegFD.real_download = guarded_real_download
    FFmpegFD._call_downloader = guarded_call_downloader
    FFmpegFD._bvd_network_guard_installed = True


_install_guard()
