"""Small HLS playlist reader: live or finished, total duration, DRM."""

import http.cookiejar
import logging
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence

from .cookiefile import build_cookie_jar
from .http_fetch import FetchCancelled, build_pinned_opener
from .netguard import UnresolvableHostError, abort_socket, validate_public_url

log = logging.getLogger(__name__)

_EXTINF = re.compile(r"^#EXTINF:\s*([0-9.]+)", re.MULTILINE)
_MAX_BYTES = 2 * 1024 * 1024
_READ_CHUNK_BYTES = 16 * 1024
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


_COOKIELESS_OPENER = build_pinned_opener()

CookieInput = http.cookiejar.CookieJar | Sequence[dict] | None


def _coerce_cookie_jar(cookies: CookieInput) -> http.cookiejar.CookieJar | None:
    if cookies is None:
        return None
    if isinstance(cookies, http.cookiejar.CookieJar):
        return cookies
    if isinstance(cookies, Sequence) and not isinstance(cookies, (str, bytes)):
        return build_cookie_jar(cookies) if cookies else None
    raise TypeError(f"unsupported cookies type: {type(cookies).__name__}")


def _resolve_opener(
    cookies: CookieInput,
    opener: urllib.request.OpenerDirector | None,
) -> urllib.request.OpenerDirector:
    if opener is not None:
        return opener
    jar = _coerce_cookie_jar(cookies)
    if jar is not None and len(jar) > 0:
        return build_pinned_opener(jar)
    return _COOKIELESS_OPENER


def fetch_text_with_url(
    url: str,
    headers: dict,
    cookies: CookieInput,
    timeout: float = 15,
    *,
    pinned_addrs: tuple[str, ...] | None = None,
    cancel_event: threading.Event | None = None,
    opener: urllib.request.OpenerDirector | None = None,
) -> tuple[str, str]:
    if cancel_event is not None and cancel_event.is_set():
        raise FetchCancelled("HLS fetch cancelled")
    # The URL can come from a remote playlist, so only public web fetches are allowed:
    # no file:, ftp:, data:, or non-public IP targets, not even through a redirect or DNS rebinding.
    addrs = validate_public_url(url, pinned_addrs=pinned_addrs)
    active_opener = _resolve_opener(cookies, opener)
    request = urllib.request.Request(url, headers=dict(headers or {}))
    request._bvd_pinned_addrs = addrs
    cancel_state: _FetchCancelState | None = None
    if cancel_event is not None:
        cancel_state = _FetchCancelState(cancel_event)
        cancel_state.check()
        request._bvd_cancel_state = cancel_state
        watcher = threading.Thread(target=_watch_cancel, args=(cancel_state,), name="hls-cancel-watch", daemon=True)
        watcher.start()
    try:
        with active_opener.open(request, timeout=timeout) as response:
            if cancel_state is not None:
                cancel_state.check()
            chunks: list[bytes] = []
            remaining = _MAX_BYTES
            while remaining > 0:
                if cancel_state is not None:
                    cancel_state.check()
                chunk = response.read(min(_READ_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            if cancel_state is not None:
                cancel_state.check()
            final_url = response.geturl() or url
            return b"".join(chunks).decode("utf-8", "replace"), final_url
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
    opener: urllib.request.OpenerDirector | None = None,
) -> str:
    text, _ = fetch_text_with_url(
        url,
        headers,
        cookies,
        timeout,
        pinned_addrs=pinned_addrs,
        cancel_event=cancel_event,
        opener=opener,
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
    opener: urllib.request.OpenerDirector | None = None,
) -> tuple[str, str] | None:
    remaining = _check_probe_budget(deadline, cancel_event)
    kwargs: dict = {
        "timeout": remaining,
        "pinned_addrs": pinned_addrs,
        "cancel_event": cancel_event,
    }
    if opener is not None:
        kwargs["opener"] = opener
    try:
        return fetch_text_with_url(url, headers, cookies, **kwargs)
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
    _check_probe_budget(deadline, cancel_event)
    auth_opener: urllib.request.OpenerDirector | None = None
    if isinstance(cookies, http.cookiejar.CookieJar):
        probe_cookies: CookieInput = cookies
        if len(cookies) > 0:
            auth_opener = build_pinned_opener(cookies)
    elif isinstance(cookies, Sequence) and not isinstance(cookies, (str, bytes)):
        probe_cookies = build_cookie_jar(cookies) if cookies else None
        if probe_cookies is not None and len(probe_cookies) > 0:
            auth_opener = build_pinned_opener(probe_cookies)
    else:
        probe_cookies = cookies

    fetched = _fetch_probe_playlist(
        url,
        headers,
        probe_cookies,
        deadline=deadline,
        pinned_addrs=pinned_addrs,
        cancel_event=cancel_event,
        allow_unresolvable=False,
        label="probe",
        opener=auth_opener,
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
    send_variant_cookies = (
        probe_cookies is not None and same_site is not None and same_site(url, best_url)
    )
    variant_cookies = probe_cookies if send_variant_cookies else None
    variant_opener = auth_opener if send_variant_cookies else None

    variant_fetched = _fetch_probe_playlist(
        best_url,
        headers,
        variant_cookies,
        deadline=deadline,
        pinned_addrs=variant_addrs,
        cancel_event=cancel_event,
        allow_unresolvable=True,
        label="variant",
        opener=variant_opener,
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
