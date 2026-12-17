"""Network target guard: allow only http(s) URLs that resolve to public IP addresses."""

from collections import OrderedDict
import errno
import ipaddress
import os
import select
import selectors
import socket
import sys
import threading
import time
import urllib.parse

_DNS_CACHE_TTL = 30.0
_DNS_CACHE_MAX_ENTRIES = 256
_CONNECT_TIMEOUT = 15.0
_CONNECT_STAGGER_DELAY = 0.25
_FAILED_ADDR_TTL = 60.0
_FAILED_ADDR_MAX_ENTRIES = 512
_CANCEL_POLL_INTERVAL = 0.05
_WSAEWOULDBLOCK = 10035
_CANCEL_SELECTOR_TOKEN = object()


class ConnectCancelled(Exception):
    """Raised when an in-flight pinned TCP connect is cancelled."""


class _InflightLookup:
    __slots__ = ("event", "addrs", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.addrs: tuple[str, ...] | None = None
        self.error: BaseException | None = None


class UnresolvableHostError(ValueError):
    """The hostname did not resolve: a lookup failure, not a refused (non-public) address."""


def _ttl_cache_put(cache: OrderedDict, key, value, now: float, ttl: float, max_entries: int) -> None:
    if len(cache) >= max_entries and key not in cache:
        for k in [k for k, (exp, _) in cache.items() if exp <= now]:
            del cache[k]
        while len(cache) >= max_entries:
            cache.popitem(last=False)
    cache[key] = (now + ttl, value)
    cache.move_to_end(key)


def _ttl_cache_get(cache: OrderedDict, key, now: float, *, touch: bool = False):
    cached = cache.get(key)
    if cached is not None:
        expires_at, value = cached
        if expires_at > now:
            if touch:
                cache.move_to_end(key)
            return value
        del cache[key]
    return None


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
        if _DNS_CACHE_GENERATION == generation:
            _ttl_cache_put(_DNS_CACHE, cache_key, addrs, now, _DNS_CACHE_TTL, _DNS_CACHE_MAX_ENTRIES)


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


def is_local_or_private_host(host: str) -> bool:
    """Return True if host is empty, localhost/.localhost, or a non-public IP literal."""
    host_no_dot = host.lower().rstrip(".")
    if not host_no_dot or host_no_dot == "localhost" or host_no_dot.endswith(".localhost"):
        return True
    bare_host = host_no_dot.split("%", 1)[0]
    try:
        ipaddress.ip_address(bare_host)
    except ValueError:
        if bare_host.isascii():
            try:
                packed = socket.inet_aton(bare_host)
            except OSError:
                packed = None
            if packed is not None and not is_public_ip(str(ipaddress.IPv4Address(packed))):
                return True
        return False
    return not is_public_ip(bare_host)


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
        cached_addrs = _ttl_cache_get(_DNS_CACHE, cache_key, now, touch=True)
        if cached_addrs is not None:
            return cached_addrs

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
                raise type(inflight.error)(str(inflight.error)) from inflight.error.__cause__
            raise inflight.error
        assert inflight.addrs is not None
        return inflight.addrs

    try:
        try:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except OSError as e:
            raise UnresolvableHostError(f"could not resolve host {hostname!r}: {e}") from e

        addrs = tuple(dict.fromkeys(sockaddr[0] for *_, sockaddr in infos if sockaddr))
        if not addrs:
            raise UnresolvableHostError(f"no addresses resolved for host {hostname!r}")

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


def abort_socket(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


_FAILED_ADDRS_LOCK = threading.Lock()
_FAILED_ADDRS: OrderedDict[tuple[str, int], tuple[float, bool]] = OrderedDict()


def clear_failed_addr_cache() -> None:
    """Clear short-lived connect failure memory (primarily for test isolation)."""
    with _FAILED_ADDRS_LOCK:
        _FAILED_ADDRS.clear()


def _record_connect_failure(addr: str, port: int) -> None:
    now = time.monotonic()
    with _FAILED_ADDRS_LOCK:
        _ttl_cache_put(_FAILED_ADDRS, (addr, port), True, now, _FAILED_ADDR_TTL, _FAILED_ADDR_MAX_ENTRIES)


def _clear_connect_failure(addr: str, port: int) -> None:
    with _FAILED_ADDRS_LOCK:
        _FAILED_ADDRS.pop((addr, port), None)


def _order_connect_candidates(addrs: tuple[str, ...], port: int) -> list[str]:
    v6 = [addr for addr in addrs if ":" in addr]
    v4 = [addr for addr in addrs if ":" not in addr]
    interleaved: list[str] = []
    i = 0
    while i < len(v6) or i < len(v4):
        if i < len(v6):
            interleaved.append(v6[i])
        if i < len(v4):
            interleaved.append(v4[i])
        i += 1

    now = time.monotonic()
    healthy: list[str] = []
    failed: list[str] = []
    with _FAILED_ADDRS_LOCK:
        for addr in interleaved:
            if _ttl_cache_get(_FAILED_ADDRS, (addr, port), now) is not None:
                failed.append(addr)
            else:
                healthy.append(addr)
    return healthy + failed


def _apply_tcp_nodelay(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError as e:
        if e.errno != errno.ENOPROTOOPT:
            abort_socket(sock)
            raise


def _normalize_timeout(timeout: float | object | None) -> float | None:
    if timeout is socket._GLOBAL_DEFAULT_TIMEOUT:
        return socket.getdefaulttimeout()
    if timeout is None:
        return None
    return float(timeout)


def _dial_socket(
    addr: str,
    port: int,
    timeout: float | object | None,
    source_address: tuple[str, int] | None,
) -> socket.socket:
    if source_address is None:
        return socket.create_connection((addr, port), timeout=timeout)
    return socket.create_connection((addr, port), timeout=timeout, source_address=source_address)


def _os_error_from_errno(err_code: int) -> OSError:
    return OSError(err_code, os.strerror(err_code))


def _create_nonblocking_socket(
    addr: str,
    port: int,
    source_address: tuple[str, int] | None = None,
) -> tuple[socket.socket, tuple[str, int]]:
    family = socket.AF_INET6 if ":" in addr else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setblocking(False)
        if source_address is not None:
            sock.bind(source_address)
    except BaseException:
        abort_socket(sock)
        raise
    return sock, (addr, port)


def _connect_in_progress(err_code: int) -> bool:
    # A non-blocking connect that has started reports EINPROGRESS on POSIX and WSAEWOULDBLOCK on
    # Windows. EAGAIN/EWOULDBLOCK on Linux mean no local port was free: nothing is in progress,
    # and the unconnected socket would still poll writable, so it must count as a failure.
    if sys.platform == "win32":
        return err_code in (_WSAEWOULDBLOCK, errno.EINPROGRESS)
    return err_code == errno.EINPROGRESS


def _resolve_cancel_fd(
    cancel_event: threading.Event | None,
    cancel_fd: int | socket.socket | None,
) -> int | socket.socket | None:
    if cancel_fd is not None:
        return cancel_fd
    if cancel_event is not None:
        fileno_fn = getattr(cancel_event, "fileno", None)
        if callable(fileno_fn):
            fd = fileno_fn()
            if isinstance(fd, int) and fd >= 0:
                return fd
    return None


def _is_cancel_fd_signaled(cancel_fd: int | socket.socket | None) -> bool:
    if cancel_fd is None:
        return False
    # Errors propagate: an unusable fd (closed, or past select's FD_SETSIZE) is a caller bug,
    # and treating it as "cancelled" would make every connect fail spuriously.
    readable, _, _ = select.select([cancel_fd], [], [], 0.0)
    return bool(readable)


def connect_pinned_with_addr(
    addrs: tuple[str, ...],
    port: int,
    timeout: float | object | None = _CONNECT_TIMEOUT,
    *,
    source_address: tuple[str, int] | None = None,
    cancel_event: threading.Event | None = None,
    stagger_delay: float | None = None,
    cancel_fd: int | socket.socket | None = None,
) -> tuple[socket.socket, str]:
    """Open a TCP socket directly to one of the already-validated public IP addresses."""
    resolved_cancel_fd = _resolve_cancel_fd(cancel_event, cancel_fd)

    def _is_cancelled() -> bool:
        if cancel_event is not None and cancel_event.is_set():
            return True
        if resolved_cancel_fd is not None and _is_cancel_fd_signaled(resolved_cancel_fd):
            return True
        return False

    if _is_cancelled():
        raise ConnectCancelled("connect cancelled")
    if not addrs:
        raise OSError("no addresses to connect")

    effective_timeout = _normalize_timeout(timeout)
    effective_stagger = max(0.0, _CONNECT_STAGGER_DELAY if stagger_delay is None else float(stagger_delay))

    if len(addrs) == 1 and cancel_event is None and resolved_cancel_fd is None:
        addr = addrs[0]
        try:
            sock = _dial_socket(addr, port, effective_timeout, source_address)
            _apply_tcp_nodelay(sock)
            _clear_connect_failure(addr, port)
            return sock, addr
        except OSError:
            _record_connect_failure(addr, port)
            raise

    candidates = _order_connect_candidates(addrs, port) if len(addrs) > 1 else [addrs[0]]
    deadline = None if effective_timeout is None else time.monotonic() + effective_timeout
    use_win32_select = sys.platform == "win32"
    selector: selectors.BaseSelector | None = None if use_win32_select else selectors.DefaultSelector()

    # Map active non-blocking sockets to (candidate_index, ip_addr).
    pending: dict[socket.socket, tuple[int, str]] = {}
    failed_addrs: list[str] = []
    last_err: OSError | None = None
    next_idx = 0
    last_launched_idx = -1
    next_launch_at: float | None = None

    def _finalize_winner(sock: socket.socket, idx: int, addr: str) -> tuple[socket.socket, str] | None:
        nonlocal last_err
        if _is_cancelled():
            abort_socket(sock)
            raise ConnectCancelled("connect cancelled")
        try:
            # Writable with SO_ERROR 0 doesn't prove a connection: confirm there is a peer.
            sock.getpeername()
            sock.settimeout(effective_timeout)
            _apply_tcp_nodelay(sock)
        except OSError as e:
            abort_socket(sock)
            last_err = e
            failed_addrs.append(addr)
            return None
        _clear_connect_failure(addr, port)
        for failed_idx in range(idx):
            _record_connect_failure(candidates[failed_idx], port)
        for failed_addr in failed_addrs:
            if failed_addr != addr:
                _record_connect_failure(failed_addr, port)
        return sock, addr

    try:
        if selector is not None and resolved_cancel_fd is not None:
            selector.register(resolved_cancel_fd, selectors.EVENT_READ, _CANCEL_SELECTOR_TOKEN)

        while True:
            if _is_cancelled():
                raise ConnectCancelled("connect cancelled")

            now = time.monotonic()
            if deadline is not None and now >= deadline:
                break

            while next_idx < len(candidates) and (
                not pending or (next_launch_at is not None and now >= next_launch_at)
            ):
                if _is_cancelled():
                    raise ConnectCancelled("connect cancelled")
                now = time.monotonic()
                if deadline is not None and now >= deadline:
                    break

                idx = next_idx
                addr = candidates[idx]
                next_idx += 1
                last_launched_idx = idx
                sock: socket.socket | None = None
                try:
                    sock, target_addr = _create_nonblocking_socket(addr, port, source_address)
                    err_code = sock.connect_ex(target_addr)
                except OSError as e:
                    if sock is not None:
                        abort_socket(sock)
                    last_err = e
                    failed_addrs.append(addr)
                    next_launch_at = time.monotonic()
                    continue

                if err_code == 0:
                    winner = _finalize_winner(sock, idx, addr)
                    if winner is not None:
                        return winner
                    next_launch_at = time.monotonic()
                    continue

                if _connect_in_progress(err_code):
                    try:
                        if selector is not None:
                            selector.register(sock, selectors.EVENT_WRITE, (idx, addr))
                        pending[sock] = (idx, addr)
                    except (OSError, ValueError) as e:
                        abort_socket(sock)
                        last_err = e if isinstance(e, OSError) else OSError(str(e))
                        failed_addrs.append(addr)
                        next_launch_at = time.monotonic()
                        continue
                    next_launch_at = (
                        time.monotonic() + effective_stagger if next_idx < len(candidates) else None
                    )
                    break

                abort_socket(sock)
                last_err = _os_error_from_errno(err_code)
                failed_addrs.append(addr)
                next_launch_at = time.monotonic()

            if not pending:
                break

            now = time.monotonic()
            wait_timeout: float | None = None
            if deadline is not None:
                remaining = deadline - now
                if remaining <= 0:
                    break
                wait_timeout = remaining
            if next_idx < len(candidates) and next_launch_at is not None:
                until_next = next_launch_at - now
                if until_next <= 0:
                    continue
                wait_timeout = until_next if wait_timeout is None else min(wait_timeout, until_next)
            if cancel_event is not None and resolved_cancel_fd is None:
                wait_timeout = (
                    _CANCEL_POLL_INTERVAL
                    if wait_timeout is None
                    else min(wait_timeout, _CANCEL_POLL_INTERVAL)
                )

            ready_socks: list[socket.socket] = []
            cancel_signaled = False
            if use_win32_select:
                rlist = [resolved_cancel_fd] if resolved_cancel_fd is not None else []
                wlist = list(pending)
                readable, writable, exceptional = select.select(rlist, wlist, wlist, wait_timeout)
                if readable:
                    cancel_signaled = True
                seen: set[socket.socket] = set()
                for ready_sock in writable:
                    if ready_sock not in seen:
                        seen.add(ready_sock)
                        ready_socks.append(ready_sock)
                for ready_sock in exceptional:
                    if ready_sock not in seen:
                        seen.add(ready_sock)
                        ready_socks.append(ready_sock)
            else:
                assert selector is not None
                for key, _events in selector.select(timeout=wait_timeout):
                    if key.data is _CANCEL_SELECTOR_TOKEN:
                        cancel_signaled = True
                    else:
                        ready_socks.append(key.fileobj)  # type: ignore[arg-type]

            if cancel_signaled or _is_cancelled():
                raise ConnectCancelled("connect cancelled")

            for ready_sock in ready_socks:
                entry = pending.pop(ready_sock, None)
                if entry is None:
                    continue
                if selector is not None:
                    try:
                        selector.unregister(ready_sock)
                    except (KeyError, ValueError):
                        pass
                idx, addr = entry
                try:
                    err_code = ready_sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                except OSError as e:
                    abort_socket(ready_sock)
                    last_err = e
                    failed_addrs.append(addr)
                    if idx == last_launched_idx and next_idx < len(candidates):
                        next_launch_at = time.monotonic()
                    continue

                if err_code == 0:
                    winner = _finalize_winner(ready_sock, idx, addr)
                    if winner is not None:
                        return winner
                else:
                    abort_socket(ready_sock)
                    last_err = _os_error_from_errno(err_code)
                    failed_addrs.append(addr)

                if idx == last_launched_idx and next_idx < len(candidates):
                    next_launch_at = time.monotonic()
    finally:
        if selector is not None:
            try:
                selector.close()
            except OSError:
                pass
        for sock in list(pending):
            abort_socket(sock)
        pending.clear()

    if _is_cancelled():
        raise ConnectCancelled("connect cancelled")

    for failed_idx in range(next_idx):
        _record_connect_failure(candidates[failed_idx], port)
    if last_err is not None:
        raise last_err
    raise TimeoutError(f"timed out connecting to {candidates!r} on port {port}")


def connect_pinned(
    addrs: tuple[str, ...],
    port: int,
    timeout: float | object | None = _CONNECT_TIMEOUT,
    *,
    source_address: tuple[str, int] | None = None,
    cancel_event: threading.Event | None = None,
    stagger_delay: float | None = None,
    cancel_fd: int | socket.socket | None = None,
) -> socket.socket:
    """Open a TCP socket directly to one of the already-validated public IP addresses."""
    sock, _addr = connect_pinned_with_addr(
        addrs,
        port,
        timeout=timeout,
        source_address=source_address,
        cancel_event=cancel_event,
        stagger_delay=stagger_delay,
        cancel_fd=cancel_fd,
    )
    return sock
