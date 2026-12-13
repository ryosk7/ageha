"""agentkit/admission.py: cross-process adaptive admission control (roadmap models/S3)."""

import fcntl
import json
import multiprocessing
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
from agentkit import admission, modelfacts, tunables  # noqa: E402


# ---------------------------------------------------------------- helpers

def _g1_worker(facts_dir: str, scope: str, inside, max_inside, entered, lock, both_in, release_one) -> None:
    os.environ["AGEHA_FACTS_DIR"] = facts_dir
    with admission.slot(scope, 2, 10.0):
        with lock:
            inside.value += 1
            entered.value += 1
            max_inside.value = max(max_inside.value, inside.value)
            if inside.value == 2:
                both_in.set()
            order = entered.value
        if order <= 2:
            both_in.wait(timeout=10.0)
            release_one.wait(timeout=10.0)
        with lock:
            inside.value -= 1


def _wait_file(path: Path, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            if text:
                return text
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {path}")


def _pid_gone(pid: int, timeout: float = 5.0) -> None:
    """Wait until `pid` has really exited: by the time a process is a zombie (or has been reaped) the kernel has
    closed all of its descriptors, so any slot it was holding is released. A done-file written just before exit
    is not enough evidence, because the process may still be scheduled out and still own the descriptor."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        try:
            state = Path(f"/proc/{pid}/stat").read_text(encoding="ascii").rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            # The entry vanished or the read came back torn: poll again.
            time.sleep(0.01)
            continue
        if state == "Z":
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for pid {pid} to exit")


def _spawn_py(code: str, env_extra: dict[str, str] | None = None) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(ROOT), **(env_extra or {})}
    return subprocess.Popen(
        [sys.executable, "-c", code],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def _try_lock_from_subprocess(lock_path: Path) -> bool:
    code = (
        "import fcntl, sys\n"
        "with open(sys.argv[1], 'ab') as f:\n"
        "  try:\n"
        "    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "  except BlockingIOError:\n"
        "    sys.exit(2)\n"
        "  fcntl.flock(f, fcntl.LOCK_UN)\n"
    )
    r = subprocess.run([sys.executable, "-c", code, str(lock_path)], timeout=5.0)
    return r.returncode == 0


def _wait_code(ready_f: Path, stop_f: Path, done_f: Path | None = None) -> str:
    """A child program: writes a ready file, waits for a stop file, and (before exiting) a done file."""
    code = (
        "import time\n"
        "from pathlib import Path\n"
        f"Path({str(ready_f)!r}).write_text('1')\n"
        f"while not Path({str(stop_f)!r}).exists():\n"
        "    time.sleep(0.02)\n"
    )
    if done_f is not None:
        code += f"Path({str(done_f)!r}).write_text('1')\n"
    return code


def _spawner_child_code(grand_ready_f: Path, done_f: Path, grand_code: str, grand_pid_f: Path) -> str:
    """A child program: spawns a grandchild that inherits the hold descriptor, records the grandchild's pid,
    waits for the grandchild's ready file, then exits so the grandchild is the only remaining holder."""
    return (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "fd = int(sys.argv[1])\n"
        f"grand_code = {grand_code!r}\n"
        "p = subprocess.Popen([sys.executable, '-c', grand_code, str(fd)], start_new_session=True, pass_fds=(fd,))\n"
        f"Path({str(grand_pid_f)!r}).write_text(str(p.pid))\n"
        f"while not Path({str(grand_ready_f)!r}).exists():\n"
        "    time.sleep(0.02)\n"
        f"Path({str(done_f)!r}).write_text('1')\n"
    )


def _taker_code(scope: str, child_code: str, ready_f: Path, *, use_kwargs: bool = True,
                wait_child_exit: bool = False, after_block: list[str] | None = None,
                child_pid_f: Path | None = None) -> str:
    """A taker process: takes the slot, starts the child the way the runtimes do, and writes a ready file.
    If `child_pid_f` is given, the direct child's pid is written there so the test can wait for its real exit."""
    kwargs = ", **admission.child_kwargs(g)" if use_kwargs else ""
    lines = [
        "import subprocess, sys, time",
        "from pathlib import Path",
        "from agentkit import admission",
        f"child_code = {child_code!r}",
        f"with admission.slot({scope!r}, 1, 5.0) as g:",
        f"    p = subprocess.Popen([sys.executable, '-c', child_code, str(g.hold_fd)], start_new_session=True{kwargs})",
    ]
    if child_pid_f is not None:
        lines.append(f"    Path({str(child_pid_f)!r}).write_text(str(p.pid))")
    lines.append(f"    Path({str(ready_f)!r}).write_text('1')")
    if wait_child_exit:
        lines.append("    p.wait(timeout=5.0)")  # the child process has ended; its descriptor is closed
    lines += after_block if after_block is not None else ["    while True:", "        time.sleep(1.0)"]
    return "\n".join(lines) + "\n"


class _FakeClock:
    """Minimal fake `admission.time` providing only `monotonic` and `sleep` (What to build 1)."""

    def __init__(self, start: float = 100.0, on_sleep=None):
        self.now = start
        self.on_sleep = on_sleep
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        if self.on_sleep is not None:
            self.on_sleep(self, dt)
        else:
            self.now += dt


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)

    def _dir(self) -> Path:
        return Path(self.tmp.name) / "admission"

    def _holds(self, scope: str) -> list[Path]:
        d = self._dir()
        return list(d.glob(f"{admission._digest(scope)}.hold.*")) if d.is_dir() else []

    def _state(self, scope: str) -> Path:
        return self._dir() / f"{admission._digest(scope)}.json"

    def _lock(self, scope: str) -> Path:
        return self._dir() / f"{admission._digest(scope)}.lock"

    def _audit(self, scope: str) -> Path:
        return self._dir() / f"{admission._digest(scope)}.jsonl"

    def _audit_lines(self, scope: str) -> list[dict]:
        p = self._audit(scope)
        if not p.is_file():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line]

    def _start_lock_holder(self, scope: str):
        lock_path = self._lock(scope)
        tag = f"lh-{time.monotonic_ns()}"
        locked_f = Path(self.tmp.name) / f"{tag}.locked"
        release_f = Path(self.tmp.name) / f"{tag}.release"
        released_f = Path(self.tmp.name) / f"{tag}.released"
        code = f"""
import fcntl, time
from pathlib import Path
lp = Path({str(lock_path)!r})
lp.parent.mkdir(parents=True, exist_ok=True)
with open(lp, "ab") as f:
    fcntl.flock(f, fcntl.LOCK_EX)
    Path({str(locked_f)!r}).write_text("1")
    while not Path({str(release_f)!r}).exists():
        time.sleep(0.01)
    fcntl.flock(f, fcntl.LOCK_UN)
Path({str(released_f)!r}).write_text("1")
"""
        proc = _spawn_py(code)

        def cleanup():
            release_f.write_text("1")
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
            if proc.stderr:
                proc.stderr.close()

        self.addCleanup(cleanup)
        _wait_file(locked_f)
        return proc, release_f, released_f

    # ---------------------------------------------------------------- G1

    def test_g1_three_processes_limit_two(self):
        ctx = multiprocessing.get_context("spawn")
        scope = "test:g1"
        inside, max_inside, entered = ctx.Value("i", 0), ctx.Value("i", 0), ctx.Value("i", 0)
        lock, both_in, release_one = ctx.Lock(), ctx.Event(), ctx.Event()
        procs = [
            ctx.Process(
                target=_g1_worker,
                args=(self.tmp.name, scope, inside, max_inside, entered, lock, both_in, release_one),
            )
            for _ in range(3)
        ]
        for p in procs:
            p.start()
        try:
            self.assertTrue(both_in.wait(timeout=10.0))
            time.sleep(0.1)
            self.assertEqual((max_inside.value, entered.value), (2, 2))
            release_one.set()
            for p in procs:
                p.join(timeout=10.0)
                self.assertEqual(p.exitcode, 0)
        finally:
            release_one.set()
            for p in procs:
                if p.is_alive():
                    p.kill()
                    p.join(timeout=5.0)
        self.assertEqual((max_inside.value, entered.value), (2, 3))
        self.assertEqual(self._holds(scope), [])

    # ---------------------------------------------------------------- G2

    def test_g2_sigkill_holder_frees_slot_immediately(self):
        scope = "test:g2"
        ready_f = Path(self.tmp.name) / "g2.ready"
        code = f"""
import time
from pathlib import Path
from agentkit import admission
with admission.slot({scope!r}, 1, 5.0):
    Path({str(ready_f)!r}).write_text("1")
    while True:
        time.sleep(1.0)
"""
        proc = _spawn_py(code, {"AGEHA_FACTS_DIR": self.tmp.name})
        try:
            _wait_file(ready_f)
            self.assertEqual(len(self._holds(scope)), 1)
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5.0)
            self.assertEqual(len(self._holds(scope)), 1)  # dead hold file still present

            t0 = time.monotonic()
            with admission.slot(scope, 1, 0.0) as g:
                elapsed = time.monotonic() - t0
                self.assertEqual(g, admission.Grant(others=0, limit=1))
            self.assertLess(elapsed, 0.2)
            self.assertEqual(self._holds(scope), [])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
            if proc.stderr:
                proc.stderr.close()

    # ---------------------------------------------------------------- G3

    def test_g3_two_threads_same_process_limit_two(self):
        scope = "test:g3"
        t1_in, t2_in, release = threading.Event(), threading.Event(), threading.Event()
        grants: dict[str, admission.Grant] = {}
        errors: list[BaseException] = []

        def worker(name: str, wait_for: threading.Event | None, signal_in: threading.Event):
            try:
                if wait_for is not None:
                    self.assertTrue(wait_for.wait(timeout=5.0))
                with admission.slot(scope, 2, 5.0) as g:
                    grants[name] = g
                    signal_in.set()
                    self.assertTrue(release.wait(timeout=5.0))
            except BaseException as e:
                errors.append(e)

        t1 = threading.Thread(target=worker, args=("t1", None, t1_in))
        t2 = threading.Thread(target=worker, args=("t2", t1_in, t2_in))
        t1.start()
        t2.start()
        try:
            self.assertTrue(t2_in.wait(timeout=5.0))
            self.assertEqual(grants["t1"], admission.Grant(others=0, limit=2))
            self.assertEqual(grants["t2"], admission.Grant(others=1, limit=2))
            with self.assertRaises(admission.Timeout):
                with admission.slot(scope, 2, 0.0):
                    pass
        finally:
            release.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertEqual(errors, [])

    # ---------------------------------------------------------------- G4, G6, G7

    def test_g4_g6_g7_timeout_exception_and_scope_independence(self):
        scope_a, scope_b = "test:g4-a", "test:g4-b"
        with admission.slot(scope_a, 1, 1.0):
            # G7: independent scope is unaffected.
            with admission.slot(scope_b, 1, 0.0) as gb:
                self.assertEqual(gb, admission.Grant(others=0, limit=1))

            # G4: full scope times out with message details and leaves no hold file of its own.
            before = set(self._holds(scope_a))
            with self.assertRaises(admission.Timeout) as ctx:
                with admission.slot(scope_a, 1, 0.08):
                    pass
            msg = str(ctx.exception)
            self.assertIn(scope_a, msg)
            self.assertIn("limit=1", msg)
            self.assertIn("holders=1", msg)
            self.assertEqual(set(self._holds(scope_a)), before)
        self.assertEqual(self._holds(scope_a), [])

        # G6: exception inside block releases slot and re-raises unchanged.
        with self.assertRaisesRegex(RuntimeError, "^boom$"):
            with admission.slot(scope_a, 1, 1.0):
                raise RuntimeError("boom")
        self.assertEqual(self._holds(scope_a), [])
        with admission.slot(scope_a, 1, 0.0) as ga:
            self.assertEqual(ga, admission.Grant(others=0, limit=1))

    # ---------------------------------------------------------------- G5, G8, G10, G11

    def test_g5_report_decrease_growth_cap_and_audit(self):
        scope = "test:g5"
        with admission.slot(scope, 4, 1.0):
            pass

        self.assertEqual(admission.report(scope, True, False), 2)
        lines = self._audit_lines(scope)
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["scope"], lines[0]["old"], lines[0]["new"]), (scope, 4, 2))
        self.assertIn("time", lines[0])
        self.assertIn("reason", lines[0])

        self.assertEqual(admission.report(scope, True, False), 1)
        self.assertEqual(admission.report(scope, True, False), 1)  # stays 1, no audit line
        self.assertEqual(len(self._audit_lines(scope)), 2)

        for _ in range(4):
            self.assertEqual(admission.report(scope, False, True), 1)
        self.assertEqual(len(self._audit_lines(scope)), 2)
        self.assertEqual(admission.report(scope, False, True), 2)
        self.assertEqual((self._audit_lines(scope)[-1]["old"], self._audit_lines(scope)[-1]["new"]), (1, 2))

        for _ in range(9):
            self.assertEqual(admission.report(scope, False, True), 2)
        self.assertEqual(admission.report(scope, False, True), 3)
        self.assertEqual(len(self._audit_lines(scope)), 4)

        scope_max = "test:g5-max"
        with admission.slot(scope_max, 16, 1.0):
            pass
        for _ in range(5 * 16 + 5):
            self.assertEqual(admission.report(scope_max, False, True), 16)
        self.assertEqual(self._audit_lines(scope_max), [])

    def test_g8_g10_g11_status_clamping_and_report_edge_cases(self):
        # G8 & G11: empty status; report on unknown scope returns None and creates no files.
        self.assertEqual(admission.status(), [])
        self.assertIsNone(admission.report("test:missing", True, False))
        self.assertIsNone(admission.report("test:missing", False, True))
        self.assertFalse(self._dir().exists())

        # G10: start_limit clamped to 1..admission_max before first write, then ignored.
        with admission.slot("test:hi", 17, 1.0) as g:
            self.assertEqual(g.limit, 16)
        self.assertEqual(json.loads(self._state("test:hi").read_text())["limit"], 16)
        with admission.slot("test:lo", 0, 1.0) as g:
            self.assertEqual(g.limit, 1)
        self.assertEqual(json.loads(self._state("test:lo").read_text())["limit"], 1)
        with admission.slot("test:lo", 10, 1.0) as g:
            self.assertEqual(g.limit, 1)

        # G11: report(scope, True, True) ignores ok and resets successes.
        with admission.slot("test:both", 4, 1.0):
            pass
        admission.report("test:both", False, True)
        self.assertEqual(admission.report("test:both", True, True), 2)
        for _ in range(9):
            self.assertEqual(admission.report("test:both", False, True), 2)
        self.assertEqual(admission.report("test:both", False, True), 3)

        # G8: status reports each scope's limit, live holders, and last_change.
        with admission.slot("test:hi", 1, 1.0):
            st = {r["scope"]: r for r in admission.status()}
            self.assertEqual(st["test:hi"], {"scope": "test:hi", "limit": 16, "holders": 1, "last_change": None})
            self.assertEqual(st["test:lo"], {"scope": "test:lo", "limit": 1, "holders": 0, "last_change": None})
            self.assertEqual(st["test:both"]["limit"], 3)
            self.assertEqual(st["test:both"]["holders"], 0)
            self.assertEqual(st["test:both"]["last_change"]["new"], 3)

    # ---------------------------------------------------------------- G12, G13

    def test_g12_state_lock_busy_times_out_for_slot_and_report(self):
        scope = "test:g12"
        with admission.slot(scope, 4, 1.0):
            pass
        _, release_f, _ = self._start_lock_holder(scope)

        timeout_s = 0.15
        t0 = time.monotonic()
        with self.assertRaises(admission.Timeout) as ctx:
            with admission.slot(scope, 1, timeout_s):
                pass
        elapsed = time.monotonic() - t0
        self.assertLessEqual(elapsed, timeout_s + modelfacts.FACTS_LOCK_RETRY_S + 0.15)
        msg = str(ctx.exception)
        self.assertIn(scope, msg)
        self.assertIn("busy", msg)
        self.assertIn("unknown", msg)
        self.assertEqual(self._holds(scope), [])

        with mock.patch.object(modelfacts, "FACTS_LOCK_WAIT_S", 0.08):
            with self.assertRaises(admission.Timeout) as rctx:
                admission.report(scope, True, False)
        release_f.write_text("1")
        self.assertIn(scope, str(rctx.exception))
        self.assertEqual(json.loads(self._state(scope).read_text())["limit"], 4)

    def test_g13_crash_between_state_write_and_audit_still_works(self):
        scope = "test:g13"
        with admission.slot(scope, 4, 1.0):
            pass
        with mock.patch.object(admission, "_append_audit", side_effect=RuntimeError("killed")):
            with self.assertRaises(RuntimeError):
                admission.report(scope, True, False)

        self.assertEqual(json.loads(self._state(scope).read_text())["limit"], 2)
        self.assertEqual(self._audit_lines(scope), [])
        with admission.slot(scope, 10, 1.0) as g:
            self.assertEqual(g.limit, 2)
        self.assertEqual({r["scope"]: r for r in admission.status()}[scope]["limit"], 2)
        self.assertEqual(admission.report(scope, True, False), 1)
        self.assertEqual(len(self._audit_lines(scope)), 1)

    # ---------------------------------------------------------------- G14

    def test_g14_fork_child_with_mp_fork_does_not_hold_parent_slot(self):
        scope = "test:g14-mp"
        child_pid_f = Path(self.tmp.name) / "g14.cpid"
        stop_child_f = Path(self.tmp.name) / "g14.stop"
        code = f"""
import multiprocessing, os, time
from pathlib import Path
from agentkit import admission

def keep_running(pid_file, stop_file):
    Path(pid_file).write_text(str(os.getpid()))
    while not Path(stop_file).exists():
        time.sleep(0.02)

with admission.slot({scope!r}, 1, 5.0):
    ctx = multiprocessing.get_context("fork")
    child = ctx.Process(target=keep_running, args=({str(child_pid_f)!r}, {str(stop_child_f)!r}))
    child.start()
    while True:
        time.sleep(1.0)
"""
        proc = _spawn_py(code, {"AGEHA_FACTS_DIR": self.tmp.name})
        child_pid: int | None = None
        try:
            child_pid = int(_wait_file(child_pid_f).strip())
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5.0)
            os.kill(child_pid, 0)  # child is still running

            # Next caller gets the slot immediately without waiting for the child.
            with admission.slot(scope, 1, 0.0) as g:
                self.assertEqual(g, admission.Grant(others=0, limit=1))
        finally:
            stop_child_f.write_text("1")
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
            if proc.stderr:
                proc.stderr.close()
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_g14_child_leaving_inherited_block_leaves_parent_hold_intact(self):
        scope = "test:g14-exit"
        child_done_f = Path(self.tmp.name) / "g14e.done"
        stop_parent_f = Path(self.tmp.name) / "g14e.stop"
        code = f"""
import os, time
from pathlib import Path
from agentkit import admission

pid = -1
with admission.slot({scope!r}, 1, 5.0):
    pid = os.fork()
    if pid != 0:
        os.waitpid(pid, 0)
        Path({str(child_done_f)!r}).write_text("1")
        while not Path({str(stop_parent_f)!r}).exists():
            time.sleep(0.02)
if pid == 0:
    os._exit(0)
"""
        proc = _spawn_py(code, {"AGEHA_FACTS_DIR": self.tmp.name})
        try:
            _wait_file(child_done_f)
            # Child has exited the inherited `with admission.slot(...)` block, while parent is still inside.
            self.assertEqual(len(self._holds(scope)), 1)
            with self.assertRaises(admission.Timeout):
                with admission.slot(scope, 1, 0.0):
                    pass
        finally:
            stop_parent_f.write_text("1")
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
            if proc.stderr:
                proc.stderr.close()
        self.assertEqual(self._holds(scope), [])

    # ---------------------------------------------------------------- G15

    def test_g15_lowering_admission_max_applies_on_next_op(self):
        scope_slot, scope_report = "test:g15-slot", "test:g15-report"
        with admission.slot(scope_slot, 16, 1.0), admission.slot(scope_report, 16, 1.0):
            pass

        tunables.learn("admission_max", 8, "measured endpoint cap 8", samples=10)

        # status() shows 8 and writes nothing.
        st = {r["scope"]: r for r in admission.status()}
        self.assertEqual((st[scope_slot]["limit"], st[scope_report]["limit"]), (8, 8))
        self.assertEqual(json.loads(self._state(scope_slot).read_text())["limit"], 16)
        self.assertFalse(self._audit(scope_slot).exists())

        # Next slot lowers state to 8 and appends one max_lowered audit line.
        with admission.slot(scope_slot, 16, 1.0) as g:
            self.assertEqual(g.limit, 8)
        self.assertEqual(json.loads(self._state(scope_slot).read_text())["limit"], 8)
        lines = self._audit_lines(scope_slot)
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["old"], lines[0]["new"], lines[0]["reason"]), (16, 8, "max_lowered"))

        # Next report lowers 16 -> 8 (max_lowered) and then decreases 8 -> 4.
        self.assertEqual(admission.report(scope_report, True, False), 4)
        self.assertEqual(json.loads(self._state(scope_report).read_text())["limit"], 4)
        rlines = self._audit_lines(scope_report)
        self.assertEqual(len(rlines), 2)
        self.assertEqual((rlines[0]["old"], rlines[0]["new"], rlines[0]["reason"]), (16, 8, "max_lowered"))
        self.assertEqual((rlines[1]["old"], rlines[1]["new"]), (8, 4))

        # Holders already inside above lowered max are not evicted; new callers wait.
        with admission.slot(scope_slot, 8, 1.0), admission.slot(scope_slot, 8, 1.0):
            tunables.learn("admission_max", 1, "cap 1", samples=10)
            with self.assertRaises(admission.Timeout) as ctx:
                with admission.slot(scope_slot, 8, 0.0):
                    pass
            self.assertIn("limit=1", str(ctx.exception))
            self.assertIn("holders=2", str(ctx.exception))

    # ---------------------------------------------------------------- G16

    def test_g16_zero_timeout_behavior(self):
        scope = "test:g16"
        with admission.slot(scope, 1, 0) as g:
            self.assertEqual(g, admission.Grant(others=0, limit=1))

        with admission.slot(scope, 1, 1.0):
            before = set(self._holds(scope))
            with mock.patch.object(admission.time, "sleep") as sleep_mock:
                with self.assertRaises(admission.Timeout):
                    with admission.slot(scope, 1, 0):
                        pass
            sleep_mock.assert_not_called()
            self.assertEqual(set(self._holds(scope)), before)

        _, release_f, _ = self._start_lock_holder(scope)
        with mock.patch.object(admission.time, "sleep") as sleep_mock:
            with self.assertRaises(admission.Timeout) as ctx:
                with admission.slot(scope, 1, 0):
                    pass
        release_f.write_text("1")
        sleep_mock.assert_not_called()
        self.assertIn("busy", str(ctx.exception))
        self.assertEqual(self._holds(scope), [])

    # ---------------------------------------------------------------- G17

    def test_g17_concurrent_status_and_report_never_see_state_without_audit(self):
        scope = "test:g17"
        with admission.slot(scope, 4, 1.0):
            pass

        orig_append = admission._append_audit
        state_written, allow_audit = threading.Event(), threading.Event()
        status_out: list[dict] = []
        report2_out: list[int | None] = []
        errors: list[BaseException] = []

        def gated_append(*args, **kwargs):
            state_written.set()
            allow_audit.wait(timeout=5.0)
            return orig_append(*args, **kwargs)

        def run(fn, out=None):
            try:
                res = fn()
                if out is not None:
                    out.append(res)
            except BaseException as e:
                errors.append(e)

        with mock.patch.object(admission, "_append_audit", side_effect=gated_append):
            t1 = threading.Thread(target=run, args=(lambda: admission.report(scope, True, False),))
            t1.start()
            self.assertTrue(state_written.wait(timeout=5.0))
            ts = threading.Thread(target=run, args=(admission.status, status_out))
            t2 = threading.Thread(target=run, args=(lambda: admission.report(scope, True, False), report2_out))
            ts.start()
            t2.start()
            time.sleep(0.1)
            self.assertTrue(ts.is_alive() and t2.is_alive())
            allow_audit.set()
            for t in (t1, ts, t2):
                t.join(timeout=5.0)

        self.assertEqual(errors, [])
        row = {r["scope"]: r for r in status_out[0]}[scope]
        self.assertIsNotNone(row["last_change"])
        self.assertEqual(row["last_change"]["new"], row["limit"])
        self.assertEqual(report2_out, [1])

    # ---------------------------------------------------------------- G18

    def test_g18_no_second_attempt_after_deadline_passes_during_sleep(self):
        scope = "test:g18"
        with admission.slot(scope, 1, 1.0):
            pass
        _, release_f, released_f = self._start_lock_holder(scope)
        lock_str = str(self._lock(scope))
        orig_flock = fcntl.flock
        lock_attempts = 0

        def counting_flock(fd, op):
            nonlocal lock_attempts
            if op == (fcntl.LOCK_EX | fcntl.LOCK_NB) and getattr(fd, "name", None) == lock_str:
                lock_attempts += 1
            return orig_flock(fd, op)

        def on_sleep(clock, _dt):
            release_f.write_text("1")
            _wait_file(released_f)
            clock.now += 1.0

        with mock.patch.object(admission, "time", _FakeClock(100.0, on_sleep)), \
                mock.patch.object(admission.fcntl, "flock", side_effect=counting_flock):
            with self.assertRaises(admission.Timeout) as ctx:
                with admission.slot(scope, 1, 0.2):
                    pass

        self.assertEqual(lock_attempts, 1)
        self.assertIn("busy", str(ctx.exception))
        self.assertEqual(self._holds(scope), [])

    # ---------------------------------------------------------------- G19

    def test_g19_second_attempt_pre_grant_check_after_lock_acquire(self):
        scope = "test:g19"
        with admission.slot(scope, 1, 1.0):
            pass
        _, release_f, released_f = self._start_lock_holder(scope)
        lock_str = str(self._lock(scope))
        orig_flock = fcntl.flock
        lock_attempts = 0

        def on_sleep(clock, dt):
            release_f.write_text("1")
            _wait_file(released_f)
            clock.now += dt

        clock = _FakeClock(100.0, on_sleep)

        def wrapping_flock(fd, op):
            nonlocal lock_attempts
            is_lock = op == (fcntl.LOCK_EX | fcntl.LOCK_NB) and getattr(fd, "name", None) == lock_str
            if is_lock:
                lock_attempts += 1
            res = orig_flock(fd, op)
            if is_lock and lock_attempts == 2:
                clock.now = 101.0
            return res

        with mock.patch.object(admission, "time", clock), \
                mock.patch.object(admission.fcntl, "flock", side_effect=wrapping_flock):
            with self.assertRaises(admission.Timeout) as ctx:
                with admission.slot(scope, 1, 0.5):
                    pass

        self.assertEqual(lock_attempts, 2)
        self.assertIn("limit=1", str(ctx.exception))
        self.assertIn("holders=0", str(ctx.exception))
        self.assertEqual(self._holds(scope), [])
        self.assertEqual(json.loads(self._state(scope).read_text())["limit"], 1)
        self.assertTrue(_try_lock_from_subprocess(self._lock(scope)))

    def test_g19_pre_grant_check_after_state_read_before_hold_creation(self):
        """Advance clock to exact deadline after reading state and before creating the hold file."""
        scope = "test:g19-post-read"
        with admission.slot(scope, 4, 1.0):
            pass
        dead_hold = self._dir() / f"{admission._digest(scope)}.hold.dead"
        dead_hold.write_bytes(b"")
        tunables.learn("admission_max", 2, "measured cap 2", samples=10)

        _, release_f, released_f = self._start_lock_holder(scope)
        orig_flock = fcntl.flock
        dead_str = str(dead_hold)
        advanced = False

        def on_sleep(clock, dt):
            release_f.write_text("1")
            _wait_file(released_f)
            clock.now += dt

        clock = _FakeClock(100.0, on_sleep)

        def wrapping_flock(fd, op):
            nonlocal advanced
            res = orig_flock(fd, op)
            if op == (fcntl.LOCK_EX | fcntl.LOCK_NB) and getattr(fd, "name", None) == dead_str:
                clock.now = 100.5  # exact deadline, after state read + max_lowered, before hold creation
                advanced = True
            return res

        with mock.patch.object(admission, "time", clock), \
                mock.patch.object(admission.fcntl, "flock", side_effect=wrapping_flock):
            with self.assertRaises(admission.Timeout) as ctx:
                with admission.slot(scope, 4, 0.5):
                    pass

        self.assertTrue(advanced)
        self.assertIn("limit=2", str(ctx.exception))
        self.assertIn("holders=0", str(ctx.exception))
        self.assertEqual(self._holds(scope), [])
        self.assertEqual(json.loads(self._state(scope).read_text())["limit"], 2)
        lines = self._audit_lines(scope)
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["old"], lines[0]["new"], lines[0]["reason"]), (4, 2, "max_lowered"))
        self.assertTrue(_try_lock_from_subprocess(self._lock(scope)))

    def test_g18_deadline_passing_while_opening_lock_file_prevents_retry_lock_try(self):
        """A later attempt whose lock-file open outlasts the deadline never tries the state lock."""
        scope = "test:g18-open"
        with admission.slot(scope, 1, 1.0):
            pass
        _, release_f, released_f = self._start_lock_holder(scope)
        lock_str = str(self._lock(scope))
        orig_flock, orig_open = fcntl.flock, admission._open_tracked
        lock_attempts = 0
        opens = 0

        def on_sleep(clock, dt):
            release_f.write_text("1")
            _wait_file(released_f)
            clock.now += dt  # still before the deadline after the sleep

        clock = _FakeClock(100.0, on_sleep)

        def counting_flock(fd, op):
            nonlocal lock_attempts
            if op == (fcntl.LOCK_EX | fcntl.LOCK_NB) and getattr(fd, "name", None) == lock_str:
                lock_attempts += 1
            return orig_flock(fd, op)

        def slow_open(path, mode):
            nonlocal opens
            f = orig_open(path, mode)
            if str(path) == lock_str:
                opens += 1
                if opens == 2:
                    clock.now = 200.0  # the open of the second attempt outlasts the deadline
            return f

        with mock.patch.object(admission, "time", clock), \
                mock.patch.object(admission.fcntl, "flock", side_effect=counting_flock), \
                mock.patch.object(admission, "_open_tracked", side_effect=slow_open):
            with self.assertRaises(admission.Timeout) as ctx:
                with admission.slot(scope, 1, 0.5):
                    pass

        self.assertEqual(opens, 2)
        self.assertEqual(lock_attempts, 1)
        self.assertIn("busy", str(ctx.exception))
        self.assertEqual(self._holds(scope), [])
        self.assertEqual(admission._OPEN_FILES, set())

    def test_deadline_starts_at_entry_and_covers_directory_setup(self):
        """Time spent resolving and creating the admission dir counts against the deadline."""
        scope = "test:deadline-entry"
        with admission.slot(scope, 1, 1.0):
            pass
        _, release_f, _ = self._start_lock_holder(scope)
        clock = _FakeClock(100.0)
        orig_dir = admission._dir

        def slow_dir():
            clock.now += 1.0  # setup outlasts the 0.5 s budget
            return orig_dir()

        with mock.patch.object(admission, "time", clock), \
                mock.patch.object(admission, "_dir", side_effect=slow_dir):
            with self.assertRaises(admission.Timeout) as ctx:
                with admission.slot(scope, 1, 0.5):
                    pass
        release_f.write_text("1")

        self.assertEqual(clock.sleeps, [])  # one (first) attempt, then no budget left to wait
        self.assertIn("busy", str(ctx.exception))
        self.assertEqual(self._holds(scope), [])

    # ---------------------------------------------------------------- G20

    def test_g20_first_attempt_grants_even_if_clock_passes_deadline_after_lock(self):
        scope = "test:g20"
        lock_str = str(self._lock(scope))
        orig_flock = fcntl.flock
        clock = _FakeClock(100.0)
        moved = False

        def wrapping_flock(fd, op):
            nonlocal moved
            res = orig_flock(fd, op)
            if not moved and op == (fcntl.LOCK_EX | fcntl.LOCK_NB) and getattr(fd, "name", None) == lock_str:
                clock.now = 200.0
                moved = True
            return res

        with mock.patch.object(admission, "time", clock), \
                mock.patch.object(admission.fcntl, "flock", side_effect=wrapping_flock):
            with admission.slot(scope, 1, 0) as g:
                self.assertEqual(g, admission.Grant(others=0, limit=1))

        self.assertTrue(moved)
        self.assertEqual(self._holds(scope), [])

    # ---------------------------------------------------------------- S3.2: the slot stays held by the child (task 2)

    def test_child_keeps_slot_after_taker_sigkill(self):
        # AC1/G1: the taker is SIGKILLed; the child that inherited the hold descriptor keeps the slot until it ends.
        scope = "test:child-sigkill"
        prefix = "cs"
        taker_ready_f = Path(self.tmp.name) / f"{prefix}.ready"
        child_ready_f = Path(self.tmp.name) / f"{prefix}.child-ready"
        child_done_f = Path(self.tmp.name) / f"{prefix}.child-done"
        child_stop_f = Path(self.tmp.name) / f"{prefix}.child-stop"
        child_pid_f = Path(self.tmp.name) / f"{prefix}.child-pid"
        taker = _spawn_py(
            _taker_code(
                scope, _wait_code(child_ready_f, child_stop_f, child_done_f), taker_ready_f,
                child_pid_f=child_pid_f,
            ),
            {"AGEHA_FACTS_DIR": self.tmp.name},
        )
        child_pid: int | None = None
        try:
            _wait_file(taker_ready_f)
            _wait_file(child_ready_f)
            child_pid = int(_wait_file(child_pid_f).strip())
            self.assertEqual(len(self._holds(scope)), 1)
            os.kill(taker.pid, signal.SIGKILL)
            taker.wait(timeout=5.0)

            with self.assertRaises(admission.Timeout):
                with admission.slot(scope, 1, 0.0):
                    pass
            self.assertEqual({r["scope"]: r for r in admission.status()}[scope]["holders"], 1)

            child_stop_f.write_text("1")
            _pid_gone(child_pid)  # its descriptors are closed only once the child process has really exited
            # No deadline wait: the slot must be free the instant the child is gone.
            with admission.slot(scope, 1, 0.0) as g:
                self.assertEqual(g, admission.Grant(others=0, limit=1))
            self.assertEqual(self._holds(scope), [])
        finally:
            child_stop_f.write_text("1")
            if taker.poll() is None:
                taker.kill()
                taker.wait(timeout=5.0)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if taker.stderr:
                taker.stderr.close()

    def test_child_keeps_slot_after_taker_normal_exit(self):
        # AC2/G2: the taker leaves the block normally while the child runs; the slot stays counted until the child ends.
        scope = "test:child-normal"
        prefix = "cn"
        taker_ready_f = Path(self.tmp.name) / f"{prefix}.ready"
        taker_stop_f = Path(self.tmp.name) / f"{prefix}.taker-stop"
        leave_f = Path(self.tmp.name) / f"{prefix}.leave"
        child_ready_f = Path(self.tmp.name) / f"{prefix}.child-ready"
        child_done_f = Path(self.tmp.name) / f"{prefix}.child-done"
        child_stop_f = Path(self.tmp.name) / f"{prefix}.child-stop"
        child_pid_f = Path(self.tmp.name) / f"{prefix}.child-pid"
        taker = _spawn_py(
            _taker_code(
                scope, _wait_code(child_ready_f, child_stop_f, child_done_f), taker_ready_f,
                after_block=[
                    f"Path({str(leave_f)!r}).write_text('1')",
                    f"while not Path({str(taker_stop_f)!r}).exists():",
                    "    time.sleep(0.02)",
                ],
                child_pid_f=child_pid_f,
            ),
            {"AGEHA_FACTS_DIR": self.tmp.name},
        )
        child_pid: int | None = None
        try:
            _wait_file(taker_ready_f)
            _wait_file(child_ready_f)
            child_pid = int(_wait_file(child_pid_f).strip())
            _wait_file(leave_f)  # the taker left the block while the child is still running

            with self.assertRaises(admission.Timeout):
                with admission.slot(scope, 1, 0.0):
                    pass
            self.assertEqual(len(self._holds(scope)), 1)  # the hold file still exists

            child_stop_f.write_text("1")
            _pid_gone(child_pid)  # its descriptors are closed only once the child process has really exited
            # No deadline wait: the slot must be free the instant the child is gone.
            with admission.slot(scope, 1, 0.0) as g:
                self.assertEqual(g, admission.Grant(others=0, limit=1))
            self.assertEqual(self._holds(scope), [])  # the stale hold file is gone
        finally:
            taker_stop_f.write_text("1")
            child_stop_f.write_text("1")
            try:
                taker.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                taker.kill()
                taker.wait(timeout=5.0)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if taker.stderr:
                taker.stderr.close()

    def test_child_without_child_kwargs_does_not_keep_slot(self):
        # AC3/G3: a child started without child_kwargs holds nothing; task 1's behaviour is unchanged.
        scope = "test:child-no-kwargs"
        prefix = "ck"
        taker_ready_f = Path(self.tmp.name) / f"{prefix}.ready"
        child_ready_f = Path(self.tmp.name) / f"{prefix}.child-ready"
        child_stop_f = Path(self.tmp.name) / f"{prefix}.child-stop"
        taker = _spawn_py(
            _taker_code(scope, _wait_code(child_ready_f, child_stop_f), taker_ready_f, use_kwargs=False),
            {"AGEHA_FACTS_DIR": self.tmp.name},
        )
        try:
            _wait_file(taker_ready_f)
            _wait_file(child_ready_f)
            os.kill(taker.pid, signal.SIGKILL)
            taker.wait(timeout=5.0)

            # The child still runs but holds the slot not: it is granted at once.
            t0 = time.monotonic()
            with admission.slot(scope, 1, 0.0) as g:
                self.assertEqual(g, admission.Grant(others=0, limit=1))
            self.assertLess(time.monotonic() - t0, 0.2)
            self.assertEqual(self._holds(scope), [])
        finally:
            child_stop_f.write_text("1")
            if taker.poll() is None:
                taker.kill()
                taker.wait(timeout=5.0)
            if taker.stderr:
                taker.stderr.close()

    def test_hold_file_removed_by_own_exit_when_child_already_exited(self):
        # AC4: the child exits before the taker leaves the block; the taker's own exit removes the hold file.
        scope = "test:child-gone"
        prefix = "cg"
        taker_ready_f = Path(self.tmp.name) / f"{prefix}.ready"
        taker_stop_f = Path(self.tmp.name) / f"{prefix}.taker-stop"
        leave_f = Path(self.tmp.name) / f"{prefix}.leave"
        child_ready_f = Path(self.tmp.name) / f"{prefix}.child-ready"
        child_stop_f = Path(self.tmp.name) / f"{prefix}.child-stop"
        taker = _spawn_py(
            _taker_code(
                scope, _wait_code(child_ready_f, child_stop_f), taker_ready_f,
                wait_child_exit=True,
                after_block=[
                    f"Path({str(leave_f)!r}).write_text('1')",
                    f"while not Path({str(taker_stop_f)!r}).exists():",
                    "    time.sleep(0.02)",
                ],
            ),
            {"AGEHA_FACTS_DIR": self.tmp.name},
        )
        try:
            _wait_file(taker_ready_f)
            _wait_file(child_ready_f)
            child_stop_f.write_text("1")
            _wait_file(leave_f)  # the taker left the block after the child process had exited
            self.assertEqual(self._holds(scope), [])  # removed by slot's own exit
        finally:
            taker_stop_f.write_text("1")
            child_stop_f.write_text("1")
            try:
                taker.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                taker.kill()
                taker.wait(timeout=5.0)
            if taker.stderr:
                taker.stderr.close()

    def test_grandchild_keeps_slot_after_child_and_taker_end(self):
        # AC5/G5: the child passes the descriptor on to a grandchild and exits; the slot stays counted until
        # the grandchild ends.
        scope = "test:grandchild"
        prefix = "gc"
        taker_ready_f = Path(self.tmp.name) / f"{prefix}.ready"
        child_done_f = Path(self.tmp.name) / f"{prefix}.child-done"
        child_pid_f = Path(self.tmp.name) / f"{prefix}.child-pid"
        grand_ready_f = Path(self.tmp.name) / f"{prefix}.grand-ready"
        grand_done_f = Path(self.tmp.name) / f"{prefix}.grand-done"
        grand_stop_f = Path(self.tmp.name) / f"{prefix}.grand-stop"
        grand_pid_f = Path(self.tmp.name) / f"{prefix}.grand-pid"
        child_code = _spawner_child_code(
            grand_ready_f, child_done_f, _wait_code(grand_ready_f, grand_stop_f, grand_done_f), grand_pid_f
        )
        taker = _spawn_py(
            _taker_code(scope, child_code, taker_ready_f, child_pid_f=child_pid_f),
            {"AGEHA_FACTS_DIR": self.tmp.name},
        )
        child_pid: int | None = None
        grand_pid: int | None = None
        try:
            _wait_file(taker_ready_f)
            _wait_file(grand_ready_f)
            child_pid = int(_wait_file(child_pid_f).strip())
            grand_pid = int(_wait_file(grand_pid_f).strip())
            os.kill(taker.pid, signal.SIGKILL)
            taker.wait(timeout=5.0)
            _pid_gone(child_pid)  # the direct child has really exited; only the grandchild holds the descriptor

            with self.assertRaises(admission.Timeout):
                with admission.slot(scope, 1, 0.0):
                    pass

            grand_stop_f.write_text("1")
            _pid_gone(grand_pid)  # its descriptors are closed only once the grandchild has really exited
            # No deadline wait: the slot must be free the instant the grandchild is gone.
            with admission.slot(scope, 1, 0.0) as g:
                self.assertEqual(g, admission.Grant(others=0, limit=1))
            self.assertEqual(self._holds(scope), [])
        finally:
            grand_stop_f.write_text("1")
            if taker.poll() is None:
                taker.kill()
                taker.wait(timeout=5.0)
            for pid in (child_pid, grand_pid):
                if pid is not None:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            if taker.stderr:
                taker.stderr.close()

    def test_grant_exposes_hold_fd_and_ignores_it_in_equality(self):
        # AC6: the yielded Grant carries the open hold descriptor; equality ignores hold_fd.
        scope = "test:hold-fd"
        with admission.slot(scope, 1, 1.0) as g:
            self.assertGreaterEqual(g.hold_fd, 0)
            self.assertEqual(g, admission.Grant(others=0, limit=1))
            # The descriptor is the taker's own hold file: a new description (dup, so the slot's own descriptor
            # is untouched) can take a shared lock on it.
            with os.fdopen(os.dup(g.hold_fd), "rb") as f:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        self.assertEqual(self._holds(scope), [])

    def test_release_probe_under_state_lock(self):
        # AC8/G6: a scan that lands on the release probe's exclusive lock sees it as busy state lock, never
        # as a live holder; the probe runs only under the state lock.
        scope = "test:probe"
        seen = False
        nested: list[BaseException] = []
        in_wrapper = False
        orig_flock = fcntl.flock

        def wrapping_flock(fd, op):
            nonlocal in_wrapper, seen
            res = orig_flock(fd, op)
            is_probe = (
                op == (fcntl.LOCK_EX | fcntl.LOCK_NB)
                and ".hold." in (getattr(fd, "name", "") or "")
                and res is None
            )
            if is_probe and not in_wrapper:
                in_wrapper = True
                try:
                    with self.assertRaises(admission.Timeout) as ctx:
                        with admission.slot(scope, 1, 0.0):
                            pass
                    nested.append(ctx.exception)
                finally:
                    in_wrapper = False
                    seen = True
            return res

        patcher = mock.patch.object(admission.fcntl, "flock", side_effect=wrapping_flock)
        with admission.slot(scope, 1, 5.0):
            # Patch the probe's flock only: the acquisition above already ran unpatched, and the release probe
            # runs on block exit, while the patch is still active.
            patcher.start()
        patcher.stop()

        self.assertTrue(seen)
        self.assertEqual(len(nested), 1)
        self.assertIn("state lock busy", str(nested[0]))
        self.assertNotIn("holders=1", str(nested[0]))
        self.assertEqual(self._holds(scope), [])
        with admission.slot(scope, 1, 0.0) as g:
            self.assertEqual(g.others, 0)

    def test_release_state_lock_fallback(self):
        # AC9: when the state lock is not obtainable within FACTS_LOCK_WAIT_S, the exit skips the probe and
        # leaves the hold file; the next caller removes it.
        scope = "test:release-fallback"
        lock_path = self._lock(scope)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        held = open(lock_path, "ab")  # noqa: SIM115
        try:
            with mock.patch.object(modelfacts, "FACTS_LOCK_WAIT_S", 0.05):
                with admission.slot(scope, 1, 5.0):
                    # Hold the state lock from a separate descriptor while the block is still open, so that
                    # leaving the block cannot run the release probe.
                    fcntl.flock(held, fcntl.LOCK_EX)
        finally:
            fcntl.flock(held, fcntl.LOCK_UN)
            held.close()

        self.assertEqual(len(self._holds(scope)), 1)  # the hold file is left in place
        with admission.slot(scope, 1, 0.0) as g:
            self.assertEqual(g, admission.Grant(others=0, limit=1))
        self.assertEqual(self._holds(scope), [])


class HoldersTest(unittest.TestCase):
    """G9: admission.holders counts the live holders of one scope."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_no_state_is_zero(self):
        self.assertEqual(admission.holders("h:none"), 0)  # no admission dir
        with admission.slot("h:other", 1, 5.0):
            self.assertEqual(admission.holders("h:none"), 0)  # the dir exists, the scope's lock file does not

    def test_counts_live_holders_and_not_released_ones(self):
        with admission.slot("h:s", 3, 5.0):
            self.assertEqual(admission.holders("h:s"), 1)
            with admission.slot("h:s", 3, 5.0):
                self.assertEqual(admission.holders("h:s"), 2)
                with admission.slot("h:t", 3, 5.0):
                    self.assertEqual(admission.holders("h:s"), 2)  # another scope's holder is not counted
            self.assertEqual(admission.holders("h:s"), 1)
        self.assertEqual(admission.holders("h:s"), 0)

    def test_a_dead_holders_leftover_file_is_not_counted_nor_removed(self):
        with admission.slot("h:d", 2, 5.0):
            pass
        d = Path(self.tmp.name) / "admission"
        leftover = d / f"{admission._digest('h:d')}.hold.1.2.dead"
        leftover.write_bytes(b"")  # an unlocked hold file, as a holder that died leaves it
        self.assertEqual(admission.holders("h:d"), 0)
        self.assertTrue(leftover.exists())  # counted without cleanup

    def test_a_busy_state_lock_raises_timeout(self):
        with admission.slot("h:busy", 1, 5.0):
            pass
        lock = Path(self.tmp.name) / "admission" / f"{admission._digest('h:busy')}.lock"
        with open(lock, "ab") as f, mock.patch.object(modelfacts, "FACTS_LOCK_WAIT_S", 0.2):
            fcntl.flock(f, fcntl.LOCK_EX)  # holders opens its own description: the locks conflict
            with self.assertRaises(admission.Timeout):
                admission.holders("h:busy")


class ModelsAdmissionSectionTest(unittest.TestCase):
    """G6: `ageha models` shows one Admission line per scope with state, and no section without state."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": self.tmp.name,
                                           "AGEHA_MODELS_OVERLAY": str(Path(self.tmp.name) / "no-overlay.json")})
        env.start()
        self.addCleanup(env.stop)

    def _models(self) -> tuple[int, str]:
        import contextlib
        import io

        from ageha import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.cmd_models([])
        return rc, out.getvalue()

    def test_no_state_no_section(self):
        rc, out = self._models()
        self.assertEqual(rc, 0)
        self.assertIn("Seen per endpoint", out)
        self.assertNotIn("Admission", out)

    def test_one_line_per_scope(self):
        with admission.slot("codex-cli:a", 2, 5.0):
            pass
        with admission.slot("claude-code:b:1", 2, 5.0), admission.slot("claude-code:b:1", 2, 5.0):
            admission.report("claude-code:b:1", overflowed_under_load=True, ok=False)
            rc, out = self._models()
        self.assertEqual(rc, 0)
        section = out[out.index("\nAdmission:"):].strip().splitlines()
        self.assertEqual(section[0], "Admission:")
        self.assertEqual(len(section), 3, out)
        self.assertRegex(section[1], r"^  claude-code:b:1: limit 1, 2 holding, last change 2 → 1 "
                                     r"\(overflow_under_load, \d+m ago\)$")
        self.assertEqual(section[2], "  codex-cli:a: limit 2, 0 holding, last change none yet")

    def test_unavailable_status_replaces_the_section(self):
        for failure in (admission.Timeout("admission timeout for x: state lock busy"), OSError("disk gone")):
            with self.subTest(failure=type(failure).__name__), \
                    mock.patch.object(admission, "status", side_effect=failure):
                rc, out = self._models()
            self.assertEqual(rc, 0)
            self.assertIn("Seen per endpoint", out)
            self.assertIn(f"Admission: unavailable ({failure})", out)


class TuneTest(unittest.TestCase):
    """The admission tunables are learned from each scope's audit (models/S3, D-0044)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.clock = [1000.0]

        def tick() -> float:
            self.clock[0] += 1.0
            return self.clock[0]

        wall = mock.patch.object(admission, "_now_wall", side_effect=tick)
        wall.start()
        self.addCleanup(wall.stop)

    def _dir(self) -> Path:
        return Path(self.tmp.name) / "admission"

    def _audit_lines(self, scope: str) -> list[dict]:
        p = self._dir() / f"{admission._digest(scope)}.jsonl"
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line]

    def _write(self, scope: str, rows: list[tuple]) -> None:
        """Append audit rows (reason, old, new[, successes, growth_successes]) with increasing times."""
        self._dir().mkdir(parents=True, exist_ok=True)
        with (self._dir() / f"{admission._digest(scope)}.jsonl").open("a", encoding="utf-8") as f:
            for reason, old, new, *rest in rows:
                self.clock[0] += 1.0
                rec = {"time": self.clock[0], "scope": scope, "old": old, "new": new, "reason": reason}
                if rest:
                    rec.update(successes=rest[0], growth_successes=rest[1], decrease=0.5)
                f.write(json.dumps(rec) + "\n")

    @staticmethod
    def _too_small(n: int) -> list[tuple]:
        """n observations of a drop that was too small: a drop followed straight by another one, n times."""
        rows: list[tuple] = []
        for _ in range(n):
            rows += [("overflow_under_load", 8, 4), ("overflow_under_load", 4, 2), ("max_lowered", 2, 1)]
        return rows

    # ------------------------------------------------------------ the audit rows

    def test_audit_rows_carry_successes_and_the_tunables_in_force(self):
        scope = "t:rows"
        with admission.slot(scope, 1, 1.0):
            pass
        for _ in range(5):
            admission.report(scope, False, True)  # 5 ok reports at limit 1: growth to 2
        admission.report(scope, False, True)
        admission.report(scope, False, True)
        tunables.learn("admission_max", 1, "test", samples=5)
        with admission.slot(scope, 1, 1.0):  # max_lowered 2 -> 1 keeps the counter
            pass
        tunables.learn("admission_max", 16, "test", samples=5)
        admission.report(scope, False, True)
        admission.report(scope, True, False)  # overflow: 1 -> 1 is no change, so no row
        rows = self._audit_lines(scope)
        self.assertEqual([r["reason"] for r in rows], ["growth", "max_lowered"])
        self.assertEqual((rows[0]["successes"], rows[0]["growth_successes"], rows[0]["decrease"]), (5, 5, 0.5))
        self.assertEqual(rows[1]["successes"], 2)
        self.assertTrue({"time", "scope", "old", "new", "reason"} <= set(rows[0]))

        scope = "t:rows2"
        with admission.slot(scope, 2, 1.0):
            pass
        for _ in range(10):
            admission.report(scope, False, True)  # growth 2 -> 3 after 5 x 2 ok reports
        admission.report(scope, False, True)
        admission.report(scope, False, True)
        tunables.learn("admission_max", 2, "test", samples=5)
        with admission.slot(scope, 1, 1.0):  # max_lowered 3 -> 2 between the growth and the overflow
            pass
        tunables.learn("admission_max", 16, "test", samples=5)
        admission.report(scope, False, True)
        tunables.learn("admission_decrease", 0.6, "test", samples=5)
        admission.report(scope, True, False)  # 2 -> 1
        rows = self._audit_lines(scope)
        self.assertEqual([(r["reason"], r["old"], r["new"]) for r in rows],
                         [("growth", 2, 3), ("max_lowered", 3, 2), ("overflow_under_load", 2, 1)])
        self.assertEqual([r["successes"] for r in rows], [10, 2, 3])  # max_lowered keeps the counter
        self.assertEqual(rows[2]["decrease"], 0.6)

    def test_report_tunes_only_after_a_growth_or_overflow_row(self):
        scope = "t:calls"
        with admission.slot(scope, 2, 1.0):
            pass
        with mock.patch.object(admission, "tune") as tune:
            admission.report(scope, False, True)
            admission.report(scope, False, False)
            self.assertEqual(tune.call_count, 0)
            admission.report(scope, True, False)  # 2 -> 1
            self.assertEqual(tune.call_count, 1)
            admission.report(scope, True, False)  # stays 1: no row
            self.assertEqual(tune.call_count, 1)
            for _ in range(5):
                admission.report(scope, False, True)  # growth 1 -> 2 on the 5th
            self.assertEqual(tune.call_count, 2)

    # ------------------------------------------------------------ G1, G3, G4

    def test_g1_repeated_drop_then_overflow_moves_decrease_down_within_its_rail(self):
        self._write("t:g1", self._too_small(5))
        admission.tune()
        self.assertAlmostEqual(tunables.value("admission_decrease"), 0.4)
        (entry,) = tunables.audit("admission_decrease")
        self.assertEqual(entry["samples"], 5)
        self.assertIn("5 drops followed straight by another overflow", entry["evidence"])
        self.assertIn("vs 0 drops grown back", entry["evidence"])

        for _ in range(10):
            self._write("t:g1", self._too_small(5))
            admission.tune()
        lo = tunables.REGISTRY["admission_decrease"].rail[0]
        self.assertEqual(tunables.value("admission_decrease"), lo)
        values = [e["new"] for e in tunables.audit("admission_decrease")]
        self.assertTrue(all(v >= lo for v in values))
        self.assertEqual(values.count(lo), 1)  # at the rail a clamped proposal equal to the value learns nothing

    def test_a_drop_grown_back_to_the_limit_before_it_moves_decrease_up(self):
        rows: list[tuple] = []
        for _ in range(5):
            rows += [("overflow_under_load", 4, 2), ("growth", 2, 3), ("growth", 3, 4)]
        self._write("t:up", rows)
        admission.tune()
        self.assertAlmostEqual(tunables.value("admission_decrease"), 0.55)

    def test_a_drop_closed_otherwise_is_no_evidence(self):
        rows: list[tuple] = []
        for _ in range(5):
            rows += [("overflow_under_load", 4, 2), ("growth", 2, 3), ("overflow_under_load", 3, 1),
                     ("max_lowered", 1, 1)]
        rows += [("overflow_under_load", 8, 4), ("max_lowered", 4, 2)] * 5
        rows += [("overflow_under_load", 8, 4)]  # still open at the end of the file
        self._write("t:none", rows)
        admission.tune()
        self.assertEqual(tunables.audit("admission_decrease"), [])

    def test_g3_fewer_observations_than_min_samples_learn_nothing_until_they_accumulate(self):
        self._write("t:g3a", self._too_small(2))
        self._write("t:g3b", self._too_small(2))  # observations of all scopes count together
        admission.tune()
        self.assertEqual(tunables.audit(), [])
        self.assertEqual(tunables.value("admission_decrease"), 0.5)
        self._write("t:g3a", self._too_small(1))  # the 4 earlier ones still count: the watermark did not move
        admission.tune()
        (entry,) = tunables.audit("admission_decrease")
        self.assertEqual(entry["samples"], 5)

    def test_a_tie_learns_nothing(self):
        rows = self._too_small(5)
        for _ in range(5):
            rows += [("overflow_under_load", 4, 2), ("growth", 2, 4)]
        self._write("t:tie", rows)
        admission.tune()
        self.assertEqual(tunables.audit(), [])

    def test_g4_the_losing_direction_is_named_and_consumed_with_the_winner(self):
        rows = self._too_small(6)
        for _ in range(2):
            rows += [("overflow_under_load", 4, 2), ("growth", 2, 4)]
        self._write("t:g4", rows)
        admission.tune()
        (entry,) = tunables.audit("admission_decrease")
        self.assertEqual(entry["samples"], 6)
        self.assertAlmostEqual(entry["new"], 0.4)
        self.assertIn("6 drops followed straight", entry["evidence"])
        self.assertIn("vs 2 drops grown back", entry["evidence"])
        self.assertEqual(tunables.value("admission_decrease"), entry["new"])

        for _ in range(4):  # 4 new "up" observations: the 2 consumed ones do not make them 6
            self._write("t:g4", [("overflow_under_load", 4, 2), ("growth", 2, 4)])
        admission.tune()
        self.assertEqual(len(tunables.audit("admission_decrease")), 1)

    def test_evidence_is_used_once_and_rows_after_the_scan_start_wait_for_the_next_scan(self):
        self._write("t:once", self._too_small(5))
        admission.tune()
        admission.tune()  # the same observations again: already consumed
        self.assertEqual(len(tunables.audit("admission_decrease")), 1)
        t0 = tunables.audit("admission_decrease")[0]["at"]

        # Rows closing after T0 (the scan's start) are left for the next scan.
        self.clock[0] = t0 + 100.0
        self._write("t:once", self._too_small(5))
        self.clock[0] = t0 + 50.0  # the next scan starts before those rows closed
        admission.tune()
        self.assertEqual(len(tunables.audit("admission_decrease")), 1)
        self.clock[0] = t0 + 1000.0
        admission.tune()
        entries = tunables.audit("admission_decrease")
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[1]["samples"], 5)
        self.assertEqual(entries[1]["at"], t0 + 1001.0)

    def test_a_row_stamped_t0_and_appended_after_its_scope_was_read_counts_in_the_next_scan(self):
        late = "t:late"
        with admission.slot(late, 8, 1.0):
            pass
        admission.report(late, True, False)  # 8 -> 4: an open drop observation
        self._write("t:early", self._too_small(5))
        held = self.clock[0] + 10.0
        orig_rows, appended = admission._audit_rows, []

        def rows_then_close(text: str) -> list[dict]:
            out = orig_rows(text)
            if f'"{late}"' in text and not appended:  # right after `late`'s read, its lock already released
                with mock.patch.object(admission, "tune"):
                    admission.report(late, True, False)  # 4 -> 2, stamped `held` = this scan's T0
                appended.append(True)
            return out

        with mock.patch.object(admission, "_now_wall", return_value=held), \
                mock.patch.object(admission, "_audit_rows", side_effect=rows_then_close):
            admission.tune()
        self.assertEqual(appended, [True])
        self.assertEqual(self._audit_lines(late)[-1]["time"], held)
        (first,) = tunables.audit("admission_decrease")
        self.assertEqual((first["at"], first["samples"]), (held, 5))  # the 5 of t:early, not the late one

        self.clock[0] = held
        self._write("t:early", self._too_small(4))  # 4 new + the late one at T0 = 5
        admission.tune()
        entries = tunables.audit("admission_decrease")
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[1]["samples"], 5)

    def test_busy_locks_learn_nothing_and_lose_nothing(self):
        self._write("t:busy", self._too_small(5))
        for lock in ("tune.lock", f"{admission._digest('t:busy')}.lock"):
            with self.subTest(lock=lock), open(self._dir() / lock, "ab") as f, \
                    mock.patch.object(modelfacts, "FACTS_LOCK_WAIT_S", 0.05):
                fcntl.flock(f, fcntl.LOCK_EX)
                admission.tune()
                self.assertEqual(tunables.audit(), [])
        admission.tune()
        self.assertEqual(len(tunables.audit("admission_decrease")), 1)

    def test_an_unreadable_scope_audit_learns_nothing_and_loses_nothing(self):
        # Read in full, the "up" scope outweighs the "down" one; read without it, "down" would win and the
        # watermark would move past the unread observations.
        self._write("t:down", self._too_small(5))
        up_rows: list[tuple] = []
        for _ in range(6):
            up_rows += [("overflow_under_load", 4, 2), ("growth", 2, 4)]
        self._write("t:up", up_rows)
        unreadable = self._dir() / f"{admission._digest('t:up')}.jsonl"
        orig_read = Path.read_text

        def read_text(path: Path, *args, **kwargs) -> str:
            if path == unreadable:
                raise PermissionError("unreadable")
            return orig_read(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", read_text):
            admission.tune()
        self.assertEqual(tunables.audit(), [])
        admission.tune()  # readable again: every observation counts, and "up" wins
        (entry,) = tunables.audit("admission_decrease")
        self.assertEqual(entry["samples"], 6)
        self.assertAlmostEqual(entry["new"], 0.55)
        self.assertIn("vs 6 drops grown back", entry["evidence"])

    def test_unparsable_lines_are_skipped(self):
        self._dir().mkdir(parents=True)
        (self._dir() / f"{admission._digest('t:junk')}.jsonl").write_text('{broken\n[1]\n{"reason": 3}\n')
        self._write("t:junk", self._too_small(5))
        admission.tune()
        self.assertEqual(len(tunables.audit("admission_decrease")), 1)

    # ------------------------------------------------------------ G2

    def test_g2_growth_then_overflow_within_the_window_moves_growth_successes_up(self):
        scope = "t:g2"
        with admission.slot(scope, 1, 1.0):
            pass
        for _ in range(5):
            for _ in range(5):
                admission.report(scope, False, True)  # growth 1 -> 2 after 5 ok reports
            admission.report(scope, False, True)  # one ok report, then overflow: grew too early
            admission.report(scope, True, False)  # 2 -> 1; report tunes on its own
        self.assertEqual(tunables.value("admission_growth_successes"), 6)
        (entry,) = tunables.audit("admission_growth_successes")
        self.assertEqual(entry["samples"], 5)
        self.assertIn("5 growths followed by an overflow", entry["evidence"])
        self.assertIn("vs 0 growths that stayed stable", entry["evidence"])

    def test_stable_growth_moves_growth_successes_down(self):
        rows: list[tuple] = []
        for _ in range(5):
            rows += [("growth", 1, 2, 5, 5), ("overflow_under_load", 2, 1, 10, 5)]
        self._write("t:stable", rows)
        admission.tune()
        self.assertEqual(tunables.value("admission_growth_successes"), 4)

    def test_growth_rows_without_counters_or_overflow_in_between_are_no_evidence(self):
        rows: list[tuple] = []
        for _ in range(5):
            rows += [("growth", 1, 2), ("overflow_under_load", 2, 1)]  # rows from before this task
            rows += [("growth", 1, 2, 5, 5), ("overflow_under_load", 2, 1, 7, 5)]  # between the window and 2x
        self._write("t:old", rows)
        admission.tune()
        self.assertEqual(tunables.audit("admission_growth_successes"), [])


if __name__ == "__main__":
    unittest.main()
