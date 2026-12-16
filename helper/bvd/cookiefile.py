"""Write browser cookies to a Netscape cookies file for yt-dlp --cookies."""

import os
import tempfile
from pathlib import Path

_HEADER = "# Netscape HTTP Cookie File\n"
_BAD_CHARS = ("\t", "\r", "\n", "\x00")


def _line(cookie: dict) -> str | None:
    name = cookie.get("name")
    value = cookie.get("value")
    domain = cookie.get("domain")
    raw_path = cookie.get("path")
    path = "/" if raw_path is None or raw_path == "" else raw_path
    if not all(isinstance(field, str) for field in (name, value, domain, path)):
        return None
    if any(c in field for field in (name, value, domain, path) for c in _BAD_CHARS):
        return None
    bare_domain = domain.lstrip(".")
    if not bare_domain.strip():
        return None
    if cookie.get("hostOnly"):
        domain, subdomains = bare_domain, "FALSE"
    else:
        domain, subdomains = "." + bare_domain, "TRUE"
    expiry = int(cookie["expirationDate"]) if "expirationDate" in cookie else 0  # 0 = session cookie
    prefix = "#HttpOnly_" if cookie.get("httpOnly") else ""
    secure = "TRUE" if cookie.get("secure") else "FALSE"
    return "\t".join([prefix + domain, subdomains, path, secure, str(expiry), name, value]) + "\n"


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
