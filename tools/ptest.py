"""Parallel test runner for `make verify` (roadmap team/S7, D-0051): each test module of DIR runs in its own worker.

    python tools/ptest.py [--facts FACTS_DIR] DIR

The reference is today's serial call, `(cd DIR && python -m unittest discover -s . -q)`. A worker is a fresh
interpreter in its own process group, with cwd DIR, `sys.path` and `sys.argv` as under that call, the runner's
environment unchanged and SIGINT at its default disposition. A discovery process first collects every test id
serial discovery would run; at the end the ids the workers ran must be exactly those.

A module with more than the tunable `test_shard_size` tests is split into shards of consecutive ids in discovery
order, each run by its own worker (tag `MODULE#k`). Shards are independent processes: each imports the module and
runs setUpModule/setUpClass of its own tests, so a test must not rely on state an earlier test left behind.

The worker count is `AGEHA_TEST_WORKERS` when set (tests, a one-off diagnosis), else the tunable
`test_workers_per_cpu` times `os.cpu_count()` (D-0044); with `--facts` every run that ends appends its measurement
to FACTS_DIR/test_runs.jsonl for the learner.

On SIGINT the runner kills every worker's process group, then every descendant it can find under /proc (it is a
child subreaper, so a process a test started in another session is reparented to it), and exits 130. It refuses
to start (exit 2) when it cannot become a subreaper: without that, the cleanup could not be guaranteed. Linux only.
"""

from __future__ import annotations

import argparse
import collections
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

PATTERN = "test*.py"  # the reference's discovery pattern
# A worker loads this file by path (not by import), so nothing of the runner's sys.path reaches it.
BOOT = ("import importlib.util as u, sys\n"
        "s = u.spec_from_file_location('_ptest', sys.argv[2]); m = u.module_from_spec(s); s.loader.exec_module(m)\n"
        "m.child(sys.argv[1], sys.argv[3:])\n")


class _Interrupted(BaseException):
    """SIGINT reached the runner."""


def _on_sigint(signum, frame):
    signal.signal(signal.SIGINT, _while_stopping)  # a second SIGINT must not cut the cleanup short
    raise _Interrupted


def _while_stopping(signum, frame):
    pass


def set_subreaper() -> None:
    """Make this process a child subreaper: an orphaned descendant is reparented to it, whatever its session."""
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    pr_set_child_subreaper = 36  # linux/prctl.h
    if libc.prctl(pr_set_child_subreaper, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


# --- inside a worker or the discovery process -------------------------------------------------------------------

def _as_reference() -> None:
    """Make this fresh interpreter look like `(cd DIR && python -m unittest discover -s . -q)` to a test module."""
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
    cwd = os.getcwd()
    if not sys.flags.safe_path:
        sys.path[0] = cwd  # `-c` put '' first where `-m` puts the absolute cwd; discovery then finds it there
    elif cwd not in sys.path:
        sys.path.insert(0, cwd)  # discovery's own insert, made only when the top-level dir is not on the path
    sys.argv = [os.path.basename(sys.executable) + " -m unittest", "discover", "-s", ".", "-q"]


def _flatten(suite) -> list:
    out = []
    for t in suite:
        out.extend(_flatten(t) if isinstance(t, unittest.TestSuite) else [t])
    return out


def _module_names(d: str) -> list[str]:
    """The modules discovery visits in DIR, in its order (unittest.loader._find_tests on a flat directory)."""
    from fnmatch import fnmatch
    names = []
    for p in sorted(os.listdir(d)):
        full = os.path.join(d, p)
        if os.path.isdir(full) and os.path.isfile(os.path.join(full, "__init__.py")):
            raise SystemExit(f"ptest: {full} is a package; only test modules directly in DIR are supported")
        if os.path.isfile(full) and unittest.loader.VALID_MODULE_NAME.match(p) and fnmatch(p, PATTERN):
            names.append(p[:-3])
    return names


def _discover(out_path: str) -> None:
    suite = unittest.TestLoader().discover(".", PATTERN, None)
    names, children = _module_names("."), list(suite)
    if len(names) != len(children):
        raise SystemExit(f"ptest: discovery returned {len(children)} suites for {len(names)} modules")
    plan = [[n, [t.id() for t in _flatten(c)]] for n, c in zip(names, children)]
    with open(out_path, "w") as f:
        json.dump(plan, f)


def _load(name: str):
    """One module's tests, loaded as discovery loads them (unittest.loader.TestLoader._find_test_path)."""
    loader = unittest.TestLoader()
    try:
        __import__(name)
    except unittest.SkipTest as e:
        return unittest.loader._make_skipped_test(name, e, loader.suiteClass)
    except Exception:
        return unittest.loader._make_failed_import_test(name, loader.suiteClass)[0]
    return loader.loadTestsFromModule(sys.modules[name], pattern=PATTERN)


def _run_module(name: str, out_path: str, *only: str) -> None:
    """Run module `name`, or with `only` just those of its tests, in discovery order. An id not found is not run,
    so the runner's check reports it as missing."""
    suite = _load(name)
    if only:
        wanted = collections.Counter(only)
        kept = []
        for t in _flatten(suite):
            if wanted[t.id()] > 0:
                wanted[t.id()] -= 1
                kept.append(t)
        suite = unittest.TestSuite(kept)
    ids = [t.id() for t in _flatten(suite)]
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=0).run(suite)  # unittest's own result handling
    stream.seek(0)
    stream.truncate()
    result.printErrors()  # the failures and errors exactly as unittest prints them
    with open(out_path + ".tmp", "w") as f:  # complete or absent: an interrupted run counts only finished modules
        json.dump({"ids": ids, "run": result.testsRun, "failures": len(result.failures),
                   "errors": len(result.errors), "skipped": len(result.skipped),
                   "expected_failures": len(result.expectedFailures),
                   "unexpected_successes": len(result.unexpectedSuccesses), "report": stream.getvalue()}, f)
    os.replace(out_path + ".tmp", out_path)


def child(role: str, args: list[str]) -> None:
    """Entry point of a worker (`run MODULE OUT [ID...]`) or of the discovery process (`discover OUT`), started by BOOT."""
    _as_reference()
    if role == "discover":
        _discover(*args)
    else:
        _run_module(*args)


# --- the runner -------------------------------------------------------------------------------------------------

def _tunable(name: str, facts: str | None):
    """A tunable's value, read from FACTS_DIR when `--facts` is given."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)  # the runner's own process only; workers are fresh interpreters
    from agentkit import tunables
    saved = os.environ.get("AGEHA_FACTS_DIR")
    if facts is not None:
        os.environ["AGEHA_FACTS_DIR"] = facts
    try:
        return tunables.value(name)
    finally:  # workers get the runner's environment unchanged
        if saved is None:
            os.environ.pop("AGEHA_FACTS_DIR", None)
        else:
            os.environ["AGEHA_FACTS_DIR"] = saved


def worker_count(facts: str | None) -> int:
    override = os.environ.get("AGEHA_TEST_WORKERS")
    if override:
        return max(1, int(override))
    return max(1, round(os.cpu_count() * _tunable("test_workers_per_cpu", facts)))


def units(plan: list, size: int) -> list[tuple[str, str, list[str]]]:
    """(tag, module, ids) per worker: a module with more than `size` ids becomes ceil(n / size) shards of
    consecutive ids, tagged `module#k`; any other module is one unit tagged with its name."""
    out = []
    for name, ids in plan:
        if len(ids) <= size:
            out.append((name, name, ids))
        else:
            out.extend((f"{name}#{k}", name, ids[i:i + size]) for k, i in enumerate(range(0, len(ids), size)))
    return out


def descendants(pid: int) -> list[int]:
    """Every process below `pid`, by the parent pids in /proc/<pid>/stat."""
    kids: dict[int, list[int]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as f:
                stat = f.read()
        except OSError:  # gone meanwhile
            continue
        ppid = int(stat.rsplit(b")", 1)[1].split()[1])  # after the command name, which may hold anything
        kids.setdefault(ppid, []).append(int(name))
    out, todo = [], [pid]
    while todo:
        for c in kids.get(todo.pop(), ()):
            out.append(c)
            todo.append(c)
    return out


class Run:
    def __init__(self, d: str, workers: int, shard_size: int | None = None):
        self.dir, self.workers, self.shard_size = d, workers, shard_size  # None: one worker per module
        self.tmp = tempfile.mkdtemp(prefix="ptest-")
        self.running: dict[int, tuple[str, subprocess.Popen]] = {}  # pid -> (unit tag or "" for discovery, process)
        self.modules = self.tests = 0
        self.names: list[str] = []  # the tags of the units to run, known once discovery is done

    def _spawn(self, tag: str, args: list[str]) -> None:
        base = os.path.join(self.tmp, tag or "discovery")
        with open(base + ".out", "wb") as out, open(base + ".err", "wb") as err:
            p = subprocess.Popen([sys.executable, "-c", BOOT, args[0], os.path.abspath(__file__), *args[1:]],
                                 cwd=self.dir, stdin=subprocess.DEVNULL, stdout=out, stderr=err, process_group=0)
        self.running[p.pid] = (tag, p)

    def _wait(self) -> tuple[str, int]:
        while True:
            pid, status = os.wait()
            if pid in self.running:
                tag, p = self.running.pop(pid)
                p.returncode = os.waitstatus_to_exitcode(status)
                return tag, p.returncode
            # else an orphan reparented to this subreaper: reaped, nothing more to do

    def _replay(self, tag: str) -> None:
        base = os.path.join(self.tmp, tag or "discovery")
        for suffix, stream in ((".out", sys.stdout), (".err", sys.stderr)):
            with open(base + suffix, "rb") as f:
                data = f.read()
            if data:
                stream.flush()
                stream.buffer.write(data)
                stream.buffer.flush()

    def _result(self, tag: str) -> dict | None:
        try:
            with open(os.path.join(self.tmp, tag + ".json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def go(self) -> int:
        start = time.monotonic()
        problems: list[str] = []
        self._spawn("", ["discover", os.path.join(self.tmp, ".json")])
        _, code = self._wait()
        self._replay("")
        plan = self._result("")
        if code != 0 or plan is None:
            print(f"ptest: discovery in {self.dir} failed (exit status {code})", file=sys.stderr)
            return 1
        plan = [(name, ids) for name, ids in plan if ids]
        expected = collections.Counter(i for _, ids in plan for i in ids)
        work = units(plan, self.shard_size) if self.shard_size else [(name, name, ids) for name, ids in plan]
        self.modules, self.names = len(plan), [tag for tag, _, _ in work]
        queue = sorted(work, key=lambda u: -len(u[2]))  # the biggest units first, so none starts last
        ran: collections.Counter = collections.Counter()
        totals = collections.Counter()
        reports = []
        while queue or self.running:
            while queue and len(self.running) < self.workers:
                tag, module, ids = queue.pop(0)
                only = ids if tag != module else []  # a whole module runs as discovery loads it
                self._spawn(tag, ["run", module, os.path.join(self.tmp, tag + ".json"), *only])
            name, code = self._wait()
            self._replay(name)
            res = self._result(name)
            if code < 0:
                problems.append(f"ptest: {name}: worker killed by {signal.Signals(-code).name}")
            elif code != 0 or res is None:
                problems.append(f"ptest: {name}: worker exited with status {code} without a result")
            if res is not None:
                ran.update(res["ids"])
                totals.update({k: res[k] for k in ("run", "failures", "errors", "skipped", "expected_failures",
                                                   "unexpected_successes")})
                self.tests = totals["run"]
                reports.append(res["report"])
        if not expected:
            problems.append(f"ptest: no tests found in {self.dir}")
        for i in sorted((expected - ran).elements()):
            problems.append(f"ptest: missing test (discovered, not run): {i}")
        for i in sorted((ran - expected).elements()):
            problems.append(f"ptest: extra test (run, not discovered): {i}")
        err = sys.stderr
        for r in reports:
            err.write(r)
        for p in problems:
            print(p, file=err)
        print(f"ptest: {self.workers} workers, {self.modules} modules", file=err)
        print(unittest.TextTestResult.separator2, file=err)
        n = totals["run"]
        print(f"Ran {n} test{'' if n == 1 else 's'} in {time.monotonic() - start:.3f}s\n", file=err)
        totals["errors"] += len(problems)  # a module that did not run counts as an error, as an import error does
        infos = [f"{label}={totals[k]}" for k, label in (
            ("failures", "failures"), ("errors", "errors"), ("skipped", "skipped"),
            ("expected_failures", "expected failures"), ("unexpected_successes", "unexpected successes"))
            if totals[k]]
        ok = not (totals["failures"] or totals["errors"] or totals["unexpected_successes"])
        print(("OK" if ok else "FAILED") + (f" ({', '.join(infos)})" if infos else ""), file=err)
        return 0 if ok else 1

    def stop(self) -> None:
        """Kill every worker's process group, then every descendant until none is left, reaping as it goes."""
        for pid in self.running:
            try:
                os.killpg(pid, signal.SIGKILL)  # process_group=0: the group id is the worker's pid
            except ProcessLookupError:
                pass
        while True:
            found = descendants(os.getpid())
            for pid in found:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            while True:
                try:
                    pid, _ = os.waitpid(-1, os.WNOHANG)
                except ChildProcessError:
                    break
                if pid == 0:
                    break
            if not found:
                break
        for tag, p in self.running.values():
            p.returncode = -signal.SIGKILL  # reaped above; keeps subprocess from polling a reused pid
        names = sorted(tag for tag, _ in self.running.values() if tag)
        during = "discovery" if any(not tag for tag, _ in self.running.values()) else ", ".join(names) or "none"
        print(f"ptest: interrupted; stopped: {during}", file=sys.stderr)
        self.tests = self.finished_tests()

    def finished_tests(self) -> int:
        """Tests run by the modules whose worker wrote its result (atomically), wherever the interrupt came:
        the bookkeeping in go() may not have caught up with a worker that had already finished."""
        return sum(res["run"] for res in map(self._result, self.names) if res is not None)

    def cleanup(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


def record(facts: str, line: dict) -> None:
    """Append one measurement to FACTS_DIR/test_runs.jsonl in a single write; a failure only warns."""
    path = os.path.join(facts, "test_runs.jsonl")
    try:
        os.makedirs(facts, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (json.dumps(line) + "\n").encode())
        finally:
            os.close(fd)
    except OSError as e:
        print(f"ptest: warning: cannot record the run in {path}: {e}", file=sys.stderr)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="ptest", description="Run DIR's test modules in parallel workers.")
    ap.add_argument("--facts", help="facts dir: read the tunable from it and record the run in it")
    ap.add_argument("dir")
    a = ap.parse_args(argv)
    start = time.monotonic()
    run = None
    workers = 0
    try:
        signal.signal(signal.SIGINT, _on_sigint)
        # Inside the try: a SIGINT that was pending while blocked is delivered here and handled like any other.
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
        try:
            set_subreaper()
        except OSError as e:
            print(f"ptest: cannot become a child subreaper: {e}", file=sys.stderr)
            return 2
        d = os.path.abspath(a.dir)
        workers = worker_count(a.facts)
        run = Run(d, workers, int(_tunable("test_shard_size", a.facts)))
        status = run.go()
        signal.signal(signal.SIGINT, _while_stopping)  # the run is over; its status stands
        interrupted = False
    except _Interrupted:
        if run is None:
            run = Run(os.path.abspath(a.dir), workers)
        run.stop()
        status, interrupted = 130, True
    finally:
        if run is not None:
            run.cleanup()
    if a.facts is not None:
        record(a.facts, {"at": time.time(), "dir": run.dir, "workers": workers, "cpus": os.cpu_count(),
                         "modules": run.modules, "tests": run.tests, "wall_s": round(time.monotonic() - start, 3),
                         "ok": status == 0, "interrupted": interrupted})
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
