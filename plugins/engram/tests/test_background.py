"""engram's background workers (core/background.py): which run now, `engram idle`, and the
PreToolUse notice before a timed run while one does."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from _harness import ROOT, temp_data_dir

import index_edit
import prefer_memory

from core import background, singleflight
from core.config import get_config


def _dead_pid() -> int:
    """A pid that has exited (a finished child)."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _detached_sleeper(case: unittest.TestCase, seconds: float) -> int:
    """The pid of a process that sleeps ``seconds`` in a session of its own, as a worker does: its
    parent exits at once, so init reaps it when it ends, where a child of the test would linger as a
    zombie that still answers ``kill(pid, 0)``. Killed at cleanup."""
    # Its streams go nowhere, as a worker's do, so the parent's pipe closes as the parent exits.
    code = (
        "import subprocess, sys; d = subprocess.DEVNULL; "
        f"print(subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({seconds})'], "
        "start_new_session=True, stdin=d, stdout=d, stderr=d).pid)"
    )
    pid = int(subprocess.run([sys.executable, "-c", code], text=True, capture_output=True, check=True).stdout)

    def _kill() -> None:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass

    case.addCleanup(_kill)
    return pid


class RunningTests(unittest.TestCase):
    def setUp(self):
        self.data_dir = Path(temp_data_dir(self).name)

    def _hold(self, worker: str) -> None:
        lock = background.lock_path(self.data_dir, worker)
        self.assertTrue(singleflight.acquire(lock))
        self.addCleanup(singleflight.release, lock)

    def test_none_runs_in_an_empty_data_dir(self):
        self.assertEqual(background.running(self.data_dir), [])

    def test_a_held_lock_is_its_worker_running_with_its_pid_and_time(self):
        self._hold("capture")
        self._hold("index-edit")
        lock = background.lock_path(self.data_dir, "capture")
        os.utime(lock, (time.time() - 40, time.time() - 40))
        found = background.running(self.data_dir)
        self.assertEqual(
            [(each.worker, each.pid) for each in found], [("index-edit", os.getpid()), ("capture", os.getpid())]
        )
        self.assertAlmostEqual(found[1].seconds, 40, delta=2)

    def test_a_dead_holders_lock_is_no_worker_running(self):
        background.lock_path(self.data_dir, "index").write_text(str(_dead_pid()))
        self.assertEqual(background.running(self.data_dir), [])

    def test_describe_names_each_worker_its_pid_and_seconds(self):
        found = [background.Running("index-edit", 4242, 39.6), background.Running("capture", 4300, 2.2)]
        self.assertEqual(background.describe(found), "index-edit (pid 4242, 40 s), capture (pid 4300, 2 s)")

    def test_each_worker_keeps_the_lock_file_it_always_held(self):
        # A worker of the release before still holds these names, so they must not change.
        self.assertEqual(
            {worker: background.lock_path(self.data_dir, worker).name for worker in background.WORKERS},
            {
                "index-edit": ".index-edit.lock",
                "index": ".index.lock",
                "capture": ".capture.lock",
                "consolidate": ".consolidate.lock",
            },
        )

    def test_the_edit_reindex_drain_holds_its_workers_lock(self):
        _dirty, lock = index_edit._paths(get_config().data_dir)
        self.assertEqual(lock, background.lock_path(self.data_dir, "index-edit"))

    @unittest.skipUnless(hasattr(os, "nice"), "no scheduling priority on this platform")
    def test_a_worker_lowers_itself_to_the_lowest_priority(self):
        # In a child, so the test runner keeps its own priority.
        code = "from core import background; import os; background.lower_priority(); background.lower_priority(); print(os.nice(0))"
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, text=True, capture_output=True, check=True)
        self.assertEqual(out.stdout.strip(), "19")


class IdleCommandTests(unittest.TestCase):
    """`engram idle`, run as the CLI is."""

    def setUp(self):
        self.data_dir = Path(temp_data_dir(self).name)

    def _idle(self, *flags: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "bin" / "engram"), "idle", *flags],
            text=True,
            capture_output=True,
            env={**os.environ, "ENGRAM_DATA_DIR": str(self.data_dir)},
            timeout=60,
        )

    def _held_by(self, worker: str, seconds: float) -> int:
        """The pid of a live process holding ``worker``'s lock, ending after ``seconds``."""
        pid = _detached_sleeper(self, seconds)
        background.lock_path(self.data_dir, worker).write_text(str(pid))
        return pid

    def test_with_no_worker_running_it_says_idle_and_exits_0(self):
        result = self._idle()
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "idle"))

    def test_with_a_worker_running_it_names_it_and_exits_1(self):
        pid = self._held_by("index", 30)
        result = self._idle()
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stdout.strip(), rf"^busy: index \(pid {pid}, \d+ s\)$")

    def test_waiting_past_its_timeout_it_says_whom_it_waited_on_and_exits_1(self):
        pid = self._held_by("capture", 30)
        started = time.monotonic()
        result = self._idle("--wait", "--timeout", "1.5")
        self.assertGreaterEqual(time.monotonic() - started, 1.5)
        self.assertEqual(result.returncode, 1)
        lines = result.stdout.strip().splitlines()
        self.assertRegex(lines[0], rf"^waiting on: capture \(pid {pid}, \d+ s\)$")
        self.assertRegex(lines[1], rf"^busy after 1.5 s: capture \(pid {pid}, \d+ s\)$")

    def test_waiting_it_says_idle_and_exits_0_once_the_worker_ends(self):
        self._held_by("index-edit", 1.5)
        result = self._idle("--wait", "--timeout", "30")
        self.assertEqual(result.returncode, 0)
        lines = result.stdout.strip().splitlines()
        self.assertTrue(lines[0].startswith("waiting on: index-edit"))
        self.assertEqual(lines[-1], "idle")


class TimedRunTests(unittest.TestCase):
    """Which Bash commands count as a timed run, lexically."""

    def test_test_runners_benchmarks_and_test_scripts_are_timed_runs(self):
        for command in (
            "uv run pytest tests/test_x.py -q",
            "npx vitest related --run src/a.ts",
            "npx playwright test e2e/alerts.spec.ts",
            "npm run test:e2e",
            "pnpm test",
            "python3 -m unittest discover -s tests",
            "go test ./...",
            "cargo bench",
            "cd pkg && just test",
            "make test",
            "hyperfine 'ls'",
        ):
            with self.subTest(command=command):
                self.assertIsNotNone(prefer_memory._BASH_TIMED_RUN.search(command))

    def test_other_commands_and_a_runners_config_file_are_not(self):
        for command in (
            "ls -la",
            "git status",
            "cat pytest.ini",
            "vim jest.config.js",
            "grep -n test notes.md",
            "npm ci",
        ):
            with self.subTest(command=command):
                self.assertIsNone(prefer_memory._BASH_TIMED_RUN.search(command))


class BackgroundNoticeTests(unittest.TestCase):
    """Subprocess tests of bin/prefer_memory.py's notice before a timed run."""

    def setUp(self):
        self.data_dir = Path(temp_data_dir(self).name)
        self.sess = f"test-busy-{os.getpid()}-{time.monotonic_ns()}"

    def tearDown(self):
        for marker in Path(tempfile.gettempdir()).glob(f"engram-busy-*-{self.sess}.seen"):
            marker.unlink(missing_ok=True)

    def _bash(self, command: str) -> str:
        r = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "prefer_memory.py")],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "session_id": self.sess}),
            text=True,
            capture_output=True,
            env={**os.environ, "ENGRAM_ENFORCE": "advisory", "ENGRAM_DATA_DIR": str(self.data_dir)},
        )
        self.assertEqual(r.returncode, 0)
        return r.stdout.strip()

    def _hold(self, worker: str, pid: int | None = None) -> None:
        lock = background.lock_path(self.data_dir, worker)
        if pid is None:
            self.assertTrue(singleflight.acquire(lock))
            self.addCleanup(singleflight.release, lock)
        else:
            lock.write_text(str(pid))
            self.addCleanup(lock.unlink, missing_ok=True)

    def _context(self, out: str) -> str:
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def test_a_timed_run_while_a_worker_runs_is_told_once_how_to_wait(self):
        self._hold("index-edit")
        context = self._context(self._bash("uv run pytest tests -q"))
        self.assertIn(f"index-edit (pid {os.getpid()},", context)
        self.assertIn(f"{ROOT / 'bin' / 'engram'} idle --wait", context)
        self.assertEqual(self._bash("npm run test:e2e"), "", "once per worker process a session")

    def test_another_worker_process_is_noted_again(self):
        self._hold("index-edit")
        self._bash("just test")
        sleeper = _detached_sleeper(self, 30)
        self._hold("capture", sleeper)
        context = self._context(self._bash("just test"))
        self.assertIn(f"capture (pid {sleeper},", context)
        self.assertIn("index-edit", context, "naming every worker running then")

    def test_a_command_that_is_no_timed_run_is_silent_while_a_worker_runs(self):
        self._hold("index")
        self.assertEqual(self._bash("ls -la && git status"), "")

    def test_a_timed_run_with_no_worker_running_is_silent(self):
        self.assertEqual(self._bash("uv run pytest"), "")

    def test_an_unreadable_lock_is_no_worker_and_the_hook_still_exits_0(self):
        background.lock_path(self.data_dir, "index").write_text("not a pid")
        self.assertEqual(self._bash("uv run pytest"), "")


if __name__ == "__main__":
    unittest.main()
