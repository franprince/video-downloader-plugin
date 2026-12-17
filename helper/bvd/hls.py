"""Small HLS playlist reader: live or finished, total duration, DRM."""

import http.client
import http.cookiejar
import logging
import re
import socket
import string
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence

from .cookiefile import build_cookie_jar
from .http_fetch import (
    FetchCancelled,
    PinnedConnectionPool,
    _can_reuse_connection,
    _close_connection,
    _connection_header_tokens,
    _get_default_https_context,
    _PinnedHTTPConnection,
    _PinnedHTTPSConnection,
)
from .netguard import UnresolvableHostError, abort_socket, validate_public_url

log = logging.getLogger(__name__)

_EXTINF = re.compile(r"^#EXTINF:\s*([0-9.]+)", re.MULTILINE)
_MAX_BYTES = 2 * 1024 * 1024
_READ_CHUNK_BYTES = 16 * 1024
_MAX_REDIRECTS = 10
# The User-Agent urllib's opener sent before HLS fetches moved to pooled http.client connections.
_DEFAULT_USER_AGENT = f"Python-urllib/{urllib.request.__version__}"
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CANCEL_POLL_SECONDS = 0.05
_KEY = re.compile(r"^#EXT-X-(?:SESSION-)?KEY:(.*)$", re.MULTILINE)
_METHOD = re.compile(r"METHOD=([A-Z0-9-]+)")
_KEYFORMAT = re.compile(r'KEYFORMAT="([^"]*)"')
_QUOTED = re.compile(r'"[^"]*"')
_RESOLUTION = re.compile(r"(?:^|,)RESOLUTION=(\d+)[xX](\d+)(?:,|$)")
_MEDIA_TYPE = re.compile(r"(?:^|,)TYPE=(AUDIO|VIDEO)(?:,|$)")
_MEDIA_URI = re.compile(r'(?:^|,)URI="([^"]*)"')


class _FetchCancelState:
    def __init__(self, cancel_event: threading.Event):
        self.event = cancel_event
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._closed = False
        self._cancelled = False

    def is_cancelled(self) -> bool:
        return self._cancelled or self.event.is_set()

    def check(self) -> None:
        if self.is_cancelled():
            raise FetchCancelled("HLS fetch cancelled")

    def register_socket(self, sock: socket.socket) -> None:
        close_now = False
        with self._lock:
            if self._closed or self._cancelled or self.event.is_set():
                if self.event.is_set():
                    self._cancelled = True
                close_now = True
            else:
                self._sock = sock
        if close_now:
            abort_socket(sock)
            if self.is_cancelled():
                raise FetchCancelled("HLS fetch cancelled")

    def cancel_active_socket(self) -> None:
        with self._lock:
            self._cancelled = True
            sock = self._sock
            self._sock = None
        if sock is not None:
            abort_socket(sock)

    def detach_socket(self, sock: socket.socket | None = None) -> bool:
        """Detach sock from cancel watching before pooling; return False if already cancelled."""
        with self._lock:
            if self._cancelled or self.event.is_set():
                self._cancelled = True
                if sock is None or self._sock is sock:
                    self._sock = None
                return False
            if sock is None or self._sock is sock:
                self._sock = None
            return True

    def mark_closed(self) -> None:
        with self._lock:
            self._closed = True
            self._sock = None

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed


def _watch_cancel(cancel_state: _FetchCancelState) -> None:
    while not cancel_state.closed:
        if cancel_state.event.wait(_CANCEL_POLL_SECONDS):
            cancel_state.cancel_active_socket()
            return


def _is_drm_key(attributes: str) -> bool:
    """Plain AES-128 with the identity key format is ordinary encryption, not DRM."""
    method = _METHOD.search(attributes)
    keyformat = _KEYFORMAT.search(attributes)
    if method and method.group(1) == "NONE":
        return False
    if method and method.group(1) == "AES-128" and (not keyformat or keyformat.group(1) == "identity"):
        return False
    return True


def hls_summary(text: str) -> dict:
    drm = any(_is_drm_key(attributes) for attributes in _KEY.findall(text))
    if "#EXT-X-STREAM-INF" in text:
        return {"master": True, "live": False, "duration": None, "drm": drm}
    durations = [float(d) for d in _EXTINF.findall(text)]
    finished = "#EXT-X-ENDLIST" in text or "#EXT-X-PLAYLIST-TYPE:VOD" in text
    return {"master": False, "live": not finished, "duration": round(sum(durations), 3) if durations else None,
            "drm": drm}


def _is_m3u8(text: str) -> bool:
    stripped = text.lstrip("\ufeff")
    if not stripped:
        return False
    return stripped.splitlines()[0].strip() == "#EXTM3U"


def _resolution_height(attributes: str) -> int | None:
    unquoted = _QUOTED.sub("", attributes)
    match = _RESOLUTION.search(unquoted)
    if not match:
        return None
    height = int(match.group(2))
    return height if height > 0 else None


def parse_master_playlist(text: str, base_url: str) -> dict:
    """Parse an #EXTM3U master playlist and resolve variant URLs against base_url."""
    variants: list[tuple[str, int | None]] = []
    # Alternate audio/video renditions are separate media playlists the master owns. yt-dlp lists
    # them as m3u8 formats, so they belong in childUrls (which hides them in the popup), though
    # they are not candidates for heights or bestUrl.
    renditions: list[str] = []
    pending_height: int | None = None
    expecting_uri = False

    for raw_line in text.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA:"):
            attributes = line[len("#EXT-X-MEDIA:"):]
            uri = _MEDIA_URI.search(attributes)
            if uri and uri.group(1) and _MEDIA_TYPE.search(_QUOTED.sub('""', attributes)):
                renditions.append(urllib.parse.urljoin(base_url, uri.group(1)))
            continue
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending_height = _resolution_height(line[len("#EXT-X-STREAM-INF:"):])
            expecting_uri = True
            continue
        if line.startswith("#"):
            continue
        if expecting_uri:
            resolved = urllib.parse.urljoin(base_url, line)
            variants.append((resolved, pending_height))
            pending_height = None
            expecting_uri = False

    heights = sorted({h for _, h in variants if h is not None}, reverse=True)
    variant_urls = list(dict.fromkeys(u for u, _ in variants))
    child_urls = list(dict.fromkeys([*variant_urls, *renditions]))
    video_variants = [(u, h) for u, h in variants if h is not None]
    if video_variants:
        best_url: str | None = max(video_variants, key=lambda item: item[1])[0]
    elif variant_urls:
        best_url = variant_urls[0]
    else:
        best_url = None
    drm = any(_is_drm_key(attributes) for attributes in _KEY.findall(text))
    return {
        "heights": heights,
        "childUrls": child_urls,
        "bestUrl": best_url,
        "drm": drm,
    }


_HLS_POOL = PinnedConnectionPool()


def close_hls_pool() -> None:
    """Close all idle pooled HLS connections."""
    _HLS_POOL.close_all()


class _CookieResponseAdapter:
    def __init__(self, headers):
        self._headers = headers

    def info(self):
        return self._headers


def _release_if_clean(
    scheme: str,
    host: str,
    port: int,
    ssl_context,
    conn,
    resp: http.client.HTTPResponse,
    cancel_state: _FetchCancelState | None,
    *,
    caller_requested_close: bool,
) -> bool:
    if conn is None or caller_requested_close or not _can_reuse_connection(conn, resp):
        return False
    conn._cancel_state = None
    if cancel_state is not None and not cancel_state.detach_socket(conn.sock):
        return False
    _HLS_POOL.release(scheme, host, port, ssl_context, conn)
    return True

CookieInput = http.cookiejar.CookieJar | Sequence[dict] | None


def _coerce_cookie_jar(cookies: CookieInput) -> http.cookiejar.CookieJar | None:
    if cookies is None:
        return None
    if isinstance(cookies, http.cookiejar.CookieJar):
        return cookies
    if isinstance(cookies, Sequence) and not isinstance(cookies, (str, bytes)):
        return build_cookie_jar(cookies) if cookies else None
    raise TypeError(f"unsupported cookies argument: {type(cookies).__name__}")


def fetch_text_with_url(
    url: str,
    headers: dict,
    cookies: CookieInput,
    timeout: float = 15,
    *,
    pinned_addrs: tuple[str, ...] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, str]:
    if cancel_event is not None and cancel_event.is_set():
        raise FetchCancelled("HLS fetch cancelled")
    # The URL can come from a remote playlist, so only public web fetches are allowed:
    # no file:, ftp:, data:, or non-public IP targets, not even through a redirect or DNS rebinding.
    addrs = validate_public_url(url, pinned_addrs=pinned_addrs)
    jar = _coerce_cookie_jar(cookies)
    req_headers = dict(headers or {})
    current_url = url
    hops = 0
    cancel_state: _FetchCancelState | None = None
    if cancel_event is not None:
        cancel_state = _FetchCancelState(cancel_event)
        cancel_state.check()
        watcher = threading.Thread(target=_watch_cancel, args=(cancel_state,), name="hls-cancel-watch", daemon=True)
        watcher.start()

    try:
        while True:
            if cancel_state is not None:
                cancel_state.check()

            parsed = urllib.parse.urlsplit(current_url)
            scheme = parsed.scheme.lower()
            host = parsed.hostname
            assert host is not None
            port = parsed.port or (443 if scheme == "https" else 80)
            target = parsed.path or "/"
            if parsed.query:
                target = f"{target}?{parsed.query}"

            hop_headers = dict(req_headers)
            cookie_req = None
            if jar is not None:
                cookie_req = urllib.request.Request(current_url, headers=dict(hop_headers))
                jar.add_cookie_header(cookie_req)
                cookie_val = cookie_req.unredirected_hdrs.get("Cookie")
                if cookie_val:
                    hop_headers["Cookie"] = cookie_val

            lower_keys = {k.lower() for k in hop_headers}
            if "user-agent" not in lower_keys:
                hop_headers["User-Agent"] = _DEFAULT_USER_AGENT
            if "connection" not in lower_keys:
                hop_headers["Connection"] = "keep-alive"
            caller_requested_close = "close" in {
                token.strip().lower()
                for k, v in hop_headers.items()
                if k.lower() == "connection"
                for token in str(v).split(",")
                if token.strip()
            }
            skip_host = "host" in lower_keys
            skip_accept_encoding = "accept-encoding" in lower_keys

            ssl_context = _get_default_https_context() if scheme == "https" else None
            conn = _HLS_POOL.acquire(scheme, host, port, ssl_context, addrs)
            reused = conn is not None

            try:
                while True:
                    if cancel_state is not None:
                        cancel_state.check()
                    if conn is None:
                        if scheme == "https":
                            conn = _PinnedHTTPSConnection(
                                host,
                                port,
                                timeout=timeout,
                                context=ssl_context,
                                pinned_addrs=addrs,
                                cancel_state=cancel_state,
                            )
                        else:
                            conn = _PinnedHTTPConnection(
                                host,
                                port,
                                timeout=timeout,
                                pinned_addrs=addrs,
                                cancel_state=cancel_state,
                            )
                        conn.connect()
                    else:
                        conn._cancel_state = cancel_state
                        if cancel_state is not None and conn.sock is not None:
                            cancel_state.register_socket(conn.sock)
                    try:
                        conn.timeout = timeout
                        if conn.sock is not None:
                            conn.sock.settimeout(timeout)
                        conn.putrequest(
                            "GET",
                            target,
                            skip_host=skip_host,
                            skip_accept_encoding=skip_accept_encoding,
                        )
                        for name, value in hop_headers.items():
                            conn.putheader(name, value)
                        conn.endheaders()
                        resp = conn.getresponse()
                        break
                    except (OSError, http.client.HTTPException) as e:
                        conn._cancel_state = None
                        if cancel_state is not None and conn.sock is not None:
                            cancel_state.detach_socket(conn.sock)
                        _close_connection(conn)
                        conn = None
                        if cancel_state is not None and cancel_state.is_cancelled():
                            raise FetchCancelled("HLS fetch cancelled") from e
                        # A pooled socket the server already closed fails fast; retry it once on a
                        # fresh connection. A timeout is not that: retrying would double the wait.
                        if reused and not isinstance(e, TimeoutError):
                            reused = False
                            continue
                        raise

                if jar is not None and cookie_req is not None:
                    jar.extract_cookies(_CookieResponseAdapter(resp.headers), cookie_req)

                if resp.status in _REDIRECT_STATUSES:
                    location = resp.getheader("Location")
                    if not location:
                        raise urllib.error.HTTPError(
                            current_url, resp.status, resp.reason, resp.headers, None
                        )
                    if cancel_state is not None:
                        cancel_state.check()
                    if hops >= _MAX_REDIRECTS:
                        # Not a ValueError: that means a refused URL to run_probe, while a redirect
                        # loop should fall back to yt-dlp, as urllib's HTTPError did before.
                        raise urllib.error.HTTPError(
                            current_url, resp.status, f"too many redirects (limit {_MAX_REDIRECTS})",
                            resp.headers, None,
                        )
                    quoted = urllib.parse.quote(location.strip(), encoding="iso-8859-1", safe=string.punctuation)
                    next_url = urllib.parse.urljoin(current_url, quoted)
                    next_addrs = validate_public_url(next_url)

                    # Drain small redirect bodies so clean keep-alive sockets can return to the pool.
                    if (
                        not caller_requested_close
                        and not resp.will_close
                        and "close" not in _connection_header_tokens(resp.headers)
                        and (cancel_state is None or not cancel_state.is_cancelled())
                    ):
                        try:
                            drained = resp.read(_READ_CHUNK_BYTES + 1)
                            if len(drained) <= _READ_CHUNK_BYTES and _release_if_clean(
                                scheme,
                                host,
                                port,
                                ssl_context,
                                conn,
                                resp,
                                cancel_state,
                                caller_requested_close=caller_requested_close,
                            ):
                                conn = None
                        except (OSError, http.client.HTTPException) as e:
                            if cancel_state is not None and cancel_state.is_cancelled():
                                raise FetchCancelled("HLS fetch cancelled") from e

                    req_headers = {k: v for k, v in req_headers.items() if k.lower() != "host"}
                    current_url = next_url
                    addrs = next_addrs
                    hops += 1
                    continue

                if not (200 <= resp.status < 300):
                    raise urllib.error.HTTPError(
                        current_url, resp.status, resp.reason, resp.headers, None
                    )

                if cancel_state is not None:
                    cancel_state.check()
                chunks: list[bytes] = []
                remaining = _MAX_BYTES
                while remaining > 0:
                    if cancel_state is not None:
                        cancel_state.check()
                    chunk = resp.read(min(_READ_CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                if cancel_state is not None:
                    cancel_state.check()

                if _release_if_clean(
                    scheme,
                    host,
                    port,
                    ssl_context,
                    conn,
                    resp,
                    cancel_state,
                    caller_requested_close=caller_requested_close,
                ):
                    conn = None

                return b"".join(chunks).decode("utf-8", "replace"), current_url
            finally:
                if conn is not None:
                    conn._cancel_state = None
                    if cancel_state is not None and conn.sock is not None:
                        cancel_state.detach_socket(conn.sock)
                    _close_connection(conn)
    except FetchCancelled:
        raise
    except Exception as e:
        if cancel_state is not None and cancel_state.is_cancelled():
            raise FetchCancelled("HLS fetch cancelled") from e
        raise
    finally:
        if cancel_state is not None:
            cancel_state.mark_closed()


def fetch_text(
    url: str,
    headers: dict,
    cookies: CookieInput,
    timeout: float = 15,
    *,
    pinned_addrs: tuple[str, ...] | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    text, _ = fetch_text_with_url(
        url,
        headers,
        cookies,
        timeout,
        pinned_addrs=pinned_addrs,
        cancel_event=cancel_event,
    )
    return text


def _is_timeout_error(exc: Exception, deadline: float) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError):
        return True
    return time.monotonic() >= deadline


def _check_probe_budget(deadline: float, cancel_event: threading.Event | None) -> float:
    if cancel_event is not None and cancel_event.is_set():
        raise FetchCancelled("HLS fetch cancelled")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("HLS probe timed out")
    return remaining


def _fetch_probe_playlist(
    url: str,
    headers: dict,
    cookies: CookieInput,
    *,
    deadline: float,
    pinned_addrs: tuple[str, ...] | None,
    cancel_event: threading.Event | None,
    allow_unresolvable: bool,
    label: str,
) -> tuple[str, str] | None:
    remaining = _check_probe_budget(deadline, cancel_event)
    try:
        return fetch_text_with_url(
            url,
            headers,
            cookies,
            timeout=remaining,
            pinned_addrs=pinned_addrs,
            cancel_event=cancel_event,
        )
    except UnresolvableHostError as e:
        if not allow_unresolvable:
            raise
        log.debug("in-process HLS %s host unresolvable for %s: %s", label, url, e)
        return None
    except (FetchCancelled, ValueError):
        raise
    except Exception as e:
        if cancel_event is not None and cancel_event.is_set():
            raise FetchCancelled("HLS fetch cancelled") from e
        if _is_timeout_error(e, deadline):
            raise TimeoutError("HLS probe timed out") from e
        log.debug("in-process HLS %s fetch failed for %s: %s", label, url, e)
        return None


def probe_hls(
    url: str,
    headers: dict,
    cookies: CookieInput,
    *,
    timeout: float = 15,
    pinned_addrs: tuple[str, ...] | None = None,
    cancel_event: threading.Event | None = None,
    same_site: Callable[[str, str], bool] | None = None,
) -> dict | None:
    """Probe an HLS stream URL in process, returning None to trigger yt-dlp fallback."""
    deadline = time.monotonic() + timeout
    cookie_jar = _coerce_cookie_jar(cookies)
    fetched = _fetch_probe_playlist(
        url,
        headers,
        cookie_jar,
        deadline=deadline,
        pinned_addrs=pinned_addrs,
        cancel_event=cancel_event,
        allow_unresolvable=False,
        label="probe",
    )
    if fetched is None or not _is_m3u8(fetched[0]):
        return None

    text, final_url = fetched
    initial = hls_summary(text)
    if not initial["master"]:
        return {
            "live": initial["live"],
            "duration": initial["duration"],
            "drm": initial["drm"],
            "heights": [],
            "childUrls": [url],
        }

    master = parse_master_playlist(text, final_url)
    best_url = master["bestUrl"]
    if not best_url:
        return None

    _check_probe_budget(deadline, cancel_event)
    try:
        variant_addrs = (
            pinned_addrs if (pinned_addrs is not None and best_url == url) else validate_public_url(best_url)
        )
    except UnresolvableHostError as e:
        # A variant host that doesn't resolve isn't fatal: yt-dlp only needs the master to list the
        # stream. A refused (non-public) variant still raises, since that playlist is hostile.
        log.debug("in-process HLS variant host unresolvable for %s: %s", best_url, e)
        return None
    use_variant_cookies = cookie_jar is not None and same_site is not None and same_site(url, best_url)
    variant_cookies = cookie_jar if use_variant_cookies else None

    variant_fetched = _fetch_probe_playlist(
        best_url,
        headers,
        variant_cookies,
        deadline=deadline,
        pinned_addrs=variant_addrs,
        cancel_event=cancel_event,
        allow_unresolvable=True,
        label="variant",
    )
    if variant_fetched is not None and _is_m3u8(variant_fetched[0]):
        variant = hls_summary(variant_fetched[0])
        if not variant["master"]:
            return {
                "live": variant["live"],
                "duration": variant["duration"],
                "drm": master["drm"] or variant["drm"],
                "heights": master["heights"],
                "childUrls": master["childUrls"],
            }
    return None
