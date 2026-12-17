"""Keep host-only cookies on their exact host inside yt-dlp.

The helper writes browser cookies to a Netscape file, where a host-only cookie
gets include-subdomains FALSE. yt-dlp loads that file into a YoutubeDLCookieJar
with the stdlib default policy (DomainLiberal), which still sends the cookie to
every subdomain. The requests handler, which yt-dlp prefers when requests is
installed, also copies the jar into a fresh RequestsCookieJar with the default
policy for each request and redirect, so both jar classes need the fix.

This sets DomainStrictNonDomain on every jar of those classes: the browser rule,
and the one bvd.cookiefile.build_cookie_jar uses for the helper's own requests.
Cookies with include-subdomains TRUE (domain_specified) are unaffected.
"""

import http.cookiejar

from yt_dlp.cookies import YoutubeDLCookieJar

_STRICT_NON_DOMAIN = http.cookiejar.DefaultCookiePolicy.DomainStrictNonDomain


def _jar_classes() -> list[type[http.cookiejar.CookieJar]]:
    classes: list[type[http.cookiejar.CookieJar]] = [YoutubeDLCookieJar]
    try:
        from requests.cookies import RequestsCookieJar
    except ImportError:  # yt-dlp falls back to urllib, which uses YoutubeDLCookieJar directly.
        pass
    else:
        classes.append(RequestsCookieJar)
    return classes


def _make_host_only_strict(jar: http.cookiejar.CookieJar) -> None:
    policy = jar._policy
    if isinstance(policy, http.cookiejar.DefaultCookiePolicy):
        policy.strict_ns_domain |= _STRICT_NON_DOMAIN


def _install(cls: type[http.cookiejar.CookieJar]) -> None:
    if cls.__dict__.get("_bvd_host_only_installed"):
        return

    orig_init = cls.__init__

    def __init__(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        _make_host_only_strict(self)

    cls.__init__ = __init__
    cls._bvd_host_only_installed = True


for _cls in _jar_classes():
    _install(_cls)
