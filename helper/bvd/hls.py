"""Small HLS playlist reader: live or finished, total duration, DRM."""

import errno
import http.client
import http.cookiejar
import re
import socket
import ssl
import sys
import threading
import urllib.request
from pathlib import Path

from .netguard import ConnectCancelled, connect_pinned, connect_pinned_with_addr, validate_public_url

_EXTINF = re.compile(r"^#EXTINF:\s*([0-9.]+)", re.MULTILINE)
_MAX_BYTES = 2 * 1024 * 1024
_READ_CHUNK_BYTES = 16 * 1024
_CANCEL_POLL_SECONDS = 0.05
_KEY = re.compile(r"^#EXT-X-(?:SESSION-)?KEY:(.*)$", re.MULTILINE)
_METHOD = re.compile(r"METHOD=([A-Z0-9-]+)")
_KEYFORMAT = re.compile(r'KEYFORMAT="([^"]*)"')


class FetchCancelled(Exception):
    """Raised when an in-flight HLS playlist fetch is cancelled."""


def _abort_socket(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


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
            _abort_socket(sock)
            if self.is_cancelled():
                raise FetchCancelled("HLS fetch cancelled")

    def cancel_active_socket(self) -> None:
        with self._lock:
            self._cancelled = True
            sock = self._sock
            self._sock = None
        if sock is not None:
            _abort_socket(sock)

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


def _connect_pinned_with_addr(
    addrs: tuple[str, ...],
    port: int,
    timeout,
    source_address,
    cancel_event: threading.Event | None = None,
) -> tuple[socket.socket, str]:
    return connect_pinned_with_addr(
        addrs,
        port,
        timeout=timeout,
        source_address=source_address,
        cancel_event=cancel_event,
    )


def _connect_pinned(
    addrs: tuple[str, ...],
    port: int,
    timeout,
    source_address,
    cancel_event: threading.Event | None = None,
):
    return connect_pinned(
        addrs,
        port,
        timeout=timeout,
        source_address=source_address,
        cancel_event=cancel_event,
    )


_DEFAULT_CONNECT_PINNED = _connect_pinned


class _PinnedConnectionMixin:
    def __init__(self, host, *args, pinned_addrs: tuple[str, ...],
                 cancel_state: _FetchCancelState | None = None, **kwargs):
        self._pinned_addrs = pinned_addrs
        self._cancel_state = cancel_state
        self.connected_addr: str | None = None
        super().__init__(host, *args, **kwargs)

    def connect(self):
        if self._cancel_state is not None:
            self._cancel_state.check()
        sys.audit("http.client.connect", self, self.host, self.port)
        try:
            if _connect_pinned is _DEFAULT_CONNECT_PINNED:
                if self._cancel_state is not None:
                    self.sock, self.connected_addr = _connect_pinned_with_addr(
                        self._pinned_addrs,
                        self.port,
                        self.timeout,
                        self.source_address,
                        cancel_event=self._cancel_state.event,
                    )
                else:
                    self.sock, self.connected_addr = _connect_pinned_with_addr(
                        self._pinned_addrs,
                        self.port,
                        self.timeout,
                        self.source_address,
                    )
            else:
                if self._cancel_state is not None:
                    self.sock = _connect_pinned(
                        self._pinned_addrs,
                        self.port,
                        self.timeout,
                        self.source_address,
                        cancel_event=self._cancel_state.event,
                    )
                else:
                    self.sock = _connect_pinned(
                        self._pinned_addrs,
                        self.port,
                        self.timeout,
                        self.source_address,
                    )
                self.connected_addr = self._pinned_addrs[0] if self._pinned_addrs else None
        except ConnectCancelled as e:
            raise FetchCancelled("HLS fetch cancelled") from e
        if self._cancel_state is not None:
            self._cancel_state.register_socket(self.sock)
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as e:
            if e.errno != errno.ENOPROTOOPT:
                raise


class _PinnedHTTPConnection(_PinnedConnectionMixin, http.client.HTTPConnection):
    pass


class _PinnedHTTPSConnection(_PinnedConnectionMixin, http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)
        if self._cancel_state is not None:
            self._cancel_state.register_socket(self.sock)


def _pinned_addrs_for(req) -> tuple[str, ...]:
    return getattr(req, "_bvd_pinned_addrs", None) or validate_public_url(req.full_url)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(
            _PinnedHTTPConnection,
            req,
            pinned_addrs=_pinned_addrs_for(req),
            cancel_state=getattr(req, "_bvd_cancel_state", None),
        )


_DEFAULT_HTTPS_CONTEXT: ssl.SSLContext | None = None
_DEFAULT_HTTPS_CONTEXT_LOCK = threading.Lock()


def _get_default_https_context() -> ssl.SSLContext:
    global _DEFAULT_HTTPS_CONTEXT
    context = _DEFAULT_HTTPS_CONTEXT
    if context is not None:
        return context
    with _DEFAULT_HTTPS_CONTEXT_LOCK:
        context = _DEFAULT_HTTPS_CONTEXT
        if context is None:
            context = http.client._create_https_context(http.client.HTTPSConnection._http_vsn)
            _DEFAULT_HTTPS_CONTEXT = context
        return context


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, debuglevel=0, context=None):
        urllib.request.AbstractHTTPHandler.__init__(self, debuglevel)
        self._context = context

    def https_open(self, req):
        context = self._context if self._context is not None else _get_default_https_context()
        return self.do_open(
            _PinnedHTTPSConnection,
            req,
            context=context,
            pinned_addrs=_pinned_addrs_for(req),
            cancel_state=getattr(req, "_bvd_cancel_state", None),
        )


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        cancel_state = getattr(req, "_bvd_cancel_state", None)
        if cancel_state is not None and cancel_state.is_cancelled():
            fp.close()
            raise FetchCancelled("HLS fetch cancelled")
        try:
            addrs = validate_public_url(newurl)
        except ValueError:
            fp.close()
            raise
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            for k in list(new_req.headers):
                if k.lower() == "host":
                    del new_req.headers[k]
            new_req._bvd_pinned_addrs = addrs
            if cancel_state is not None:
                new_req._bvd_cancel_state = cancel_state
        return new_req


def _build_opener(cookie_jar: http.cookiejar.CookieJar | None = None) -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    handlers: list[urllib.request.BaseHandler] = [
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
        _PublicRedirectHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ]
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    for handler in handlers:
        opener.add_handler(handler)
    return opener


_COOKIELESS_OPENER = _build_opener()


def fetch_text(
    url: str,
    headers: dict,
    cookie_path: Path | None,
    timeout: float = 15,
    *,
    pinned_addrs: tuple[str, ...] | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    if cancel_event is not None and cancel_event.is_set():
        raise FetchCancelled("HLS fetch cancelled")
    # The URL can come from a remote playlist, so only public web fetches are allowed:
    # no file:, ftp:, data:, or non-public IP targets, not even through a redirect or DNS rebinding.
    addrs = validate_public_url(url, pinned_addrs=pinned_addrs)
    if cookie_path:
        from yt_dlp.cookies import YoutubeDLCookieJar  # handles #HttpOnly_ lines and 0 = session

        jar = YoutubeDLCookieJar(str(cookie_path))
        jar.load()
        opener = _build_opener(jar)
    else:
        opener = _COOKIELESS_OPENER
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
        with opener.open(request, timeout=timeout) as response:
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
            return b"".join(chunks).decode("utf-8", "replace")
    except FetchCancelled:
        raise
    except Exception as e:
        if cancel_state is not None and cancel_state.is_cancelled():
            raise FetchCancelled("HLS fetch cancelled") from e
        raise
    finally:
        if cancel_state is not None:
            cancel_state.mark_closed()
