"""Small HLS playlist reader: live or finished, total duration, DRM."""

import errno
import http.client
import http.cookiejar
import re
import socket
import sys
import urllib.request
from pathlib import Path

from .netguard import validate_public_url

_EXTINF = re.compile(r"^#EXTINF:\s*([0-9.]+)", re.MULTILINE)
_MAX_BYTES = 2 * 1024 * 1024
_KEY = re.compile(r"^#EXT-X-(?:SESSION-)?KEY:(.*)$", re.MULTILINE)
_METHOD = re.compile(r"METHOD=([A-Z0-9-]+)")
_KEYFORMAT = re.compile(r'KEYFORMAT="([^"]*)"')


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


def _connect_pinned(addrs: tuple[str, ...], port: int, timeout, source_address):
    last_err: OSError | None = None
    for addr in addrs:
        try:
            return socket.create_connection((addr, port), timeout, source_address)
        except OSError as e:
            last_err = e
    assert last_err is not None
    raise last_err


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, *args, pinned_addrs: tuple[str, ...], **kwargs):
        self._pinned_addrs = pinned_addrs
        super().__init__(host, *args, **kwargs)

    def connect(self):
        sys.audit("http.client.connect", self, self.host, self.port)
        self.sock = _connect_pinned(self._pinned_addrs, self.port, self.timeout, self.source_address)
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as e:
            if e.errno != errno.ENOPROTOOPT:
                raise


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, *args, pinned_addrs: tuple[str, ...], **kwargs):
        self._pinned_addrs = pinned_addrs
        super().__init__(host, *args, **kwargs)

    def connect(self):
        sys.audit("http.client.connect", self, self.host, self.port)
        self.sock = _connect_pinned(self._pinned_addrs, self.port, self.timeout, self.source_address)
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as e:
            if e.errno != errno.ENOPROTOOPT:
                raise
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        addrs = getattr(req, "_bvd_pinned_addrs", None) or validate_public_url(req.full_url)
        return self.do_open(_PinnedHTTPConnection, req, pinned_addrs=addrs)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        addrs = getattr(req, "_bvd_pinned_addrs", None) or validate_public_url(req.full_url)
        return self.do_open(_PinnedHTTPSConnection, req, context=self._context, pinned_addrs=addrs)


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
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
        return new_req


def fetch_text(url: str, headers: dict, cookie_path: Path | None, timeout: float = 15) -> str:
    # The URL can come from a remote playlist, so only public web fetches are allowed:
    # no file:, ftp:, data:, or non-public IP targets, not even through a redirect or DNS rebinding.
    addrs = validate_public_url(url)
    if cookie_path:
        from yt_dlp.cookies import YoutubeDLCookieJar  # handles #HttpOnly_ lines and 0 = session

        jar = YoutubeDLCookieJar(str(cookie_path))
        jar.load()
    else:
        jar = http.cookiejar.CookieJar()
    opener = urllib.request.OpenerDirector()
    for handler in (_PinnedHTTPHandler(), _PinnedHTTPSHandler(),
                    _PublicRedirectHandler(), urllib.request.HTTPDefaultErrorHandler(),
                    urllib.request.HTTPErrorProcessor(), urllib.request.HTTPCookieProcessor(jar)):
        opener.add_handler(handler)
    request = urllib.request.Request(url, headers=dict(headers or {}))
    request._bvd_pinned_addrs = addrs
    with opener.open(request, timeout=timeout) as response:
        return response.read(_MAX_BYTES).decode("utf-8", "replace")
