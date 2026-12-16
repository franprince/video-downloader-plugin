"""Network target guard: allow only http(s) URLs that resolve to public IP addresses."""

from collections import OrderedDict
import ipaddress
import socket
import threading
import time
import urllib.parse

_DNS_CACHE_TTL = 30.0
_DNS_CACHE_MAX_ENTRIES = 256


class _InflightLookup:
    __slots__ = ("event", "addrs", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.addrs: tuple[str, ...] | None = None
        self.error: BaseException | None = None


_DNS_CACHE_LOCK = threading.Lock()
_DNS_CACHE: OrderedDict[str, tuple[float, tuple[str, ...]]] = OrderedDict()
_DNS_INFLIGHT: dict[str, _InflightLookup] = {}
_DNS_CACHE_GENERATION = 0


def clear_dns_cache() -> None:
    """Clear cached public DNS results (primarily for test isolation)."""
    global _DNS_CACHE_GENERATION
    with _DNS_CACHE_LOCK:
        _DNS_CACHE.clear()
        _DNS_CACHE_GENERATION += 1


def _validate_addrs(addrs: tuple[str, ...], hostname: str, source: str) -> None:
    for addr in addrs:
        if not isinstance(addr, str) or not addr:
            raise ValueError(f"invalid {source} address {addr!r} for {hostname!r}")
        try:
            public = is_public_ip(addr)
        except ValueError as e:
            raise ValueError(f"invalid {source} address {addr!r} for {hostname!r}") from e
        if not public:
            raise ValueError(f"refusing non-public address {addr} for {hostname!r}")


def _store_dns_cache(cache_key: str, addrs: tuple[str, ...], generation: int) -> None:
    now = time.monotonic()
    with _DNS_CACHE_LOCK:
        if _DNS_CACHE_GENERATION != generation:
            return
        if len(_DNS_CACHE) >= _DNS_CACHE_MAX_ENTRIES and cache_key not in _DNS_CACHE:
            expired = [k for k, (exp, _) in _DNS_CACHE.items() if exp <= now]
            for k in expired:
                del _DNS_CACHE[k]
            while len(_DNS_CACHE) >= _DNS_CACHE_MAX_ENTRIES:
                _DNS_CACHE.popitem(last=False)
        _DNS_CACHE[cache_key] = (now + _DNS_CACHE_TTL, addrs)
        _DNS_CACHE.move_to_end(cache_key)


def is_public_ip(addr: str) -> bool:
    """Return True only for globally routable unicast IP addresses."""
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_global
        and not ip.is_multicast
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_unspecified
        and not ip.is_reserved
        and not getattr(ip, "is_site_local", False)
    )


def validate_public_url(
    url: str,
    *,
    pinned_addrs: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    """Validate that url uses http(s) and targets exclusively public IP addresses.

    When pinned_addrs is provided, validates that it is a non-empty tuple of public IP
    strings without performing DNS resolution. Returns a non-empty tuple of validated IP
    address strings, or raises ValueError.
    """
    if not isinstance(url, str) or not url:
        raise ValueError("refusing empty or invalid URL")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"refusing non-HTTP URL: {url[:100]}")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"refusing URL without hostname: {url[:100]}")
    # Access parsed.port to reject malformed/out-of-range ports early.
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    if pinned_addrs is not None:
        if not isinstance(pinned_addrs, tuple) or not pinned_addrs:
            raise ValueError("refusing empty or invalid pinned_addrs")
        _validate_addrs(pinned_addrs, hostname, "pinned")
        return pinned_addrs

    bare_host = hostname.split("%", 1)[0]
    try:
        ipaddress.ip_address(bare_host)
    except ValueError:
        pass
    else:
        if not is_public_ip(bare_host):
            raise ValueError(f"refusing non-public address {bare_host}")
        return (bare_host,)

    cache_key = hostname.lower()
    now = time.monotonic()
    with _DNS_CACHE_LOCK:
        cached = _DNS_CACHE.get(cache_key)
        if cached is not None:
            expires_at, cached_addrs = cached
            if expires_at > now:
                _DNS_CACHE.move_to_end(cache_key)
                return cached_addrs
            del _DNS_CACHE[cache_key]

        inflight = _DNS_INFLIGHT.get(cache_key)
        if inflight is None:
            inflight = _InflightLookup()
            _DNS_INFLIGHT[cache_key] = inflight
            generation = _DNS_CACHE_GENERATION
            is_leader = True
        else:
            generation = 0
            is_leader = False

    if not is_leader:
        inflight.event.wait()
        if inflight.error is not None:
            if isinstance(inflight.error, ValueError):
                raise ValueError(str(inflight.error)) from inflight.error.__cause__
            raise inflight.error
        assert inflight.addrs is not None
        return inflight.addrs

    try:
        try:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except OSError as e:
            raise ValueError(f"could not resolve host {hostname!r}: {e}") from e

        addrs = tuple(dict.fromkeys(sockaddr[0] for *_, sockaddr in infos if sockaddr))
        if not addrs:
            raise ValueError(f"no addresses resolved for host {hostname!r}")

        _validate_addrs(addrs, hostname, "resolved")
        inflight.addrs = addrs
        _store_dns_cache(cache_key, addrs, generation)
        return addrs
    except BaseException as e:
        inflight.error = e
        raise
    finally:
        with _DNS_CACHE_LOCK:
            if _DNS_INFLIGHT.get(cache_key) is inflight:
                del _DNS_INFLIGHT[cache_key]
        inflight.event.set()
