"""SSRF-guarded thumbnail fetcher: DNS-pinned, cookieless, redirect-validated, size-capped."""

import base64
import threading
import urllib.request

from .hls import _PinnedHTTPHandler, _PinnedHTTPSHandler
from .netguard import validate_public_url

ALLOWED_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
_CONTENT_TYPE_ALIASES = {"image/jpg": "image/jpeg"}

# 512 KiB raw -> ~683 KiB base64, comfortably below framing.MAX_OUTGOING (1 MiB).
MAX_THUMBNAIL_BYTES = 512 * 1024
MAX_REDIRECTS = 3
DEFAULT_TIMEOUT = 5.0
_READ_CHUNK_BYTES = 16 * 1024
_STRIP_REDIRECT_HEADERS = frozenset({"host", "cookie", "authorization"})


class _ThumbnailRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        max_hops = getattr(req, "_bvd_max_redirects", MAX_REDIRECTS)
        hops = getattr(req, "_bvd_redirect_hops", 0) + 1
        if hops > max_hops:
            fp.close()
            raise ValueError(f"too many redirects (limit {max_hops})")
        try:
            addrs = validate_public_url(newurl)
        except ValueError:
            fp.close()
            raise
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            for k in list(new_req.headers):
                if k.lower() in _STRIP_REDIRECT_HEADERS:
                    del new_req.headers[k]
            for k in list(new_req.unredirected_hdrs):
                if k.lower() in _STRIP_REDIRECT_HEADERS:
                    del new_req.unredirected_hdrs[k]
            new_req._bvd_pinned_addrs = addrs
            new_req._bvd_redirect_hops = hops
            new_req._bvd_max_redirects = max_hops
        return new_req


def _user_agent() -> str:
    try:
        from yt_dlp.utils.networking import std_headers
        return std_headers["User-Agent"]
    except (ImportError, KeyError):
        return "Mozilla/5.0"


def _build_thumbnail_opener() -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    for handler in (
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
        _ThumbnailRedirectHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    # Image CDNs (e.g. Wikimedia) refuse the default "Python-urllib" agent; use yt-dlp's browser UA.
    opener.addheaders = [("User-Agent", _user_agent())]
    return opener


_THUMBNAIL_OPENER: urllib.request.OpenerDirector | None = None
_THUMBNAIL_OPENER_LOCK = threading.Lock()


def _get_thumbnail_opener() -> urllib.request.OpenerDirector:
    global _THUMBNAIL_OPENER
    opener = _THUMBNAIL_OPENER
    if opener is not None:
        return opener
    with _THUMBNAIL_OPENER_LOCK:
        opener = _THUMBNAIL_OPENER
        if opener is None:
            opener = _build_thumbnail_opener()
            _THUMBNAIL_OPENER = opener
        return opener


def _parse_allowed_content_type(raw_header: str | None) -> str:
    if not raw_header or not isinstance(raw_header, str):
        raise ValueError("missing Content-Type header")
    media_type = raw_header.split(";", 1)[0].strip().lower()
    media_type = _CONTENT_TYPE_ALIASES.get(media_type, media_type)
    if media_type not in ALLOWED_CONTENT_TYPES:
        raise ValueError(f"unsupported thumbnail Content-Type: {media_type or 'empty'}")
    return media_type


def fetch_thumbnail(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_THUMBNAIL_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    pinned_addrs: tuple[str, ...] | None = None,
) -> str:
    """Fetch a public thumbnail URL without cookies/credentials and return a data:image/... URI."""
    addrs = validate_public_url(url, pinned_addrs=pinned_addrs)
    request = urllib.request.Request(
        url,
        headers={"Accept": "image/webp,image/png,image/jpeg,image/gif"},
        method="GET",
    )
    request._bvd_pinned_addrs = addrs
    request._bvd_redirect_hops = 0
    request._bvd_max_redirects = max_redirects

    with _get_thumbnail_opener().open(request, timeout=timeout) as response:
        content_type = _parse_allowed_content_type(response.headers.get("Content-Type"))
        raw_length = response.headers.get("Content-Length")
        if raw_length is not None:
            try:
                declared_length = int(raw_length.strip())
            except ValueError:
                declared_length = -1
            if declared_length > max_bytes:
                raise ValueError(f"thumbnail exceeds size limit ({declared_length} > {max_bytes} bytes)")

        chunks: list[bytes] = []
        total = 0
        while True:
            to_read = min(_READ_CHUNK_BYTES, max_bytes - total + 1)
            chunk = response.read(to_read)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"thumbnail exceeds size limit ({max_bytes} bytes)")
            chunks.append(chunk)

        if total == 0:
            raise ValueError("empty thumbnail response")

        encoded = base64.b64encode(b"".join(chunks)).decode("ascii")
        return f"data:{content_type};base64,{encoded}"
