import os
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from bvd.procgroup import (
    escalate_kill,
    escalate_kill_all,
    is_process_group_alive,
    release_process_group,
    signal_process_group,
    terminate_process_group,
    track_process_group,
)


def _wait_pid_dead(pid: int, timeout: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.01)
    return False


_LEADER_EXITS_CHILD_IGNORES_SIGTERM = (
    "import os, signal, subprocess, sys, time\n"
    "def on_sigterm(_signum, _frame):\n"
    "    os._exit(0)\n"
    "signal.signal(signal.SIGTERM, on_sigterm)\n"
    "subprocess.Popen([\n"
    "    sys.executable, '-c',\n"
    "    'import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(os.getpid(), flush=True); time.sleep(30)',\n"
    "])\n"
    "time.sleep(30)\n"
)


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

        def fake_killpg(pgid, sig):
            if sig == 0:
                raise ProcessLookupError

        with mock.patch("os.killpg", side_effect=fake_killpg) as killpg:
            terminate_process_group(proc, 1.0)
        self.assertEqual(
            killpg.call_args_list,
            [mock.call(12345, signal.SIGTERM), mock.call(12345, 0)],
        )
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

    def test_stops_signaling_after_process_lookup_error_prevents_pgid_reuse(self):
        proc = mock.Mock(pid=54321)
        proc.poll.return_value = None
        track_process_group(proc)
        with mock.patch("os.killpg", side_effect=ProcessLookupError) as killpg:
            self.assertFalse(is_process_group_alive(proc))
            self.assertFalse(is_process_group_alive(proc))
            signal_process_group(proc, signal.SIGKILL)
        killpg.assert_called_once_with(54321, 0)

    def test_terminate_process_group_kills_sigterm_ignoring_child_after_leader_exits(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", _LEADER_EXITS_CHILD_IGNORES_SIGTERM],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        child_pid = None
        try:
            child_pid = int(proc.stdout.readline().strip())
            started = time.monotonic()
            with mock.patch("os.killpg", wraps=os.killpg) as killpg:
                terminate_process_group(proc, 0.2)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.15)
            self.assertLess(elapsed, 2.0)
            self.assertEqual(proc.poll(), 0)
            self.assertTrue(_wait_pid_dead(child_pid), f"child {child_pid} survived terminate_process_group")
            signals_sent = [c.args[1] for c in killpg.call_args_list]
            self.assertIn(signal.SIGTERM, signals_sent)
            self.assertIn(0, signals_sent)
            self.assertIn(signal.SIGKILL, signals_sent)
        finally:
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            proc.communicate()

    def test_escalate_kill_kills_sigterm_ignoring_child_after_leader_exits(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", _LEADER_EXITS_CHILD_IGNORES_SIGTERM],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        child_pid = None
        try:
            child_pid = int(proc.stdout.readline().strip())
            signal_process_group(proc, signal.SIGTERM)
            started = time.monotonic()
            with mock.patch("os.killpg", wraps=os.killpg) as killpg:
                escalate_kill(proc, 0.2, wait_after_kill=True)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.15)
            self.assertLess(elapsed, 2.0)
            self.assertEqual(proc.poll(), 0)
            self.assertTrue(_wait_pid_dead(child_pid), f"child {child_pid} survived escalate_kill")
            signals_sent = [c.args[1] for c in killpg.call_args_list]
            self.assertIn(0, signals_sent)
            self.assertIn(signal.SIGKILL, signals_sent)
        finally:
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            proc.communicate()


class EscalateKillAllTest(unittest.TestCase):
    def test_empty_processes_returns_without_sleeping_or_signaling(self):
        with mock.patch("time.sleep") as sleep, mock.patch("os.killpg") as killpg:
            escalate_kill_all([], 1.0, wait_after_kill=True)
        sleep.assert_not_called()
        killpg.assert_not_called()

    def test_zero_grace_kills_live_groups_immediately_without_sleeping(self):
        proc1 = mock.Mock(pid=11111)
        proc1.poll.return_value = None
        proc2 = mock.Mock(pid=22222)
        proc2.poll.return_value = 0
        with mock.patch("time.sleep") as sleep, mock.patch("os.killpg") as killpg:
            escalate_kill_all([proc1, proc2], 0, wait_after_kill=False)
        sleep.assert_not_called()
        proc1.wait.assert_not_called()
        proc2.wait.assert_not_called()
        killpg.assert_called_once_with(11111, signal.SIGKILL)

    def test_wait_after_kill_controls_process_reaping(self):
        proc1 = mock.Mock(pid=11111)
        proc1.poll.return_value = None
        proc2 = mock.Mock(pid=22222)
        proc2.poll.return_value = None
        with mock.patch("os.killpg") as killpg:
            escalate_kill_all((p for p in (proc1, proc2)), 0, wait_after_kill=True)
        self.assertEqual(
            killpg.call_args_list,
            [mock.call(11111, signal.SIGKILL), mock.call(22222, signal.SIGKILL)],
        )
        proc1.wait.assert_called_once_with()
        proc2.wait.assert_called_once_with()

    def test_escalates_multiple_sigterm_ignoring_processes_with_shared_deadline(self):
        script = (
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('ready', flush=True)\n"
            "time.sleep(30)\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
            )
            for _ in range(2)
        ]
        try:
            for proc in procs:
                self.assertEqual(proc.stdout.readline().strip(), "ready")
                signal_process_group(proc, signal.SIGTERM)
            started = time.monotonic()
            escalate_kill_all(procs, 0.25, wait_after_kill=True)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.2)
            self.assertLess(elapsed, 0.45, f"expected shared parallel deadline, took {elapsed:.3f}s")
            for proc in procs:
                self.assertEqual(proc.poll(), -signal.SIGKILL)
        finally:
            for proc in procs:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
                proc.communicate()

    def test_kills_surviving_children_after_leaders_exit_in_parallel(self):
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", _LEADER_EXITS_CHILD_IGNORES_SIGTERM],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
            )
            for _ in range(2)
        ]
        child_pids: list[int] = []
        try:
            for proc in procs:
                child_pids.append(int(proc.stdout.readline().strip()))
                signal_process_group(proc, signal.SIGTERM)
            started = time.monotonic()
            with mock.patch("os.killpg", wraps=os.killpg) as killpg:
                escalate_kill_all(procs, 0.25, wait_after_kill=True)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.2)
            self.assertLess(elapsed, 0.45, f"expected shared parallel deadline, took {elapsed:.3f}s")
            for proc in procs:
                self.assertEqual(proc.poll(), 0)
            for child_pid in child_pids:
                self.assertTrue(_wait_pid_dead(child_pid), f"child {child_pid} survived escalate_kill_all")
            sigkills = {c.args[0] for c in killpg.call_args_list if c.args[1] == signal.SIGKILL}
            self.assertEqual(sigkills, {p.pid for p in procs})
        finally:
            for child_pid in child_pids:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            for proc in procs:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
                proc.communicate()


if __name__ == "__main__":
    unittest.main()


class ReleaseProcessGroupTest(unittest.TestCase):
    def test_a_released_group_is_never_signalled_again(self):
        # The leader's pid can be reused once it is reaped; a later cancel must not signal it.
        proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        track_process_group(proc)
        proc.wait()
        release_process_group(proc)
        with mock.patch("os.killpg") as killpg:
            signal_process_group(proc, signal.SIGTERM)
            self.assertFalse(is_process_group_alive(proc))
        killpg.assert_not_called()

    def test_release_kills_what_is_left_of_the_group(self):
        script = (
            "import subprocess, sys\n"
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "print(c.pid, flush=True)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", script], start_new_session=True, stdout=subprocess.PIPE, text=True)
        track_process_group(proc)
        child_pid = int(proc.stdout.readline())
        proc.wait()
        proc.stdout.close()
        release_process_group(proc)
        self.assertTrue(_wait_pid_dead(child_pid, 3.0))
