"""Network target guard: allow only http(s) URLs that resolve to public IP addresses."""

from collections import OrderedDict
import errno
import ipaddress
import socket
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


class ConnectCancelled(Exception):
    """Raised when an in-flight pinned TCP connect is cancelled."""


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


def _abort_socket(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


_FAILED_ADDRS_LOCK = threading.Lock()
_FAILED_ADDRS: OrderedDict[tuple[str, int], float] = OrderedDict()


def clear_failed_addr_cache() -> None:
    """Clear short-lived connect failure memory (primarily for test isolation)."""
    with _FAILED_ADDRS_LOCK:
        _FAILED_ADDRS.clear()


def _record_connect_failure(addr: str, port: int) -> None:
    key = (addr, port)
    now = time.monotonic()
    with _FAILED_ADDRS_LOCK:
        if len(_FAILED_ADDRS) >= _FAILED_ADDR_MAX_ENTRIES and key not in _FAILED_ADDRS:
            expired = [k for k, exp in _FAILED_ADDRS.items() if exp <= now]
            for k in expired:
                del _FAILED_ADDRS[k]
            while len(_FAILED_ADDRS) >= _FAILED_ADDR_MAX_ENTRIES:
                _FAILED_ADDRS.popitem(last=False)
        _FAILED_ADDRS[key] = now + _FAILED_ADDR_TTL
        _FAILED_ADDRS.move_to_end(key)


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
            key = (addr, port)
            exp = _FAILED_ADDRS.get(key)
            if exp is not None:
                if exp > now:
                    failed.append(addr)
                    continue
                del _FAILED_ADDRS[key]
            healthy.append(addr)
    return healthy + failed


def _apply_tcp_nodelay(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError as e:
        if e.errno != errno.ENOPROTOOPT:
            _abort_socket(sock)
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


def connect_pinned_with_addr(
    addrs: tuple[str, ...],
    port: int,
    timeout: float | object | None = _CONNECT_TIMEOUT,
    *,
    source_address: tuple[str, int] | None = None,
    cancel_event: threading.Event | None = None,
    stagger_delay: float | None = None,
) -> tuple[socket.socket, str]:
    """Open a TCP socket directly to one of the already-validated public IP addresses."""
    if cancel_event is not None and cancel_event.is_set():
        raise ConnectCancelled("connect cancelled")
    if not addrs:
        raise OSError("no addresses to connect")

    effective_timeout = _normalize_timeout(timeout)
    effective_stagger = _CONNECT_STAGGER_DELAY if stagger_delay is None else stagger_delay

    if len(addrs) == 1 and cancel_event is None:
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
    done_cond = threading.Condition()
    winner: socket.socket | None = None
    winner_index: int | None = None
    last_err: OSError | None = None
    completed_attempts = 0
    cancelled = False
    finished = False
    attempt_failed = [False] * len(candidates)

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def _attempt(idx: int, addr: str, attempt_timeout: float | None) -> None:
        nonlocal winner, winner_index, last_err, completed_attempts
        sock: socket.socket | None = None
        err: OSError | None = None
        try:
            sock = _dial_socket(addr, port, attempt_timeout, source_address)
            _apply_tcp_nodelay(sock)
        except OSError as e:
            sock = None
            err = e

        should_close = False
        won = False
        with done_cond:
            completed_attempts += 1
            if sock is not None:
                if winner is None and not cancelled and not _is_cancelled():
                    winner = sock
                    winner_index = idx
                    won = True
                    done_cond.notify_all()
                else:
                    should_close = True
            else:
                attempt_failed[idx] = True
                if err is not None:
                    last_err = err
                done_cond.notify_all()

        if should_close and sock is not None:
            _abort_socket(sock)
        elif won:
            _clear_connect_failure(addr, port)
        elif err is not None and not _is_cancelled():
            _record_connect_failure(addr, port)

    if cancel_event is not None:
        def _watch_cancel() -> None:
            while not finished:
                if cancel_event.wait(timeout=_CANCEL_POLL_INTERVAL):
                    with done_cond:
                        done_cond.notify_all()
                    return

        threading.Thread(
            target=_watch_cancel,
            name="bvd-connect-cancel",
            daemon=True,
        ).start()

    try:
        launched = 0
        for idx, addr in enumerate(candidates):
            if _is_cancelled():
                break
            if deadline is None:
                remaining: float | None = None
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
            t = threading.Thread(
                target=_attempt,
                args=(idx, addr, remaining),
                name=f"bvd-connect-{idx}",
                daemon=True,
            )
            t.start()
            launched += 1

            if idx + 1 < len(candidates):
                stagger_at = time.monotonic() + effective_stagger
                stagger_deadline = stagger_at if deadline is None else min(deadline, stagger_at)
                with done_cond:
                    while winner is None and not attempt_failed[idx] and not _is_cancelled():
                        wait_for = stagger_deadline - time.monotonic()
                        if wait_for <= 0:
                            break
                        done_cond.wait(timeout=wait_for)
                    if winner is not None or _is_cancelled():
                        break

        with done_cond:
            while winner is None and completed_attempts < launched and not _is_cancelled():
                if deadline is None:
                    done_cond.wait()
                else:
                    wait_for = deadline - time.monotonic()
                    if wait_for <= 0:
                        break
                    done_cond.wait(timeout=wait_for)
            cancelled = True
            was_cancelled = _is_cancelled()
            result_sock = winner
            result_idx = winner_index
            final_err = last_err
    finally:
        finished = True

    if was_cancelled:
        if result_sock is not None:
            _abort_socket(result_sock)
        raise ConnectCancelled("connect cancelled")

    if result_sock is not None:
        if result_idx is not None:
            for failed_idx in range(result_idx):
                _record_connect_failure(candidates[failed_idx], port)
            return result_sock, candidates[result_idx]
        return result_sock, candidates[0]

    for failed_idx in range(launched):
        _record_connect_failure(candidates[failed_idx], port)
    if final_err is not None:
        raise final_err
    raise TimeoutError(f"timed out connecting to {candidates!r} on port {port}")


def connect_pinned(
    addrs: tuple[str, ...],
    port: int,
    timeout: float | object | None = _CONNECT_TIMEOUT,
    *,
    source_address: tuple[str, int] | None = None,
    cancel_event: threading.Event | None = None,
    stagger_delay: float | None = None,
) -> socket.socket:
    """Open a TCP socket directly to one of the already-validated public IP addresses."""
    sock, _addr = connect_pinned_with_addr(
        addrs,
        port,
        timeout=timeout,
        source_address=source_address,
        cancel_event=cancel_event,
        stagger_delay=stagger_delay,
    )
    return sock
