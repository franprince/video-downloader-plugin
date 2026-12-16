import os
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from bvd.procgroup import escalate_kill, signal_process_group, terminate_process_group


class SignalProcessGroupTest(unittest.TestCase):
    def test_skips_signaling_when_process_already_exited(self):
        proc = mock.Mock(pid=12345)
        proc.poll.return_value = 0
        with mock.patch("os.killpg") as killpg:
            signal_process_group(proc, signal.SIGTERM)
        killpg.assert_not_called()

    def test_signals_running_process_group(self):
        proc = mock.Mock(pid=12345)
        proc.poll.return_value = None
        with mock.patch("os.killpg") as killpg:
            signal_process_group(proc, signal.SIGTERM)
        killpg.assert_called_once_with(12345, signal.SIGTERM)

    def test_suppresses_process_lookup_error(self):
        proc = mock.Mock(pid=12345)
        proc.poll.return_value = None
        with mock.patch("os.killpg", side_effect=ProcessLookupError) as killpg:
            signal_process_group(proc, signal.SIGTERM)
        killpg.assert_called_once_with(12345, signal.SIGTERM)


class EscalateKillTest(unittest.TestCase):
    def test_returns_without_sigkill_when_process_exits_within_grace(self):
        proc = mock.Mock(pid=12345)
        proc.wait.return_value = 0
        with mock.patch("os.killpg") as killpg:
            escalate_kill(proc, 1.5, wait_after_kill=True)
        proc.wait.assert_called_once_with(timeout=1.5)
        killpg.assert_not_called()

    def test_sends_sigkill_on_timeout_without_waiting_by_default(self):
        proc = mock.Mock(pid=12345)
        proc.poll.return_value = None
        proc.wait.side_effect = subprocess.TimeoutExpired(cmd=["yt-dlp"], timeout=0.5)
        with mock.patch("os.killpg") as killpg:
            escalate_kill(proc, 0.5)
        proc.wait.assert_called_once_with(timeout=0.5)
        killpg.assert_called_once_with(12345, signal.SIGKILL)

    def test_sends_sigkill_and_waits_when_wait_after_kill_is_true(self):
        proc = mock.Mock(pid=12345)
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired(cmd=["yt-dlp"], timeout=0.5), -signal.SIGKILL]
        with mock.patch("os.killpg") as killpg:
            escalate_kill(proc, 0.5, wait_after_kill=True)
        self.assertEqual(proc.wait.call_args_list, [mock.call(timeout=0.5), mock.call()])
        killpg.assert_called_once_with(12345, signal.SIGKILL)

    def test_skips_sigkill_if_process_exited_before_escalation_signal(self):
        proc = mock.Mock(pid=12345)
        proc.poll.return_value = 0
        proc.wait.side_effect = [subprocess.TimeoutExpired(cmd=["yt-dlp"], timeout=0.5), 0]
        with mock.patch("os.killpg") as killpg:
            escalate_kill(proc, 0.5, wait_after_kill=True)
        killpg.assert_not_called()
        self.assertEqual(proc.wait.call_args_list, [mock.call(timeout=0.5), mock.call()])


class TerminateProcessGroupTest(unittest.TestCase):
    def test_sends_sigterm_and_returns_when_process_exits_gracefully(self):
        proc = mock.Mock(pid=12345)
        proc.poll.return_value = None
        proc.wait.return_value = 0
        with mock.patch("os.killpg") as killpg:
            terminate_process_group(proc, 1.0)
        killpg.assert_called_once_with(12345, signal.SIGTERM)
        proc.wait.assert_called_once_with(timeout=1.0)

    def test_escalates_from_sigterm_to_sigkill_and_reaps(self):
        proc = mock.Mock(pid=12345)
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired(cmd=["yt-dlp"], timeout=0.2), -signal.SIGKILL]
        with mock.patch("os.killpg") as killpg:
            terminate_process_group(proc, 0.2)
        self.assertEqual(
            killpg.call_args_list,
            [mock.call(12345, signal.SIGTERM), mock.call(12345, signal.SIGKILL)],
        )
        self.assertEqual(proc.wait.call_args_list, [mock.call(timeout=0.2), mock.call()])

    def test_already_exited_process_is_not_signaled(self):
        proc = mock.Mock(pid=12345)
        proc.poll.return_value = 0
        proc.wait.return_value = 0
        with mock.patch("os.killpg") as killpg:
            terminate_process_group(proc, 1.0)
        killpg.assert_not_called()
        proc.wait.assert_called_once_with(timeout=1.0)

    def test_real_subprocess_ignoring_sigterm_is_killed_after_grace(self):
        script = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('ready', flush=True)\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        try:
            self.assertEqual(proc.stdout.readline().strip(), "ready")
            started = time.monotonic()
            with mock.patch("os.killpg", wraps=os.killpg) as killpg:
                terminate_process_group(proc, 0.2)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.15)
            self.assertLess(elapsed, 2.0)
            self.assertEqual(proc.poll(), -signal.SIGKILL)
            self.assertEqual(
                [c.args for c in killpg.call_args_list],
                [(proc.pid, signal.SIGTERM), (proc.pid, signal.SIGKILL)],
            )
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            proc.communicate()


if __name__ == "__main__":
    unittest.main()
