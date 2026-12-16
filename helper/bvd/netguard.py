"""Network target guard: allow only http(s) URLs that resolve to public IP addresses."""

import ipaddress
import socket
import urllib.parse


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
    )


def validate_public_url(url: str) -> tuple[str, ...]:
    """Validate that url uses http(s) and resolves exclusively to public IP addresses.

    Returns a non-empty tuple of validated IP address strings, or raises ValueError.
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

    bare_host = hostname.split("%", 1)[0]
    try:
        ipaddress.ip_address(bare_host)
    except ValueError:
        pass
    else:
        if not is_public_ip(bare_host):
            raise ValueError(f"refusing non-public address {bare_host}")
        return (bare_host,)

    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise ValueError(f"could not resolve host {hostname!r}: {e}") from e

    addrs = tuple(dict.fromkeys(sockaddr[0] for *_, sockaddr in infos if sockaddr))
    if not addrs:
        raise ValueError(f"no addresses resolved for host {hostname!r}")

    for addr in addrs:
        try:
            public = is_public_ip(addr)
        except ValueError as e:
            raise ValueError(f"invalid resolved address {addr!r} for {hostname!r}") from e
        if not public:
            raise ValueError(f"refusing non-public address {addr} for {hostname!r}")

    return addrs
