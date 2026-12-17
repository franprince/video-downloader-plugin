"""SSRF-guarded thumbnail fetcher: DNS-pinned, cookieless, redirect-validated, size-capped."""

import base64
from collections.abc import Callable
import http.client
import threading
import time  # noqa: F401 - preserved for tests patching bvd.thumbnail.time.monotonic

from .http_fetch import (
    _READ_CHUNK_BYTES,
    PinnedConnectionPool,
    _is_idle_socket_alive,  # noqa: F401 - preserved for tests patching bvd.thumbnail._is_idle_socket_alive
    fetch_pooled_get,
)

ALLOWED_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
_CONTENT_TYPE_ALIASES = {"image/jpg": "image/jpeg"}

# 512 KiB raw -> ~683 KiB base64, comfortably below framing.MAX_OUTGOING (1 MiB).
MAX_THUMBNAIL_BYTES = 512 * 1024
MAX_REDIRECTS = 3
DEFAULT_TIMEOUT = 5.0
_ACCEPT_HEADER = "image/webp,image/png,image/jpeg,image/gif"

_ThumbnailConnectionPool = PinnedConnectionPool


def _user_agent() -> str:
    try:
        from yt_dlp.utils.networking import std_headers
        return std_headers["User-Agent"]
    except (ImportError, KeyError):
        return "Mozilla/5.0"


_REQUEST_HEADERS: tuple[tuple[str, str], ...] | None = None
_REQUEST_HEADERS_LOCK = threading.Lock()


def _request_headers() -> tuple[tuple[str, str], ...]:
    # Image CDNs (e.g. Wikimedia) refuse the default "Python-urllib" agent; use yt-dlp's browser UA.
    return (
        ("User-Agent", _user_agent()),
        ("Accept", _ACCEPT_HEADER),
        ("Connection", "keep-alive"),
    )


def _get_request_headers() -> tuple[tuple[str, str], ...]:
    global _REQUEST_HEADERS
    headers = _REQUEST_HEADERS
    if headers is not None:
        return headers
    with _REQUEST_HEADERS_LOCK:
        headers = _REQUEST_HEADERS
        if headers is None:
            headers = _request_headers()
            _REQUEST_HEADERS = headers
        return headers


_THUMBNAIL_POOL = _ThumbnailConnectionPool()


def close_thumbnail_pool() -> None:
    """Close all idle pooled thumbnail connections."""
    _THUMBNAIL_POOL.close_all()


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

    def _read_thumbnail(
        resp: http.client.HTTPResponse,
        _final_url: str,
        _check_cancelled: Callable[[], None],
    ) -> str:
        content_type = _parse_allowed_content_type(resp.headers.get("Content-Type"))
        raw_length = resp.headers.get("Content-Length")
        if raw_length is not None:
            try:
                declared_length = int(raw_length.strip())
            except ValueError:
                declared_length = -1
            if declared_length > max_bytes:
                raise ValueError(
                    f"thumbnail exceeds size limit ({declared_length} > {max_bytes} bytes)"
                )

        chunks: list[bytes] = []
        total = 0
        while True:
            to_read = min(_READ_CHUNK_BYTES, max_bytes - total + 1)
            chunk = resp.read(to_read)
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

    return fetch_pooled_get(
        url,
        pool=_THUMBNAIL_POOL,
        timeout=timeout,
        max_redirects=max_redirects,
        consume=_read_thumbnail,
        headers=_get_request_headers(),
        pinned_addrs=pinned_addrs,
        cookie_jar=None,
        redirect_limit_error="value_error",
    )
