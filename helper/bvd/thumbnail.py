"""SSRF-guarded thumbnail fetcher: DNS-pinned, cookieless, redirect-validated, size-capped."""

import base64
import http.client
import string
import threading
import time  # noqa: F401 - preserved for tests patching bvd.thumbnail.time.monotonic
import urllib.error
import urllib.parse

from .http_fetch import (
    PinnedConnectionPool,
    _can_reuse_connection,
    _close_connection,
    _connection_header_tokens,
    _get_default_https_context,
    _is_idle_socket_alive,  # noqa: F401 - preserved for tests patching bvd.thumbnail._is_idle_socket_alive
    _PinnedHTTPConnection,
    _PinnedHTTPSConnection,
)
from .netguard import validate_public_url

ALLOWED_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
_CONTENT_TYPE_ALIASES = {"image/jpg": "image/jpeg"}

# 512 KiB raw -> ~683 KiB base64, comfortably below framing.MAX_OUTGOING (1 MiB).
MAX_THUMBNAIL_BYTES = 512 * 1024
MAX_REDIRECTS = 3
DEFAULT_TIMEOUT = 5.0
_READ_CHUNK_BYTES = 16 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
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
    addrs = validate_public_url(url, pinned_addrs=pinned_addrs)
    current_url = url
    hops = 0
    headers = _get_request_headers()

    while True:
        parsed = urllib.parse.urlsplit(current_url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        assert host is not None
        port = parsed.port or (443 if scheme == "https" else 80)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        ssl_context = _get_default_https_context() if scheme == "https" else None
        conn = _THUMBNAIL_POOL.acquire(scheme, host, port, ssl_context, addrs)
        reused = conn is not None

        try:
            while True:
                if conn is None:
                    if scheme == "https":
                        conn = _PinnedHTTPSConnection(
                            host,
                            port,
                            timeout=timeout,
                            context=ssl_context,
                            pinned_addrs=addrs,
                        )
                    else:
                        conn = _PinnedHTTPConnection(
                            host,
                            port,
                            timeout=timeout,
                            pinned_addrs=addrs,
                        )
                    conn.connect()
                try:
                    conn.timeout = timeout
                    if conn.sock is not None:
                        conn.sock.settimeout(timeout)
                    conn.putrequest("GET", target)
                    for name, value in headers:
                        conn.putheader(name, value)
                    conn.endheaders()
                    resp = conn.getresponse()
                    break
                except (OSError, http.client.HTTPException) as e:
                    _close_connection(conn)
                    conn = None
                    # Retry a stale pooled socket once, but not a timeout: that would double the wait.
                    if reused and not isinstance(e, TimeoutError):
                        reused = False
                        continue
                    raise

            if resp.status in _REDIRECT_STATUSES:
                location = resp.getheader("Location")
                if not location:
                    raise urllib.error.HTTPError(
                        current_url, resp.status, resp.reason, resp.headers, None
                    )
                if hops >= max_redirects:
                    raise ValueError(f"too many redirects (limit {max_redirects})")
                # Quote the Location as urllib's HTTPRedirectHandler does, so spaces or non-ASCII
                # characters in it don't fail the request line.
                quoted = urllib.parse.quote(location.strip(), encoding="iso-8859-1", safe=string.punctuation)
                next_url = urllib.parse.urljoin(current_url, quoted)
                next_addrs = validate_public_url(next_url)

                # Drain small redirect bodies so clean keep-alive sockets can return to the pool.
                if not resp.will_close and "close" not in _connection_header_tokens(resp.headers):
                    try:
                        drained = resp.read(_READ_CHUNK_BYTES + 1)
                        if len(drained) <= _READ_CHUNK_BYTES and _can_reuse_connection(conn, resp):
                            _THUMBNAIL_POOL.release(scheme, host, port, ssl_context, conn)
                            conn = None
                    except (OSError, http.client.HTTPException):
                        pass

                current_url = next_url
                addrs = next_addrs
                hops += 1
                continue

            if not (200 <= resp.status < 300):
                raise urllib.error.HTTPError(
                    current_url, resp.status, resp.reason, resp.headers, None
                )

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

            if _can_reuse_connection(conn, resp):
                _THUMBNAIL_POOL.release(scheme, host, port, ssl_context, conn)
                conn = None

            encoded = base64.b64encode(b"".join(chunks)).decode("ascii")
            return f"data:{content_type};base64,{encoded}"
        finally:
            if conn is not None:
                _close_connection(conn)
