"""processes.py: spawn, observe and stop a command's process group."""
import os
import tempfile
import time
import unittest
from pathlib import Path

import processes


class ProcessesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.log = Path(self.dir) / "logs" / "job.log"

    def tearDown(self):
        self.tmp.cleanup()

    def test_log_path_slugs_names(self):
        self.assertEqual(processes.log_path("my conn", "feat/x", "e2e").name, "my-conn-feat-x-e2e.log")
        self.assertEqual(processes.log_path("c", "b").name, "c-b.log")

    def test_spawn_logs_echo_output_and_env_then_wait_returns_code(self):
        with processes.open_log(self.log) as log:
            proc = processes.spawn('echo "hi $GREETING"; exit 3', self.dir, log,
                                   env={"GREETING": "there"}, echo="greet")
        self.assertEqual(processes.wait(proc), 3)
        self.assertEqual(self.log.read_text(), "$ greet\nhi there\n")
        self.assertNotIn(proc.pid, processes._children)

    def test_group_alive_reports_exit_code_of_own_child(self):
        with processes.open_log(self.log) as log:
            proc = processes.spawn("exit 7", self.dir, log)
        deadline = time.monotonic() + 5
        while processes.group_alive(proc.pid, proc.pid)[0] and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(processes.group_alive(proc.pid, proc.pid), (False, 7))
        self.assertEqual(processes.exited(7), "exited (7)")
        self.assertEqual(processes.exited(None), "exited")

    def test_kill_group_takes_grandchildren(self):
        # The shell backgrounds a sleep (a grandchild) and waits on it: stop
        # must take the whole group, not just the shell.
        with processes.open_log(self.log) as log:
            proc = processes.spawn("sleep 60 & echo $! > child.pid; wait", self.dir, log)
        pid_file = Path(self.dir) / "child.pid"
        deadline = time.monotonic() + 5
        while not pid_file.exists() or not pid_file.read_text().strip():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        grandchild = int(pid_file.read_text())
        processes.kill_group(proc.pid, proc.pid, grace=5)
        self.assertFalse(processes.group_alive(proc.pid, proc.pid)[0])
        with self.assertRaises(ProcessLookupError):
            os.kill(grandchild, 0)
        self.assertNotIn(proc.pid, processes._children)

    def test_kill_group_escalates_to_sigkill(self):
        with processes.open_log(self.log) as log:
            proc = processes.spawn("trap '' TERM; echo ready; while :; do sleep 0.1; done",
                                   self.dir, log)
        deadline = time.monotonic() + 5
        while "ready" not in self.log.read_text():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        started = time.monotonic()
        processes.kill_group(proc.pid, proc.pid, grace=0.5)
        self.assertFalse(processes.group_alive(proc.pid, proc.pid)[0])
        self.assertLess(time.monotonic() - started, 3)

    def test_tails(self):
        self.log.parent.mkdir(parents=True)
        self.log.write_text("a\nb\nc\n")
        self.assertEqual(processes.file_tail(self.log, 2), "b\nc")
        self.assertEqual(processes.log_tail(self.log, 2), "b\nc\n")
        self.assertEqual(processes.log_tail(None), "(no log)")
        self.assertEqual(processes.file_tail(Path(self.dir) / "missing"), "")


if __name__ == "__main__":
    unittest.main()
