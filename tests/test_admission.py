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


if __name__ == "__main__":
    unittest.main()
