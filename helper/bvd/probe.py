"""Probe a URL with yt-dlp --print templates and summarize it for the popup."""

import contextlib
import http.cookiejar
import ipaddress
import logging
import re
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Sequence
from pathlib import Path

from .commands import build_probe_cmd, decode_json_value, parse_json_values, validate_headers
from .cookiefile import build_cookie_jar, write_cookie_file
from .hls import FetchCancelled, fetch_text, hls_summary, probe_hls
from .netguard import is_local_or_private_host, validate_public_url
from .procgroup import release_process_group, terminate_process_group, track_process_group
from .proxy import SSRFGuardProxy, proxy_env, redact_proxy_credentials
from .psl_data import PSL_RULES

log = logging.getLogger(__name__)

_LOGIN = re.compile(r"Sign in|Private video|members-only|This video is private", re.IGNORECASE)
_DRM = re.compile(r"\bDRM\b")
_MAX_ERROR = 300
_VIMEO_PAGE = re.compile(r"^https?://(?:www\.)?vimeo\.com/(?:channels/[\w-]+/)?(\d+)(?:/([\da-f]+))?/?(?:[?#].*)?$")

# Lazily indexed Public Suffix List rules (ICANN + PRIVATE), grouped by TLD.
_psl_raw_by_tld: dict[str, str] | None = None
_psl_rules_by_tld: dict[str, frozenset[str] | None] = {}


def _get_tld_rules(tld: str) -> frozenset[str] | None:
    global _psl_raw_by_tld
    if _psl_raw_by_tld is None:
        raw_map: dict[str, str] = {}
        for line in PSL_RULES.splitlines():
            sep = line.find(":")
            if sep > 0:
                raw_map[line[:sep]] = line[sep + 1:]
        _psl_raw_by_tld = raw_map
    if tld in _psl_rules_by_tld:
        return _psl_rules_by_tld[tld]
    raw = _psl_raw_by_tld.get(tld)
    rules = frozenset(raw.split(",")) if raw else None
    _psl_rules_by_tld[tld] = rules
    return rules


def _normalize_host(host: str | None) -> str:
    if not host:
        return ""
    stripped = host.rstrip(".")
    if not stripped:
        return ""
    if stripped.isascii():
        return stripped.lower()
    try:
        return stripped.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        return ""


def _is_ip_host(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _site_key(host: str) -> str | None:
    labels = host.split(".")
    n = len(labels)
    if n < 2 or any(not label for label in labels):
        return None
    tld_rules = _get_tld_rules(labels[-1])
    suffix_len = 1
    if tld_rules:
        for m in range(n, 1, -1):
            prefix = ".".join(labels[n - m:n - 1])
            if f"!{prefix}" in tld_rules:
                return ".".join(labels[n - m:])
            if suffix_len == 1:
                if prefix in tld_rules:
                    suffix_len = m
                else:
                    wild = "*" if m == 2 else "*." + ".".join(labels[n - m + 1:n - 1])
                    if wild in tld_rules:
                        suffix_len = m
    if n <= suffix_len:
        return None
    return ".".join(labels[n - suffix_len - 1:])


def is_same_site(url_a: str | None, url_b: str | None) -> bool:
    """Schemefully same-site check: matching http/https scheme and registrable site or exact IP/localhost host."""
    if not isinstance(url_a, str) or not isinstance(url_b, str):
        return False
    try:
        a = urllib.parse.urlsplit(url_a)
        b = urllib.parse.urlsplit(url_b)
    except ValueError:
        return False
    if a.scheme not in ("http", "https") or a.scheme != b.scheme:
        return False
    host_a = _normalize_host(a.hostname)
    host_b = _normalize_host(b.hostname)
    if not host_a or not host_b:
        return False
    if host_a == host_b:
        return True
    if host_a == "localhost" or host_b == "localhost" or _is_ip_host(host_a) or _is_ip_host(host_b):
        return False
    if "." not in host_a or "." not in host_b:
        return False
    site_a = _site_key(host_a)
    site_b = _site_key(host_b)
    return site_a is not None and site_a == site_b


def _safe_thumbnail_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    if is_local_or_private_host(parsed.hostname or ""):
        return None
    return url


def parse_probe(info: dict, kind: str, fallback_title: str | None = None) -> dict:
    formats = info.get("formats") or []
    clear = [f for f in formats if not f.get("has_drm")]
    heights = sorted({f["height"] for f in clear if f.get("height") and f.get("vcodec") != "none"}, reverse=True)
    title = (fallback_title or info.get("title") or "") if kind == "stream" else (info.get("title") or "")
    return {
        "isPlaylist": info.get("_type") == "playlist",
        "title": title,
        "thumbnail": _safe_thumbnail_url(info.get("thumbnail")),
        "duration": info.get("duration") or None,
        "extractor": info.get("extractor_key") or info.get("extractor") or "",
        "live": bool(info.get("is_live")) or info.get("live_status") in ("is_live", "is_upcoming"),
        "drm": bool(formats) and not clear,
        "heights": heights,
        "childUrls": [f["url"] for f in formats if (f.get("protocol") or "").startswith("m3u8") and f.get("url")],
        "useCookies": False,
    }


def needs_login(output: str) -> bool:
    return bool(_LOGIN.search(output))


def is_drm_error(output: str) -> bool:
    return bool(_DRM.search(output))


def short_error(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR:")]
    if errors:
        text = errors[-1][len("ERROR:"):].strip()
    elif lines:
        text = lines[-1]
    else:
        return "yt-dlp failed"
    return text if len(text) <= _MAX_ERROR else text[:_MAX_ERROR - 1] + "…"


def vimeo_player_url(url: str) -> str | None:
    """The embed-player URL for a vimeo.com video page, or None."""
    m = _VIMEO_PAGE.match(url)
    if not m:
        return None
    video_id, unlisted_hash = m.groups()
    return f"https://player.vimeo.com/video/{video_id}" + (f"?h={unlisted_hash}" if unlisted_hash else "")


class _Timeout(Exception):
    pass


class _Cancelled(Exception):
    pass


_CANCEL_POLL_SECONDS = 0.1
_KILL_GRACE_SECONDS = 1.0
_PIPE_DRAIN_TIMEOUT_SECONDS = 1.0


def _parse_probe_stdout(stdout: str) -> dict | None:
    """Parse BVD-PROBE / BVD-PROBE-PLAYLIST lines from yt-dlp stdout."""
    playlist_info: dict | None = None
    video_info: dict | None = None
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("BVD-PROBE-PLAYLIST "):
            try:
                values = parse_json_values(line[len("BVD-PROBE-PLAYLIST "):])
            except ValueError:
                continue
            if len(values) == 1 and isinstance(values[0], dict):
                playlist_info = {**values[0], "_type": "playlist"}
        elif line.startswith("BVD-PROBE "):
            payload = line[len("BVD-PROBE "):]
            try:
                meta, end = decode_json_value(payload)
            except ValueError:
                continue
            try:
                values = [meta, *parse_json_values(payload[end:])]
            except ValueError:
                # yt-dlp prints a bare NA for a missing field; that means no formats.
                values = [meta]
            if len(values) in (1, 2) and isinstance(values[0], dict):
                info = dict(values[0])
                raw_formats = values[1] if len(values) == 2 else None
                info["formats"] = [f for f in raw_formats if isinstance(f, dict)] if isinstance(raw_formats, list) else []
                video_info = info
    return playlist_info if playlist_info is not None else video_info


def _ytdlp_json(cmd: list[str], timeout: float, cancel_event: threading.Event | None = None,
                *, proxy_url: str | None = None) -> tuple[dict | None, str]:
    """Run a probe command. Returns (info, "") on success, (None, output) on failure."""
    if cancel_event and cancel_event.is_set():
        raise _Cancelled
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
        env=proxy_env(proxy_url) if proxy_url else None,
    )
    track_process_group(proc)
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel_event and cancel_event.is_set():
                raise _Cancelled
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _Timeout
            step = min(remaining, _CANCEL_POLL_SECONDS) if cancel_event is not None else remaining
            try:
                stdout, stderr = proc.communicate(timeout=step)
                break
            except subprocess.TimeoutExpired as e:
                if cancel_event is None:
                    raise _Timeout from e
    except BaseException:
        terminate_process_group(proc, _KILL_GRACE_SECONDS)
        try:
            proc.communicate(timeout=_PIPE_DRAIN_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
        raise
    release_process_group(proc)
    if cancel_event and cancel_event.is_set():
        raise _Cancelled
    if proc.returncode != 0:
        return None, stderr + stdout
    info = _parse_probe_stdout(stdout)
    if info is None:
        return None, "ERROR: yt-dlp returned unreadable output"
    return info, ""


def _title_from_url(url: str) -> str:
    try:
        stem = Path(urllib.parse.unquote(urllib.parse.urlsplit(url).path)).stem
    except ValueError:
        return ""
    return stem if stem and stem not in (".", "..") else ""


def run_probe(req: dict, work_dir: Path, ytdlp_cmd: Sequence[str] = ("yt-dlp",), timeout: float = 30,
              cancel_event: threading.Event | None = None, *, proxy_url: str | None = None) -> dict:
    if cancel_event and cancel_event.is_set():
        return {"ok": False, "error": "Probe cancelled", "drm": False, "cancelled": True}
    try:
        req_addrs = validate_public_url(req["url"])
        headers, referer = validate_headers(req.get("headers"), req.get("referer"), target_url=req["url"])
    except ValueError as e:
        log.warning("refusing to probe %s: %s", req.get("url"), e)
        return {"ok": False, "error": str(e), "drm": False}
    cookies = req.get("cookies") or None
    cookie_path: Path | None = None
    cookie_jar: http.cookiejar.CookieJar | None = None

    def get_cookie_file() -> Path | None:
        nonlocal cookie_path
        if not cookies:
            return None
        if cookie_path is None:
            work_dir.mkdir(parents=True, exist_ok=True)
            cookie_path = write_cookie_file(cookies, work_dir)
        return cookie_path

    def get_cookie_jar() -> http.cookiejar.CookieJar | None:
        nonlocal cookie_jar
        if not cookies:
            return None
        if cookie_jar is None:
            cookie_jar = build_cookie_jar(cookies)
        return cookie_jar

    ephemeral_proxy: SSRFGuardProxy | None = None
    try:
        deadline = time.monotonic() + timeout

        def remaining_timeout() -> float:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _Timeout
            return remaining

        youtube = (req.get("extractor") or "").startswith("Youtube")
        # yt-dlp warns that account cookies can get a YouTube account flagged, so
        # YouTube goes without them unless the video needs a login.
        use_cookies = bool(cookies) and not youtube

        if req.get("kind") == "stream" and req.get("streamKind") == "hls":
            hls_headers = dict(headers)
            if referer:
                hls_headers["Referer"] = referer
            try:
                hls_info = probe_hls(
                    req["url"],
                    hls_headers,
                    get_cookie_jar() if use_cookies else None,
                    timeout=remaining_timeout(),
                    pinned_addrs=req_addrs,
                    cancel_event=cancel_event,
                    same_site=is_same_site,
                )
            except FetchCancelled as e:
                raise _Cancelled from e
            except TimeoutError as e:
                raise _Timeout from e
            except ValueError as e:
                log.warning("refusing to probe %s: %s", req.get("url"), e)
                return {"ok": False, "error": str(e), "drm": False}
            if hls_info is not None:
                summary = {
                    "isPlaylist": False,
                    "title": req.get("title") or _title_from_url(req["url"]),
                    "thumbnail": None,
                    "duration": hls_info["duration"],
                    "extractor": "Generic",
                    "live": hls_info["live"],
                    "drm": hls_info["drm"],
                    "heights": hls_info["heights"],
                    "childUrls": hls_info["childUrls"],
                    "useCookies": use_cookies,
                    "url": req["url"],
                    "referer": referer,
                }
                return {"ok": True, "info": summary}

        primary_timeout = remaining_timeout()
        if proxy_url is None:
            ephemeral_proxy = SSRFGuardProxy()
        active_proxy_url = proxy_url if proxy_url is not None else ephemeral_proxy.url

        info, output = _ytdlp_json(
            build_probe_cmd(req, get_cookie_file() if use_cookies else None, ytdlp_cmd),
            primary_timeout, cancel_event, proxy_url=active_proxy_url,
        )
        if info is None and youtube and cookies and needs_login(output):
            retry_timeout = remaining_timeout()
            use_cookies = True
            info, output = _ytdlp_json(
                build_probe_cmd(req, get_cookie_file(), ytdlp_cmd),
                retry_timeout, cancel_event, proxy_url=active_proxy_url,
            )
        used = req
        used_addrs = req_addrs
        used_referer = referer
        player_url = vimeo_player_url(req["url"]) if info is None else None
        player_addrs = None
        if player_url:
            remaining_timeout()
            try:
                player_addrs = validate_public_url(player_url)
            except ValueError as e:
                log.warning("refusing to probe Vimeo fallback %s: %s", player_url, e)
                player_url = None
        if player_url:
            # yt-dlp needs a Vimeo login (or browser impersonation) for vimeo.com pages,
            # but public videos still work through the embed player.
            player_req = {**req, "url": player_url, "referer": req.get("referer") or req["url"]}
            player_headers, player_referer = validate_headers(
                player_req.get("headers"),
                player_req.get("referer"),
                target_url=player_url,
                source_url=req["url"],
            )
            player_req["headers"] = player_headers
            player_req["referer"] = player_referer
            fallback_timeout = remaining_timeout()
            player_info, _ = _ytdlp_json(
                build_probe_cmd(player_req, get_cookie_file() if use_cookies else None, ytdlp_cmd),
                fallback_timeout, cancel_event, proxy_url=active_proxy_url,
            )
            if player_info is not None:
                info, used, used_addrs, used_referer = player_info, player_req, player_addrs, player_referer
        if info is None:
            safe_error = short_error(redact_proxy_credentials(output, active_proxy_url))
            return {"ok": False, "error": safe_error, "drm": is_drm_error(output)}

        summary = parse_probe(info, req.get("kind", "site"), req.get("title"))
        summary["useCookies"] = use_cookies
        summary["url"] = used["url"]  # downloads must use the URL and Referer that worked
        summary["referer"] = used_referer
        if cancel_event and cancel_event.is_set():
            raise _Cancelled
        if summary["childUrls"] or req.get("streamKind") == "hls":
            _add_hls_details(
                summary,
                info,
                used,
                get_cookie_jar() if use_cookies else None,
                cancel_event=cancel_event,
                validated_addrs=used_addrs,
                timeout=deadline - time.monotonic(),
            )
        return {"ok": True, "info": summary}
    except _Cancelled:
        return {"ok": False, "error": "Probe cancelled", "drm": False, "cancelled": True}
    except _Timeout:
        return {"ok": False, "error": "Timed out while checking this video", "drm": False}
    finally:
        if ephemeral_proxy is not None:
            ephemeral_proxy.close()
        if cookie_path:
            cookie_path.unlink(missing_ok=True)


def _add_hls_details(
    summary: dict,
    info: dict,
    req: dict,
    cookie_jar: http.cookiejar.CookieJar | None,
    cancel_event: threading.Event | None = None,
    validated_addrs: tuple[str, ...] | None = None,
    timeout: float | None = None,
) -> None:
    """Read one media playlist. yt-dlp's master-playlist view misses live status and duration
    (generic HLS) and DRM that's only declared in media playlists (e.g. Vimeo's FairPlay streams)."""
    if cancel_event and cancel_event.is_set():
        raise _Cancelled
    if timeout is not None and timeout <= 0:
        return
    formats = info.get("formats") or []
    video = [f for f in formats if f.get("vcodec") != "none" and f.get("height")]
    hls_video = [f for f in video if (f.get("protocol") or "").startswith("m3u8") and f.get("url")]
    need_stream_details = req.get("kind") == "stream" and (not summary.get("live") or not summary.get("duration"))
    need_drm_check = not summary.get("drm") and len(hls_video) == len(video)
    if not need_stream_details and not need_drm_check:
        return
    url = max(hls_video, key=lambda f: f["height"])["url"] if hls_video else (summary["childUrls"] or [req["url"]])[0]
    hls_cookies = cookie_jar if is_same_site(req["url"], url) else None
    try:
        # A variant or child playlist is requested by the page's player, not reached by a redirect:
        # it gets the captured headers as sent (see probe_hls).
        headers, referer = validate_headers(req.get("headers"), req.get("referer"), target_url=url)
        if referer:
            headers["Referer"] = referer
        addrs = validated_addrs if (validated_addrs and url == req["url"]) else validate_public_url(url)
        fetch_kwargs: dict[str, object] = {"pinned_addrs": addrs, "cancel_event": cancel_event}
        if timeout is not None:
            fetch_kwargs["timeout"] = min(timeout, 15)
        hls = hls_summary(fetch_text(url, headers, hls_cookies, **fetch_kwargs))
    except FetchCancelled as e:
        raise _Cancelled from e
    except Exception as e:  # The probe result is still useful without these details.
        if cancel_event and cancel_event.is_set():
            raise _Cancelled from e
        log.warning("could not read HLS playlist %s: %s", url, e)
        return
    if req.get("kind") == "stream":
        summary["live"] = summary["live"] or hls["live"]
        summary["duration"] = summary["duration"] or hls["duration"]
    # Only call it DRM when there's no clear non-HLS video to fall back on.
    if hls["drm"] and len(hls_video) == len(video):
        summary["drm"] = True
