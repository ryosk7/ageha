"""tools/ptest.py, the parallel test runner of `make verify` (roadmap team/S7, D-0051)."""

import json
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import tunables  # noqa: E402

PTEST = ROOT / "tools" / "ptest.py"
HIGH_FD = 200  # above every fd an interpreter opens on its own: a wait on it is the test's own
DEADLINE_S = 30.0  # how long a test waits for a process it watches
# Starts the runner with SIGINT ignored and blocked, as an agent's background shell may.
WRAP = ("import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_IGN); "
        "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT}); os.execv(sys.executable, sys.argv[1:])")


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read()
    except FileNotFoundError:
        return False
    return stat.rsplit(b")", 1)[1].split()[0] != b"Z"  # a zombie of no one here is not alive


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.dir = self.tmp / "suite"
        self.dir.mkdir()
        self.facts = self.tmp / "facts"
        self.env_facts = self.tmp / "env-facts"
        self.env = {k: v for k, v in os.environ.items() if k != "AGEHA_TEST_WORKERS"}
        self.env["AGEHA_FACTS_DIR"] = str(self.env_facts)

    def write(self, name: str, source: str) -> None:
        (self.dir / name).write_text(textwrap.dedent(source))

    def ptest(self, *args: str, facts=True, env=None, wrap=False) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(PTEST), *(["--facts", str(self.facts)] if facts else []), *args, str(self.dir)]
        if wrap:
            cmd = [sys.executable, "-c", WRAP, *cmd]
        return subprocess.run(cmd, cwd=ROOT, env={**self.env, **(env or {})}, capture_output=True, text=True,
                              timeout=300)

    def serial(self) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", ".", "-q"], cwd=self.dir,
                              env=self.env, capture_output=True, text=True, timeout=300)

    def records(self) -> list[dict]:
        path = self.facts / "test_runs.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _ran(out: str) -> int:
    return int(re.search(r"^Ran (\d+) tests? in ", out, re.M).group(1))


class SameTestsTest(Fixture):
    def setUp(self):
        super().setUp()
        self.write("test_a.py", """
            import unittest
            class A(unittest.TestCase):
                def test_one(self): pass
                def test_two(self): pass
                @unittest.skip("not here")
                def test_skipped(self): pass
                @unittest.expectedFailure
                def test_xfail(self): self.fail()
            class B(unittest.TestCase):
                def test_three(self): pass
            """)
        self.write("test_b.py", """
            import unittest
            class C(unittest.TestCase):
                def test_four(self):
                    for i in range(3):
                        with self.subTest(i=i):
                            pass
            """)
        self.write("helper.py", "X = 1\n")  # not a test module
        self.write("test_empty.py", "import helper\n")

    def test_the_same_tests_run_as_under_serial_discovery(self):
        par, ser = self.ptest(), self.serial()
        self.assertEqual((par.returncode, ser.returncode), (0, 0), par.stderr + ser.stderr)
        self.assertEqual(_ran(par.stderr), _ran(ser.stderr))
        self.assertEqual(_ran(par.stderr), 6)
        self.assertIn("ptest: ", par.stderr)
        self.assertIn("2 modules", par.stderr)
        self.assertRegex(par.stderr, r"\nOK \(skipped=1, expected failures=1\)\n")

    def test_one_worker_gives_the_same_result(self):
        default, one = self.ptest(), self.ptest(env={"AGEHA_TEST_WORKERS": "1"})
        self.assertIn("ptest: 1 workers, 2 modules", one.stderr)
        self.assertEqual((one.returncode, _ran(one.stderr)), (default.returncode, _ran(default.stderr)))
        self.assertEqual(one.returncode, 0, one.stderr)

    def test_one_worker_runs_each_module_in_its_own_process_one_after_another(self):  # G6a
        log = self.tmp / "log"
        self.env["PTEST_LOG"] = str(log)
        for name in ("test_a.py", "test_b.py"):
            self.write(name, """
                import json, os, time, unittest
                class T(unittest.TestCase):
                    def test_interval(self):
                        start = time.time()
                        time.sleep(0.3)
                        with open(os.environ["PTEST_LOG"], "a") as f:
                            f.write(json.dumps([os.getpid(), start, time.time()]) + "\\n")
                """)
        (self.dir / "test_empty.py").unlink()
        one = self.ptest(env={"AGEHA_TEST_WORKERS": "1"})
        self.assertEqual(one.returncode, 0, one.stderr)
        self.assertIn("ptest: 1 workers, 2 modules", one.stderr)
        (pid1, s1, e1), (pid2, s2, e2) = sorted(json.loads(line) for line in log.read_text().splitlines())
        self.assertNotEqual(pid1, pid2)
        self.assertTrue(e1 <= s2 or e2 <= s1, f"intervals overlap: {(s1, e1)} {(s2, e2)}")
        default = self.ptest()
        self.assertEqual((one.returncode, _ran(one.stderr)), (default.returncode, _ran(default.stderr)))

    def test_a_test_discovery_saw_but_no_worker_ran_is_named(self):
        # Each import of this module defines a different test: discovery sees one, the worker runs the other.
        self.write("test_shifty.py", """
            import os, unittest
            p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "count")
            n = int(open(p).read()) if os.path.exists(p) else 0
            open(p, "w").write(str(n + 1))
            T = type("T", (unittest.TestCase,), {f"test_v{n}": lambda self: None})
            """)
        r = self.ptest()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("missing test (discovered, not run): test_shifty.T.test_v0", r.stderr)
        self.assertIn("extra test (run, not discovered): test_shifty.T.test_v1", r.stderr)


class ReferenceTest(Fixture):
    def test_a_module_sees_the_cwd_path_name_and_argv_of_the_serial_call(self):
        self.write("test_probe.py", """
            import json, os, sys, unittest
            with open(os.environ["PTEST_PROBE"], "w") as f:
                json.dump({"cwd": os.getcwd(), "path": sys.path, "name": __name__, "argv": sys.argv}, f)
            class T(unittest.TestCase):
                def test_x(self): pass
            """)
        out_par, out_ser = self.tmp / "par.json", self.tmp / "ser.json"
        self.env["PTEST_PROBE"] = str(out_par)
        self.assertEqual(self.ptest().returncode, 0)  # started from the repository root
        self.env["PTEST_PROBE"] = str(out_ser)
        self.assertEqual(self.serial().returncode, 0)
        par, ser = json.loads(out_par.read_text()), json.loads(out_ser.read_text())
        self.assertEqual(par, ser)
        self.assertEqual((par["cwd"], par["path"][0], par["name"]), (str(self.dir), str(self.dir), "test_probe"))
        self.assertNotIn(str(ROOT), par["path"])
        self.assertNotIn(str(ROOT / "tools"), par["path"])

    def test_safe_path_mode_with_the_dir_on_pythonpath_gives_the_serial_path(self):
        self.write("test_probe.py", """
            import json, os, sys, unittest
            with open(os.environ["PTEST_PROBE"], "w") as f:
                json.dump(sys.path, f)
            class T(unittest.TestCase):
                def test_x(self): pass
            """)
        self.env.update(PYTHONSAFEPATH="1", PYTHONPATH=str(self.dir))
        out_par, out_ser = self.tmp / "par.json", self.tmp / "ser.json"
        self.env["PTEST_PROBE"] = str(out_par)
        r = self.ptest()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.env["PTEST_PROBE"] = str(out_ser)
        self.assertEqual(self.serial().returncode, 0)
        par, ser = json.loads(out_par.read_text()), json.loads(out_ser.read_text())
        self.assertEqual(par, ser)
        self.assertEqual(par.count(str(self.dir)), 1)

    def test_a_sys_path_change_of_one_module_never_reaches_another(self):  # G1b
        marker = self.tmp / "marker"
        self.write("test_b.py", """
            import json, os, sys, unittest
            with open(os.environ["PTEST_PROBE"], "w") as f:
                json.dump(sys.path, f)
            class T(unittest.TestCase):
                def test_ok(self): pass
            """)
        probe = self.tmp / "path.json"
        self.env["PTEST_PROBE"] = str(probe)
        self.assertEqual(self.serial().returncode, 0)  # the reference: test_b.py alone, cwd = DIR
        alone = json.loads(probe.read_text())
        self.write("test_a.py", f"""
            import sys, unittest
            sys.path.insert(0, {str(marker)!r})
            class T(unittest.TestCase):
                def test_ok(self): pass
            """)
        for env in ({}, {"AGEHA_TEST_WORKERS": "1"}):
            probe.unlink()
            r = self.ptest(env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("2 modules", r.stderr)
            seen = json.loads(probe.read_text())
            self.assertNotIn(str(marker), seen)
            self.assertEqual(seen, alone)

    def test_a_worker_has_sigint_at_its_default_even_when_the_runner_s_parent_ignored_and_blocked_it(self):
        self.write("test_sig.py", """
            import signal, unittest
            class T(unittest.TestCase):
                def test_sigint(self):
                    self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
                    self.assertNotIn(signal.SIGINT, signal.pthread_sigmask(signal.SIG_BLOCK, []))
            """)
        r = self.ptest(wrap=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(_ran(r.stderr), 1)


class FailureTest(Fixture):
    def setUp(self):
        super().setUp()
        self.write("test_good.py", """
            import unittest
            class T(unittest.TestCase):
                def test_ok(self): pass
            """)

    def test_a_failing_test(self):
        self.write("test_bad.py", """
            import unittest
            class T(unittest.TestCase):
                def test_wrong(self): self.assertEqual(1, 2)
            """)
        r = self.ptest()
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: test_wrong (test_bad.T.test_wrong)", r.stderr)
        self.assertIn("AssertionError: 1 != 2", r.stderr)
        self.assertIn("Ran 2 tests", r.stderr)
        self.assertTrue(r.stderr.rstrip().endswith("FAILED (failures=1)"), r.stderr)

    def test_an_erroring_test(self):
        self.write("test_bad.py", """
            import unittest
            class T(unittest.TestCase):
                def test_boom(self): raise RuntimeError("boom")
            """)
        r = self.ptest()
        self.assertEqual(r.returncode, 1)
        self.assertIn("ERROR: test_boom (test_bad.T.test_boom)", r.stderr)
        self.assertIn("RuntimeError: boom", r.stderr)
        self.assertTrue(r.stderr.rstrip().endswith("FAILED (errors=1)"), r.stderr)

    def test_a_module_that_cannot_be_imported(self):
        self.write("test_bad.py", "import no_such_module_anywhere\n")
        r, ser = self.ptest(), self.serial()
        self.assertEqual(r.returncode, 1)
        self.assertIn("ERROR: test_bad (unittest.loader._FailedTest.test_bad)", r.stderr)
        self.assertIn("No module named 'no_such_module_anywhere'", r.stderr)
        self.assertEqual(_ran(r.stderr), _ran(ser.stderr))

    def test_a_worker_killed_by_a_signal(self):
        self.write("test_bad.py", """
            import os, signal, unittest
            class T(unittest.TestCase):
                def test_die(self): os.kill(os.getpid(), signal.SIGKILL)
            """)
        r = self.ptest()
        self.assertEqual(r.returncode, 1)
        self.assertIn("ptest: test_bad: worker killed by SIGKILL", r.stderr)
        self.assertIn("ptest: missing test (discovered, not run): test_bad.T.test_die", r.stderr)
        self.assertIn("Ran 1 test in", r.stderr)
        self.assertIn("FAILED (errors=2)", r.stderr)  # the killed worker and the test it never reported

    def test_no_tests_is_a_failure(self):
        (self.dir / "test_good.py").unlink()
        r = self.ptest()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no tests found", r.stderr)
        self.write("test_none.py", "import unittest\n")
        self.assertNotEqual(self.ptest().returncode, 0)


class WorkersAndRecordTest(Fixture):
    def setUp(self):
        super().setUp()
        self.write("test_good.py", """
            import unittest
            class T(unittest.TestCase):
                def test_ok(self): pass
            """)

    def test_the_worker_count_follows_the_learned_tunable_unless_overridden(self):
        with mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.facts)}):
            tunables.learn("test_workers_per_cpu", 0.5, "test", samples=5)
        r = self.ptest()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"ptest: {max(1, round(os.cpu_count() * 0.5))} workers,", r.stderr)
        self.assertIn("ptest: 1 workers,", self.ptest(env={"AGEHA_TEST_WORKERS": "1"}).stderr)

    def test_the_start_value_is_one_worker_per_cpu(self):
        self.assertIn(f"ptest: {max(1, round(os.cpu_count() * 1.0))} workers,", self.ptest().stderr)

    def test_every_run_with_facts_is_recorded(self):
        self.assertEqual(self.ptest().returncode, 0)
        self.write("test_bad.py", """
            import unittest
            class T(unittest.TestCase):
                def test_wrong(self): self.fail()
            """)
        self.assertEqual(self.ptest().returncode, 1)
        first, second = self.records()
        for rec in (first, second):
            self.assertEqual(set(rec), {"at", "dir", "workers", "cpus", "modules", "tests", "wall_s", "ok",
                                        "interrupted"})
            self.assertEqual((rec["dir"], rec["cpus"], rec["interrupted"]), (str(self.dir), os.cpu_count(), False))
        self.assertEqual((first["ok"], first["modules"], first["tests"]), (True, 1, 1))
        self.assertEqual((second["ok"], second["modules"], second["tests"]), (False, 2, 2))

    def test_an_unwritable_facts_dir_warns_and_keeps_the_exit_code(self):
        (self.tmp / "file").write_text("")
        self.facts = self.tmp / "file" / "facts"
        r = self.ptest()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(str(self.facts / "test_runs.jsonl"), r.stderr)

    def test_without_facts_nothing_is_recorded(self):
        self.assertEqual(self.ptest(facts=False).returncode, 0)
        self.assertFalse((self.env_facts / "test_runs.jsonl").exists())
        self.assertEqual(self.records(), [])


def _load_ptest():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_ptest_under_test", PTEST)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class ShardTest(Fixture):
    def many(self, name: str, n: int, failing: int | None = None) -> None:
        body = "".join(
            f"    def test_{i:02d}(self):\n"
            f"        with open(os.environ['PTEST_LOG'], 'a') as f: f.write(f'{{os.getpid()}} {{self.id()}}\\n')\n"
            + (f"        self.assertEqual({i}, -1)\n" if i == failing else "")
            for i in range(n))
        (self.dir / name).write_text("import os, unittest\nclass T(unittest.TestCase):\n" + body)
        self.log = self.tmp / "log"
        self.env["PTEST_LOG"] = str(self.log)

    def pids(self) -> dict[str, set]:
        out: dict[str, set] = {}
        for line in self.log.read_text().splitlines():
            pid, tid = line.split()
            out.setdefault(pid, set()).add(tid)
        return out

    def test_a_big_module_runs_in_shards_of_the_tunable_size(self):  # G1
        self.many("test_big.py", 50)
        r = self.ptest()  # the facts dir is empty: the starting value, 20
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(_ran(r.stderr), 50)
        self.assertIn("1 modules", r.stderr)
        self.assertEqual(sorted(len(ids) for ids in self.pids().values()), [10, 20, 20])
        (rec,) = self.records()
        self.assertEqual((rec["modules"], rec["tests"], rec["ok"]), (1, 50, True))

    def test_the_shard_size_is_read_from_the_facts_dir(self):
        self.many("test_big.py", 50)
        with mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.facts)}):
            tunables.learn("test_shard_size", 25, "test", samples=5)
        r = self.ptest()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(len(ids) for ids in self.pids().values()), [25, 25])

    def test_a_failing_test_inside_a_shard(self):  # G2
        self.many("test_big.py", 30, failing=25)
        r = self.ptest()
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: test_25 (test_big.T.test_25)", r.stderr)
        self.assertIn("AssertionError: 25 != -1", r.stderr)
        self.assertEqual(r.stderr.count("FAIL: "), 1)
        self.assertEqual(_ran(r.stderr), 30)
        self.assertTrue(r.stderr.rstrip().endswith("FAILED (failures=1)"), r.stderr)

    def test_a_module_that_cannot_be_imported_is_reported_once(self):  # G3
        self.many("test_big.py", 30)
        self.write("test_bad.py", "import no_such_module_anywhere\n")
        with mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.facts)}):
            tunables.learn("test_shard_size", 5, "test", samples=5)
        r = self.ptest()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.count("ERROR: test_bad (unittest.loader._FailedTest.test_bad)"), 1, r.stderr)
        self.assertEqual(_ran(r.stderr), 31)
        self.assertTrue(r.stderr.rstrip().endswith("FAILED (errors=1)"), r.stderr)

    def test_units_split_only_modules_bigger_than_the_size_into_consecutive_ids(self):
        ptest = _load_ptest()
        ids = [f"m.T.test_{i}" for i in range(25)]
        self.assertEqual(ptest.units([("m", ids), ("s", ["s.T.test_x"])], 20),
                         [("m#0", "m", ids[:20]), ("m#1", "m", ids[20:]), ("s", "s", ["s.T.test_x"])])
        self.assertEqual(ptest.units([("m", ids)], 25), [("m", "m", ids)])

    def test_finished_tests_sums_the_result_of_every_shard(self):
        ptest = _load_ptest()
        run = ptest.Run(str(self.dir), 2)
        self.addCleanup(run.cleanup)
        run.names = [tag for tag, _, _ in ptest.units([("m", [f"m.T.test_{i}" for i in range(25)])], 20)]
        for tag, n in zip(run.names, (20, 5)):
            Path(run.tmp, tag + ".json").write_text(json.dumps({"run": n}))
        self.assertEqual(sorted(os.listdir(run.tmp)), ["m#0.json", "m#1.json"])
        self.assertEqual(run.finished_tests(), 25)


class SubreaperTest(Fixture):
    REFUSE = textwrap.dedent("""
        import errno, importlib.util, os, sys
        s = importlib.util.spec_from_file_location("ptest", sys.argv[1])
        m = importlib.util.module_from_spec(s)
        s.loader.exec_module(m)
        def refuse():
            raise OSError(errno.EPERM, os.strerror(errno.EPERM))
        m.set_subreaper = refuse
        sys.exit(m.main(sys.argv[2:]))
        """)

    def test_a_runner_that_cannot_become_a_subreaper_runs_nothing(self):
        marker = self.tmp / "imported"
        self.write("test_mark.py", f"""
            import unittest
            open({str(marker)!r}, "w").close()
            class T(unittest.TestCase):
                def test_ok(self): pass
            """)
        for args in ([str(self.dir)], ["--facts", str(self.facts), str(self.dir)]):
            r = subprocess.run([sys.executable, "-c", self.REFUSE, str(PTEST), *args], cwd=ROOT, env=self.env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("Operation not permitted", r.stderr)
            self.assertFalse(marker.exists())
            self.assertFalse((self.facts / "test_runs.jsonl").exists())


class InterruptTest(Fixture):
    """SIGINT, sent while a test is observed blocked in its own wait, stops every process the run started."""

    MODULE = textwrap.dedent(f"""
        import fcntl, json, os, pty, select, subprocess, termios, unittest

        def report(key, child, wait_fd):
            out = os.environ["PTEST_PIDS"]
            with open(out + ".tmp", "w") as f:
                json.dump({{"worker": os.getpid(), "child": child, key: wait_fd}}, f)
            os.replace(out + ".tmp", out)

        def pipe_wait(child):  # nothing ever writes to `w`
            r, w = os.pipe()
            wait_fd = fcntl.fcntl(r, fcntl.F_DUPFD, {HIGH_FD})
            report("wait_fd", child.pid, wait_fd)
            select.select([wait_fd], [], [])

        class T(unittest.TestCase):
            def test_wait(self):
        """)

    def _syscall(self, pid: int) -> str:
        try:
            with open(f"/proc/{pid}/syscall") as f:
                return f.read()
        except PermissionError as e:
            self.fail(f"cannot read /proc/{pid}/syscall: {e}")
        except FileNotFoundError:
            self.fail(f"process {pid} is gone before its wait was observed")

    def _wait_in(self, pid: int, nfds: int, number: int | None, deadline: float) -> int:
        """Poll /proc/<pid>/syscall until it shows a syscall whose first argument is `nfds` (and whose number is
        `number`, when given); a calibration (no number) needs the same number on two reads in a row."""
        last, seen = "", None
        while time.monotonic() < deadline:
            last = self._syscall(pid)
            f = last.split()
            if f and f[0].isdigit() and len(f) > 1 and int(f[1], 16) == nfds:
                if number is not None and int(f[0]) == number:
                    return number
                if number is None and seen == int(f[0]):
                    return seen
                seen = int(f[0]) if number is None else None
            else:
                seen = None
            time.sleep(0.01)
        self.fail(f"process {pid} was not seen in its wait (nfds {nfds}); last /proc/{pid}/syscall: {last!r}")

    def _calibrate(self) -> int:
        """The syscall number `select.select` blocks in on this machine, from a reference process."""
        code = (f"import fcntl, os, select\nr, w = os.pipe()\nh = fcntl.fcntl(r, fcntl.F_DUPFD, {HIGH_FD})\n"
                f"print(h, flush=True)\nselect.select([h], [], [])\n")
        deadline = time.monotonic() + DEADLINE_S
        ref = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        try:
            if not select.select([ref.stdout], [], [], max(0.0, deadline - time.monotonic()))[0]:
                self.fail(f"reference process {ref.pid} did not report ready")
            line = ref.stdout.readline()
            if not line:
                self.fail(f"reference process {ref.pid} exited before it reported ready")
            h = int(line)
            return self._wait_in(ref.pid, h + 1, None, deadline)
        finally:
            ref.kill()
            ref.wait()
            ref.stdout.close()

    def test_a_sigint_pending_at_start_exits_130(self):
        # The wrapper blocks SIGINT, makes it pending and execs the runner, which unblocks it at once.
        pend = ("import os, signal, sys; signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT}); "
                "os.kill(os.getpid(), signal.SIGINT); os.execv(sys.executable, sys.argv[1:])")
        self.write("test_ok.py", """
            import unittest
            class T(unittest.TestCase):
                def test_ok(self): pass
            """)
        r = subprocess.run([sys.executable, "-c", pend, sys.executable, str(PTEST), "--facts", str(self.facts),
                            str(self.dir)], cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 130, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        (rec,) = self.records()
        self.assertEqual((rec["ok"], rec["interrupted"]), (False, True))

    def test_a_sigint_while_a_finished_worker_s_output_is_replayed_still_counts_its_tests(self):
        # The patched runner (in a subprocess: the test process never becomes a subreaper) sends itself SIGINT
        # while it replays the output of a worker it has just reaped, before go() has read that worker's result.
        replay_then_sigint = textwrap.dedent("""
            import importlib.util, os, signal, sys
            s = importlib.util.spec_from_file_location("ptest", sys.argv[1])
            m = importlib.util.module_from_spec(s)
            s.loader.exec_module(m)
            replay = m.Run._replay
            def interrupted_replay(self, tag):
                replay(self, tag)
                if tag:
                    os.kill(os.getpid(), signal.SIGINT)
            m.Run._replay = interrupted_replay
            sys.exit(m.main(sys.argv[2:]))
            """)
        self.write("test_two.py", """
            import unittest
            class T(unittest.TestCase):
                def test_a(self): pass
                def test_b(self): pass
            """)
        r = subprocess.run([sys.executable, "-c", replay_then_sigint, str(PTEST), "--facts", str(self.facts),
                            str(self.dir)], cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 130, r.stderr)
        (rec,) = self.records()
        self.assertEqual((rec["interrupted"], rec["modules"], rec["tests"]), (True, 1, 2))

    def interrupt(self, body: str, fd_key: str = "wait_fd", env=None) -> dict:
        number = self._calibrate()
        pids = self.tmp / "pids.json"
        self.env["PTEST_PIDS"] = str(pids)
        (self.dir / "test_wait.py").write_text(self.MODULE + textwrap.indent(textwrap.dedent(body), " " * 8))
        self.write("test_other.py", """
            import unittest
            class T(unittest.TestCase):
                def test_ok(self): pass
            """)
        cmd = [sys.executable, "-c", WRAP, sys.executable, str(PTEST), "--facts", str(self.facts), str(self.dir)]
        runner = subprocess.Popen(cmd, cwd=ROOT, env={**self.env, **(env or {})}, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + DEADLINE_S
            while not pids.exists():
                if runner.poll() is not None or time.monotonic() > deadline:
                    self.fail(f"the test never reported its pids: {runner.stderr.read()!r}")
                time.sleep(0.01)
            seen = json.loads(pids.read_text())
            self._wait_in(seen["worker"], seen[fd_key] + 1, number, deadline)
            os.kill(runner.pid, signal.SIGINT)
            _, err = runner.communicate(timeout=DEADLINE_S)
        finally:
            if runner.poll() is None:
                runner.kill()
                runner.communicate()
        self.assertEqual(runner.returncode, 130, err)
        self.assertIn("test_wait", err.decode())
        for key in ("worker", "child"):
            self.assertFalse(_alive(seen[key]), f"{key} {seen[key]} is still alive")
        (rec,) = self.records()
        self.assertEqual((rec["ok"], rec["interrupted"]), (False, True))
        return rec

    def test_a_subprocess_in_the_worker_s_group(self):
        self.interrupt("""
            pipe_wait(subprocess.Popen(["sleep", "1000"]))
            """)

    def test_an_interrupted_run_records_the_tests_that_finished(self):
        # One worker at a time: test_other (first in order) has ended and reported before test_wait starts.
        rec = self.interrupt("""
            pipe_wait(subprocess.Popen(["sleep", "1000"]))
            """, env={"AGEHA_TEST_WORKERS": "1"})
        self.assertEqual((rec["modules"], rec["tests"]), (2, 1))

    def test_a_subprocess_in_a_new_session(self):
        self.interrupt("""
            pipe_wait(subprocess.Popen(["sleep", "1000"], preexec_fn=os.setsid))
            """)

    def test_a_child_on_its_own_controlling_pty_as_the_chat_tests_start_it(self):
        self.interrupt("""
            master_fd, slave_fd = pty.openpty()
            child = None

            def attach_ctty():
                os.setsid()
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)

            try:
                child = subprocess.Popen(["sleep", "1000"], stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                                         close_fds=True, preexec_fn=attach_ctty)
                os.close(slave_fd)
                slave_fd = -1
                report("master_fd", child.pid, master_fd)
                select.select([master_fd], [], [])
            finally:
                if slave_fd >= 0:
                    os.close(slave_fd)
                os.close(master_fd)
                if child is not None and child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
            """, fd_key="master_fd")


if __name__ == "__main__":
    unittest.main()
