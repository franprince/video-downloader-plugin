"""Shared DNS-pinned, SSRF-guarded urllib HTTP(S) transport."""

from collections.abc import Iterable
import errno
import http.client
import http.cookiejar
import socket
import ssl
import sys
import threading
import urllib.request

from .netguard import ConnectCancelled, connect_pinned, validate_public_url

_DEFAULT_STRIP_REDIRECT_HEADERS = frozenset({"host"})


class FetchCancelled(Exception):
    """Raised when an in-flight HTTP fetch is cancelled."""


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


class _PinnedConnectionMixin:
    def __init__(
        self,
        host,
        *args,
        pinned_addrs: tuple[str, ...],
        cancel_state=None,
        **kwargs,
    ):
        self._pinned_addrs = pinned_addrs
        self._cancel_state = cancel_state
        super().__init__(host, *args, **kwargs)

    def connect(self):
        if self._cancel_state is not None:
            self._cancel_state.check()
        sys.audit("http.client.connect", self, self.host, self.port)
        try:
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
    def __init__(
        self,
        *,
        strip_headers: Iterable[str] = _DEFAULT_STRIP_REDIRECT_HEADERS,
        strip_unredirected_headers: bool = False,
        default_max_redirects: int | None = None,
    ):
        self._strip_headers = frozenset(h.lower() for h in strip_headers)
        self._strip_unredirected_headers = strip_unredirected_headers
        self._default_max_redirects = default_max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        cancel_state = getattr(req, "_bvd_cancel_state", None)
        if cancel_state is not None and cancel_state.is_cancelled():
            fp.close()
            raise FetchCancelled("HLS fetch cancelled")
        max_hops = getattr(req, "_bvd_max_redirects", self._default_max_redirects)
        hops = None
        if max_hops is not None:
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
                if k.lower() in self._strip_headers:
                    del new_req.headers[k]
            if self._strip_unredirected_headers:
                for k in list(new_req.unredirected_hdrs):
                    if k.lower() in self._strip_headers:
                        del new_req.unredirected_hdrs[k]
            new_req._bvd_pinned_addrs = addrs
            if cancel_state is not None:
                new_req._bvd_cancel_state = cancel_state
            if max_hops is not None:
                new_req._bvd_redirect_hops = hops
                new_req._bvd_max_redirects = max_hops
        return new_req


def build_pinned_opener(
    cookie_jar: http.cookiejar.CookieJar | None = None,
    *,
    user_agent: str | None = None,
    strip_redirect_headers: Iterable[str] = _DEFAULT_STRIP_REDIRECT_HEADERS,
    strip_unredirected_headers: bool = False,
    max_redirects: int | None = None,
) -> urllib.request.OpenerDirector:
    """Build a DNS-pinned, SSRF-guarded urllib OpenerDirector."""
    opener = urllib.request.OpenerDirector()
    handlers: list[urllib.request.BaseHandler] = [
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
        _PublicRedirectHandler(
            strip_headers=strip_redirect_headers,
            strip_unredirected_headers=strip_unredirected_headers,
            default_max_redirects=max_redirects,
        ),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ]
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    for handler in handlers:
        opener.add_handler(handler)
    if user_agent is not None:
        opener.addheaders = [("User-Agent", user_agent)]
    return opener
