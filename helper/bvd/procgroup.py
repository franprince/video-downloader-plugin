"""Shared process-group termination helpers for yt-dlp subprocesses."""

import contextlib
import os
import signal
import subprocess
import threading
import time
import weakref
from collections.abc import Iterable

_GROUP_POLL_INTERVAL = 0.02

# Track per-Popen process-group state:
#   True  -> process group was started/observed alive and may still have live members.
#   False -> os.killpg raised ProcessLookupError/PermissionError; never signal again to avoid PGID reuse.
_group_lock = threading.Lock()
_group_active: weakref.WeakKeyDictionary[subprocess.Popen, bool] = weakref.WeakKeyDictionary()


def track_process_group(process: subprocess.Popen) -> None:
    """Record that process started a dedicated process group (pgid == process.pid)."""
    with _group_lock:
        if _group_active.get(process) is not False:
            _group_active[process] = True


def _can_signal_group(process: subprocess.Popen) -> bool:
    with _group_lock:
        state = _group_active.get(process)
        if state is False:
            return False
        if state is True:
            return True
        if process.poll() is None:
            _group_active[process] = True
            return True
        return False


def _mark_group_dead(process: subprocess.Popen) -> None:
    with _group_lock:
        _group_active[process] = False


def is_process_group_alive(process: subprocess.Popen) -> bool:
    """Return True if any member of process's tracked process group is still alive."""
    if not _can_signal_group(process):
        return False
    try:
        os.killpg(process.pid, 0)
    except (ProcessLookupError, PermissionError):
        _mark_group_dead(process)
        return False
    return True


def signal_process_group(process: subprocess.Popen, sig: int) -> None:
    if not _can_signal_group(process):
        return
    try:
        os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError):
        _mark_group_dead(process)


def _poll_and_kill_surviving_groups(
    processes: Iterable[subprocess.Popen],
    deadline: float,
    *,
    check_leader: bool,
) -> None:
    def _is_alive(process: subprocess.Popen) -> bool:
        return (check_leader and process.poll() is None) or is_process_group_alive(process)

    alive = [p for p in processes if _is_alive(p)]
    while alive:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_GROUP_POLL_INTERVAL, remaining))
        alive = [p for p in alive if _is_alive(p)]
    for process in alive:
        signal_process_group(process, signal.SIGKILL)


def escalate_kill(process: subprocess.Popen, grace_seconds: float, *, wait_after_kill: bool = False) -> None:
    _can_signal_group(process)
    deadline = time.monotonic() + grace_seconds
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        signal_process_group(process, signal.SIGKILL)
        if wait_after_kill:
            process.wait()
        return
    _poll_and_kill_surviving_groups((process,), deadline, check_leader=False)


def escalate_kill_all(
    processes: Iterable[subprocess.Popen],
    grace_seconds: float,
    *,
    wait_after_kill: bool = False,
) -> None:
    process_list = list(processes)
    if not process_list:
        return
    for process in process_list:
        _can_signal_group(process)
    deadline = time.monotonic() + grace_seconds
    for process in process_list:
        remaining = deadline - time.monotonic()
        if remaining > 0:
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=remaining)
    _poll_and_kill_surviving_groups(process_list, deadline, check_leader=True)
    if wait_after_kill:
        for process in process_list:
            process.wait()


def release_process_group(process: subprocess.Popen) -> None:
    """Call once the group's leader has been reaped: kill anything left in its group, then never
    signal it again. The leader's pid (the group id) can be reused by an unrelated process, and
    a later cancel or shutdown (e.g. during file placement) must not signal that."""
    if is_process_group_alive(process):
        signal_process_group(process, signal.SIGKILL)
    _mark_group_dead(process)


def terminate_process_group(process: subprocess.Popen, grace_seconds: float) -> None:
    signal_process_group(process, signal.SIGTERM)
    escalate_kill(process, grace_seconds, wait_after_kill=True)
