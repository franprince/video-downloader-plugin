"""Validate browser cookies into an in-memory CookieJar or a Netscape cookies file."""

from collections.abc import Iterable
import http.cookiejar
import os
import tempfile
from pathlib import Path
from typing import NamedTuple

_HEADER = "# Netscape HTTP Cookie File\n"
_BAD_CHARS = ("\t", "\r", "\n", "\x00")


class _ParsedCookie(NamedTuple):
    domain: str
    subdomains: bool
    path: str
    secure: bool
    expiry: int
    http_only: bool
    name: str
    value: str


def _parse_cookie(cookie: dict) -> _ParsedCookie | None:
    if not isinstance(cookie, dict):
        return None
    name = cookie.get("name")
    value = cookie.get("value")
    domain = cookie.get("domain")
    raw_path = cookie.get("path")
    path = "/" if raw_path is None or raw_path == "" else raw_path
    if not all(isinstance(field, str) for field in (name, value, domain, path)):
        return None
    if any(c in field for field in (name, value, domain, path) for c in _BAD_CHARS):
        return None
    bare_domain = domain.lstrip(".").lower()
    if not bare_domain.strip():
        return None
    if cookie.get("hostOnly"):
        cookie_domain, subdomains = bare_domain, False
    else:
        cookie_domain, subdomains = "." + bare_domain, True
    raw_expiry = cookie.get("expirationDate")
    if raw_expiry is None:
        expiry = 0  # 0 = session cookie
    elif isinstance(raw_expiry, bool) or not isinstance(raw_expiry, (int, float)):
        return None
    else:
        try:
            expiry = int(raw_expiry)
        except (ValueError, OverflowError):
            return None
    return _ParsedCookie(
        domain=cookie_domain,
        subdomains=subdomains,
        path=path,
        secure=bool(cookie.get("secure")),
        expiry=expiry,
        http_only=bool(cookie.get("httpOnly")),
        name=name,
        value=value,
    )


def _line(cookie: dict) -> str | None:
    parsed = _parse_cookie(cookie)
    if parsed is None:
        return None
    prefix = "#HttpOnly_" if parsed.http_only else ""
    subdomains = "TRUE" if parsed.subdomains else "FALSE"
    secure = "TRUE" if parsed.secure else "FALSE"
    return "\t".join([prefix + parsed.domain, subdomains, parsed.path, secure, str(parsed.expiry), parsed.name, parsed.value]) + "\n"


def build_cookie_jar(cookies: Iterable[dict]) -> http.cookiejar.CookieJar:
    """Build an in-memory stdlib CookieJar from browser cookie dicts."""
    policy = http.cookiejar.DefaultCookiePolicy(
        strict_ns_domain=http.cookiejar.DefaultCookiePolicy.DomainStrictNonDomain,
    )
    jar = http.cookiejar.CookieJar(policy=policy)
    for cookie in cookies:
        parsed = _parse_cookie(cookie)
        if parsed is None:
            continue
        name = parsed.name
        value: str | None = parsed.value
        if name == "":
            # Match Netscape/http.cookiejar convention for valueless cookies.
            name, value = value, None
        is_session = parsed.expiry == 0
        jar.set_cookie(
            http.cookiejar.Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=parsed.domain,
                domain_specified=parsed.subdomains,
                domain_initial_dot=parsed.subdomains,
                path=parsed.path,
                path_specified=False,
                secure=parsed.secure,
                expires=None if is_session else parsed.expiry,
                discard=is_session,
                comment=None,
                comment_url=None,
                rest={"HttpOnly": ""} if parsed.http_only else {},
            )
        )
    return jar


def write_cookie_file(cookies: list[dict], directory: Path) -> Path:
    """Write a mode-0600 cookies file in `directory`. The caller deletes it."""
    fd, path = tempfile.mkstemp(dir=directory, prefix="cookies-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(_HEADER)
        for cookie in cookies:
            line = _line(cookie)
            if line:
                f.write(line)
    return Path(path)
