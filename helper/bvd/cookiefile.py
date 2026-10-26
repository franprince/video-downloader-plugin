"""Write browser cookies to a Netscape cookies file for yt-dlp --cookies."""

import os
import tempfile
from pathlib import Path

_HEADER = "# Netscape HTTP Cookie File\n"
_BAD_CHARS = ("\t", "\r", "\n")


def _line(cookie: dict) -> str | None:
    name, value = cookie["name"], cookie["value"]
    if any(c in name or c in value for c in _BAD_CHARS):
        return None
    domain = cookie["domain"]
    if cookie.get("hostOnly"):
        domain, subdomains = domain.lstrip("."), "FALSE"
    else:
        domain, subdomains = "." + domain.lstrip("."), "TRUE"
    expiry = int(cookie["expirationDate"]) if "expirationDate" in cookie else 0  # 0 = session cookie
    prefix = "#HttpOnly_" if cookie.get("httpOnly") else ""
    secure = "TRUE" if cookie.get("secure") else "FALSE"
    return "\t".join([prefix + domain, subdomains, cookie.get("path") or "/", secure, str(expiry), name, value]) + "\n"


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
