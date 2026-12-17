"""Shared process-group termination helpers for yt-dlp subprocesses."""

import contextlib
import os
import signal
import subprocess


def signal_process_group(process: subprocess.Popen, sig: int) -> None:
    if process.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, sig)


def escalate_kill(process: subprocess.Popen, grace_seconds: float, *, wait_after_kill: bool = False) -> None:
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        signal_process_group(process, signal.SIGKILL)
        if wait_after_kill:
            process.wait()


def terminate_process_group(process: subprocess.Popen, grace_seconds: float) -> None:
    signal_process_group(process, signal.SIGTERM)
    escalate_kill(process, grace_seconds, wait_after_kill=True)
