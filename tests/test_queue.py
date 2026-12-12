"""Roadmap process/S10: a queue of specs that start by themselves when a running task ends (agentkit/queue.py)."""

import io
import json
import multiprocessing
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
import agentkit  # noqa: E402
from agentkit import queue, rexui, store  # noqa: E402
from agentkit import spec as specmod  # noqa: E402
from agentkit import task as taskmod  # noqa: E402
from agentkit.runtimes import AgentError  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

SPEC = "---\ntitle: Add div\nallowed_paths:\n  - calc.py\n---\n\nAdd div(a, b).\n"
REAL_POPEN = subprocess.Popen
FORK = multiprocessing.get_context("fork")
CLEARED = ("AGEHA_QUEUE_ENTRY", "AGEHA_REPORT", "AGEHA_CALLER_PID", "AGEHA_DASHBOARD_BLOCK", "AGEHA_DETACHED",
           "REX_BLOCK", "PYTHONPATH")


def judge(runtime: str, family: str, calibration: int = 2) -> dict:
    return {"runtime": runtime, "family": family, "reasoning": 3, "calibration": calibration, "structured": 3,
            "tool_use": 1, "concurrency": 4}


# a1 implements (cheapest); b1 is the only other implementer, on an endpoint that serves one task at a time
CAPACITY_ONE = {
    "a1": {"runtime": "claude-code", "family": "fa", "reasoning": 1, "structured": 2, "tool_use": 2, "cost": 0,
           "concurrency": 4},
    "b1": {"runtime": "codex-cli", "family": "fb", "reasoning": 1, "structured": 2, "tool_use": 2, "cost": 1,
           "concurrency": 1},
    "j1": judge("agy-cli", "fj", calibration=3),
    "j2": judge("codex-cli", "fk"),
}


def dead_pid() -> int:
    p = REAL_POPEN(["true"])
    p.wait()
    return p.pid


def wait_for(pred, timeout: float = 10.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def proc_state(pid: int) -> str:
    try:
        s = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return ""
    return s[s.rindex(")") + 2:][:1]


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state, self.facts, self.repo = self.base / "state", self.base / "facts", self.base / "repo"
        self.repo.mkdir()
        env = {"AGENTKIT_STATE_DIR": str(self.state), "AGEHA_FACTS_DIR": str(self.facts),
               "AGEHA_REGISTRY": str(HERE / "models.test.json"),
               "AGEHA_MODELS_OVERLAY": str(self.base / "models.local.json"),  # does not exist
               "AGEHA_SETTINGS_DIR": str(self.base / "settings"), "AGENTKIT_CONFIG": str(self.base / "agentkit.json"),
               "AGEHA_REX": "0", "AGENTTRACE_ENV_FILE": "/dev/null", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t"}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        for k in CLEARED:
            os.environ.pop(k, None)
        self.root = mock.patch.object(store, "ROOT", self.state)
        self.root.start()
        self.git("init", "-q", "-b", "main")
        (self.repo / "calc.py").write_text("x = 1\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.spec = self.base / "spec.md"
        self.spec.write_text(SPEC)
        self.launched: list = []
        self.launcher_pid = os.getpid()

    def tearDown(self):
        from agentkit import tracing
        tracing.current = None
        self.root.stop()
        self.env.stop()
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def _fake_popen(self, cmd, *a, **kw):
        if list(cmd[:2]) == [rexui.AGEHA, "queue"]:
            self.launched.append((list(cmd), kw))
            return mock.Mock(pid=self.launcher_pid)
        return REAL_POPEN(cmd, *a, **kw)

    def popen(self):
        """The launcher's Popen is recorded, never run; every other process (git) runs."""
        return mock.patch.object(subprocess, "Popen", side_effect=self._fake_popen)

    def fill(self) -> list:
        with self.popen():
            return queue.fill()

    def set_max(self, n: int) -> None:
        self.facts.mkdir(parents=True, exist_ok=True)
        (self.facts / "tunables.json").write_text(json.dumps({"max_running_tasks": n}))

    def registry(self, models: dict) -> None:
        f = self.base / "models.json"
        f.write_text(json.dumps({"models": models}))
        os.environ["AGEHA_REGISTRY"] = str(f)

    def cast(self) -> dict:
        return queue._names(taskmod._available_cast())

    def task(self, tid, status=Status.RUNNING, pid=None, team=None, title="Add div") -> Task:
        t = Task(id=tid, repo=str(self.repo), base="main", base_sha="0" * 40, mode="local", title=title,
                 status=status, pid=os.getpid() if pid is None else pid,
                 team=self.cast() if team is None else team)
        t.save()
        return t

    def set_status(self, tid, status) -> None:
        t = store.load(tid)
        t.status = status
        t.save()

    def add(self, **kw) -> str:
        return queue.add(self.spec, self.repo, **kw)["id"]

    def entry(self, qid) -> dict:
        return next(e for e in queue.entries() if e["id"] == qid)

    def edit(self, qid, **fields) -> None:
        with queue.lock():
            d = queue._load()
            queue._find(d, qid).update(fields)
            queue._save(d)

    def script(self, name, body) -> Path:
        f = self.base / name
        f.write_text(f"import json, os, signal, sys\nsys.path.insert(0, {str(ROOT)!r})\n{body}")
        return f

    def fake_graph(self, seen: dict):
        def run_task(rt, db):
            seen.update(env=os.environ.get(queue.ENTRY_ENV), cast=queue._names(rt.cast), task=rt.task.id)
            return {"exit_code": 0}
        fake = types.SimpleNamespace(Runtime=lambda **kw: types.SimpleNamespace(**kw), run_task=run_task)
        from agenttrace import otlp
        return [mock.patch.dict(sys.modules, {"agentkit.graph": fake}),
                mock.patch.object(agentkit, "graph", fake, create=True),
                mock.patch.object(otlp, "load_config", return_value=None)]

    def run_task(self, seen: dict, entry: str):
        """task.run in this process, as the launched `ageha run` of `entry` (the pipeline itself faked)."""
        patches = self.fake_graph(seen)
        for p in patches:
            p.start()
        try:
            with mock.patch.dict(os.environ, {queue.ENTRY_ENV: entry}), redirect_stdout(io.StringIO()):
                return taskmod.run(self.repo, specmod.parse(SPEC), "main", "local")
        finally:
            for p in reversed(patches):
                p.stop()

    def task_records(self) -> list:
        return sorted((self.state / "tasks").glob("*/task.json")) if (self.state / "tasks").is_dir() else []


# ---------------------------------------------------------------- G1-G6, G9

class FillTest(Fixture):
    def test_g1_starts_the_oldest_ready_entry_up_to_the_limit(self):
        self.set_max(2)
        self.task("T-running")
        a, b = self.add(), self.add()
        self.assertEqual(self.fill(), [a])
        self.assertEqual(self.fill(), [])
        self.assertEqual(len(self.launched), 1)
        cmd, kw = self.launched[0]
        self.assertEqual(cmd, [rexui.AGEHA, "queue", "launch", a])
        self.assertTrue(kw["start_new_session"])
        self.assertEqual(kw["cwd"], str(self.repo))
        self.assertEqual(self.entry(a)["state"], "starting")
        self.assertEqual(self.entry(a)["launcher"], self.launcher_pid)
        self.assertEqual(self.entry(b)["state"], "queued")

    def test_g2_an_entry_after_an_unmerged_task_waits(self):
        self.task("T-dep", status=Status.ESCALATED)
        a = self.add(after=["T-dep"])
        b = self.add()
        self.assertEqual(self.fill(), [b])
        self.set_status("T-dep", Status.MERGED)
        self.assertEqual(self.fill(), [a])

    def test_an_unknown_after_item_queues_nothing(self):
        with self.assertRaises(queue.QueueError):
            self.add(after=["no-such-task"])
        self.assertEqual(queue.entries(), [])

    def test_g3_the_spec_that_runs_is_the_copy_taken_when_queued(self):
        a = self.add()
        self.spec.write_text(SPEC.replace("Add div", "Something else"))
        cmd = queue.run_command(self.entry(a))
        self.assertEqual(Path(cmd[2]).read_text(), SPEC)
        self.assertEqual(cmd[:2], [rexui.AGEHA, "run"])

    def test_g4_two_processes_filling_at_once_never_start_an_entry_twice(self):
        models = json.loads((HERE / "models.test.json").read_text())["models"]
        models["impl"]["concurrency"] = 8  # the endpoints admit all four
        self.registry(models)
        ids = [self.add() for _ in range(4)]
        parent = os.getpid()
        barrier = FORK.Barrier(2)

        def child(out):
            barrier.wait()
            with mock.patch.object(subprocess, "Popen", side_effect=lambda *a, **k: mock.Mock(pid=parent)):
                got = queue.fill()
            Path(out).write_text(json.dumps(got))

        outs = [self.base / f"fill-{i}.json" for i in range(2)]
        procs = [FORK.Process(target=child, args=(str(o),)) for o in outs]
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
            self.assertEqual(p.exitcode, 0)
        got = [q for o in outs for q in json.loads(o.read_text())]
        self.assertEqual(sorted(got), sorted(ids))  # each exactly once
        self.assertTrue(all(self.entry(q)["state"] == "starting" for q in ids))

    def test_g5_a_task_ending_fills_and_a_failing_fill_changes_nothing(self):
        t = self.task("T-done", status=Status.MERGED, pid=dead_pid())
        with mock.patch.object(queue, "fill", return_value=[]) as fill, redirect_stdout(io.StringIO()):
            self.assertEqual(taskmod._report(t), 0)
        fill.assert_called_once_with()
        err = io.StringIO()
        with mock.patch.object(queue, "fill", side_effect=RuntimeError("boom")), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            self.assertEqual(taskmod._report(t), 0)
        self.assertIn("boom", err.getvalue())
        self.assertEqual(store.load("T-done").status, Status.MERGED)

    def test_g6_g9_the_queue_command(self):
        from ageha import cli
        bad = self.base / "bad.md"
        bad.write_text("no front matter\n")
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["queue", "add", str(bad), "-C", str(self.repo)]), 2)
        self.assertIn("invalid spec", err.getvalue())
        self.assertEqual(queue.entries(), [])
        out = io.StringIO()
        with self.popen(), redirect_stdout(out):  # G9: free capacity launches it at once
            self.assertEqual(cli.main(["queue", "add", str(self.spec), "-C", str(self.repo)]), 0)
        self.assertIn("Queued: Q-1", out.getvalue())
        self.assertIn("Started: Q-1", out.getvalue())
        self.assertEqual(len(self.launched), 1)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["queue"]), 0)
        self.assertRegex(out.getvalue(), r"Q-1\tstarting\t0m\tAdd div")

    def test_g6_a_spec_that_is_not_utf8_exits_2_and_queues_nothing(self):
        from ageha import cli
        bad = self.base / "cp1252.md"
        bad.write_bytes(SPEC.replace("Add div", "Add \u201cdiv\u201d").encode("cp1252"))
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["queue", "add", str(bad), "-C", str(self.repo)]), 2)
        self.assertIn("invalid spec", err.getvalue())
        self.assertEqual(queue.entries(), [])

    def test_g9_queue_fill_prints_the_queue_id_and_returns_without_a_task_record(self):
        from ageha import cli
        self.set_max(1)
        self.task("T-running")
        a = self.add()
        self.assertEqual(self.fill(), [])  # full
        self.set_status("T-running", Status.MERGED)
        out = io.StringIO()
        with self.popen(), redirect_stdout(out):  # the launcher stays alive and never writes a record
            self.assertEqual(cli.main(["queue", "fill"]), 0)
        self.assertEqual(out.getvalue().strip(), f"Started: {a}")
        self.assertEqual(self.entry(a)["state"], "starting")
        self.assertEqual([c[0][-1] for c in self.launched], [a])

    def test_a_relative_state_dir_reaches_the_launcher_as_an_absolute_path(self):
        cwd = os.getcwd()
        os.chdir(self.base)
        self.addCleanup(os.chdir, cwd)
        with mock.patch.object(store, "ROOT", Path("state")):
            a = self.add()
            self.assertEqual(self.fill(), [a])
        (cmd, kw), = self.launched
        self.assertEqual(kw["cwd"], str(self.repo))  # the launcher runs elsewhere ...
        self.assertEqual(Path(kw["env"]["AGENTKIT_STATE_DIR"]), self.state.resolve())  # ... and finds the queue
        self.assertEqual(self.entry(a)["state"], "starting")

    def test_drop_only_a_queued_entry(self):
        a = self.add()
        queue.drop(a)
        self.assertEqual(self.entry(a)["state"], "dropped")
        with self.assertRaises(queue.QueueError):
            queue.drop(a)
        self.assertEqual(self.fill(), [])


# ---------------------------------------------------------------- G8, G10-G14, G16, G18

class ReservationTest(Fixture):
    def test_g8_a_reservation_holds_its_slot(self):
        self.set_max(2)
        self.task("T-running")
        a, b = self.add(), self.add()
        self.assertEqual(self.fill(), [a])
        self.assertEqual(self.fill(), [])  # same process: the task record of `a` is not written yet
        out = self.base / "other.json"
        parent = os.getpid()

        def other():
            with mock.patch.object(subprocess, "Popen", side_effect=lambda *x, **k: mock.Mock(pid=parent)):
                Path(out).write_text(json.dumps(queue.fill()))

        p = FORK.Process(target=other)
        p.start()
        p.join(30)
        self.assertEqual(json.loads(out.read_text()), [])
        queue.attach(a, "T-a")
        self.task("T-a")
        self.assertEqual(self.fill(), [])  # two tasks run
        self.assertEqual(self.entry(b)["state"], "queued")

    def test_g10_a_launch_without_a_task_fails_frees_its_slot_and_the_launcher_fills(self):
        self.set_max(1)
        a, b = self.add(), self.add()
        self.assertEqual(self.fill(), [a])
        fake = self.script("fail.py", "print('no task here')\nsys.exit(3)\n")
        with mock.patch.object(queue, "run_command", return_value=[sys.executable, str(fake)]), self.popen():
            self.assertEqual(queue.launch(a), 0)
        e = self.entry(a)
        self.assertEqual((e["state"], e["reason"], e["exit"]), ("failed", "launch_failed", 3))
        self.assertIn("no task here", Path(e["log"]).read_text())
        self.assertEqual([c[0][-1] for c in self.launched], [a, b])  # b by the launcher's fill

    def test_g10_a_dead_launcher_or_dispatcher_fails_the_entry_once(self):
        self.set_max(1)
        a, b = self.add(), self.add()
        self.assertEqual(self.fill(), [a])
        self.edit(a, launcher=dead_pid())  # its launcher died before the task attached
        self.assertEqual(self.fill(), [b])
        self.assertEqual((self.entry(a)["state"], self.entry(a)["reason"]), ("failed", "launcher_gone"))
        c = self.add()
        self.edit(b, launcher=None, dispatcher=dead_pid())  # the dispatcher died before recording the launcher
        self.assertEqual(self.fill(), [c])
        self.assertEqual((self.entry(b)["state"], self.entry(b)["reason"]), ("failed", "launcher_gone"))
        self.assertEqual([c_[0][-1] for c_ in self.launched], [a, b, c])  # none launched twice

    def test_g11_after_follows_the_queue_entry_not_the_title(self):
        a = self.add()
        self.assertEqual(self.fill(), [a])
        queue.attach(a, "T1")
        self.task("T1")
        self.task("T2", status=Status.MERGED)  # same title, same repository
        b = self.add(after=[a])
        self.assertEqual(self.fill(), [])
        self.set_status("T1", Status.MERGED)
        self.assertEqual(self.fill(), [b])

    def test_g10_two_same_title_parents_each_release_only_their_own_dependent(self):
        a, b = self.add(), self.add()  # the same spec: same title, same repository
        self.assertEqual(self.fill(), [a, b])
        queue.attach(a, "T1")
        queue.attach(b, "T2")
        self.task("T1")
        self.task("T2")
        da, db = self.add(after=[a]), self.add(after=[b])
        self.assertEqual(self.fill(), [])
        self.set_status("T1", Status.MERGED)
        self.assertEqual(self.fill(), [da])
        self.assertEqual(self.entry(db)["state"], "queued")
        self.set_status("T2", Status.MERGED)
        self.assertEqual(self.fill(), [db])

    def test_g13_a_killed_queue_started_task_is_refilled_by_its_launcher(self):
        self.set_max(1)
        a, b = self.add(), self.add()
        self.assertEqual(self.fill(), [a])
        fake = self.script("killed.py", (
            "from agentkit import queue, store, task\n"
            "t = store.Task(id='T-killed', repo='r', base='main', base_sha='x', mode='local', title='Add div',\n"
            "               pid=os.getpid(), team=queue._names(task._available_cast()))\n"
            "t.save()\n"
            "queue.attach(os.environ['AGEHA_QUEUE_ENTRY'], t.id)\n"
            "os.kill(os.getpid(), signal.SIGKILL)\n"))
        with mock.patch.object(queue, "run_command", return_value=[sys.executable, str(fake)]), self.popen():
            queue.launch(a)
        self.assertEqual((self.entry(a)["state"], self.entry(a)["task"]), ("started", "T-killed"))
        self.assertNotIn("exit", self.entry(a))
        self.assertEqual([c[0][-1] for c in self.launched], [a, b])

    def test_g14_an_endpoint_at_capacity_admits_nothing_more(self):
        models = json.loads((HERE / "models.test.json").read_text())["models"]
        models["impl"]["concurrency"] = 1
        self.registry(models)
        self.task("T-hold", team={"implementer": "impl", "contract": "claude", "reviewer": "claude",
                                  "architect": "codex"})
        a = self.add()
        self.assertEqual(self.fill(), [])
        self.set_status("T-hold", Status.ESCALATED)
        self.assertEqual(self.fill(), [a])
        self.assertEqual(self.entry(a)["cast"]["implementer"], "impl")
        b = self.add()
        self.assertEqual(self.fill(), [])  # the starting entry holds the endpoint too

    def test_g14_a_running_task_with_an_empty_team_holds_the_candidate_cast(self):
        models = json.loads((HERE / "models.test.json").read_text())["models"]
        models["impl"]["concurrency"] = 1
        self.registry(models)
        self.task("T-empty", team={})
        self.add()
        self.assertEqual(self.fill(), [])

    def test_g16_a_detached_head_needs_a_base(self):
        self.git("checkout", "-q", "--detach")
        with self.assertRaises(queue.QueueError):
            self.add()
        self.assertEqual(queue.entries(), [])
        a = self.add(base="main")
        self.assertEqual(queue.run_command(self.entry(a))[-2:], ["--base", "main"])

    def test_g18_a_launcher_whose_reservation_was_released_runs_nothing(self):
        a = self.add()
        self.assertEqual(self.fill(), [a])
        self.edit(a, launcher=None, dispatcher=dead_pid())
        self.assertEqual(self.fill(), [])  # nothing else is queued
        self.assertEqual(self.entry(a)["reason"], "launcher_gone")
        marker = self.base / "ran"
        fake = self.script("mark.py", f"open({str(marker)!r}, 'w').close()\n")
        with mock.patch.object(queue, "run_command", return_value=[sys.executable, str(fake)]), self.popen():
            self.assertEqual(queue.launch(a), 0)
        self.assertFalse(marker.exists())
        self.assertEqual(self.entry(a)["state"], "failed")
        self.assertNotIn("exit", self.entry(a))
        self.assertEqual(self.fill(), [])

    def test_g18_a_dead_launchers_process_group_is_killed_before_the_next_launch(self):
        self.set_max(1)
        a, b = self.add(), self.add()
        leader = REAL_POPEN([sys.executable, "-c", "import subprocess\n"
                             "c = subprocess.Popen(['sleep', '60'])\nprint(c.pid, flush=True)\n"],
                            stdout=subprocess.PIPE, text=True, start_new_session=True)
        child = int(leader.stdout.readline())
        leader.stdout.close()
        leader.wait()
        try:
            self.assertTrue(queue.alive(child))
            self.assertEqual(self.fill(), [a])
            self.edit(a, launcher=leader.pid)  # that launcher exited and left its unattached run behind
            self.assertEqual(self.fill(), [b])
            self.assertTrue(wait_for(lambda: not queue.alive(child)), "the unattached run is still alive")
            self.assertEqual(self.entry(a)["reason"], "launcher_gone")
        finally:
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass


# ---------------------------------------------------------------- G12, G15, G19, G23, G24: a task and its entry

class TaskEntryTest(Fixture):
    def test_g12_a_queue_started_process_inherits_no_report_caller_or_rex_variables(self):
        a = self.add()
        report = self.base / "report.json"
        t = self.task("T-ending", status=Status.MERGED, pid=dead_pid())
        caller = {"AGEHA_REPORT": str(report), "AGEHA_CALLER_PID": "1", "AGEHA_DASHBOARD_BLOCK": "blk",
                  "AGEHA_DETACHED": "1", "REX_BLOCK": "rex"}
        with mock.patch.dict(os.environ, caller), self.popen(), \
                mock.patch.object(rexui, "write_report", wraps=rexui.write_report) as wr, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(taskmod._report(t), 0)
        (cmd, kw), = self.launched
        env = kw["env"]
        for k in caller:
            self.assertNotIn(k, env)
        self.assertEqual((env["AGENT_TO_AGENT"], env[queue.ENTRY_ENV]), ("1", a))
        self.assertEqual(wr.call_count, 1)
        self.assertEqual(json.loads(json.loads(report.read_text())["text"])["task"], "T-ending")

    def test_g15_g23_a_queued_run_takes_the_reserved_cast_and_attaches(self):
        a = self.add()
        self.assertEqual(self.fill(), [a])
        reserved = self.entry(a)["cast"]
        self.assertTrue(all(reserved.values()))
        at_attach = {}
        real_attach = queue.attach

        def attach(qid, tid):
            at_attach.update(team=store.load(tid).team, env=os.environ.get(queue.ENTRY_ENV))
            real_attach(qid, tid)

        seen = {}
        with mock.patch.object(queue, "attach", side_effect=attach):
            self.assertEqual(self.run_task(seen, a), 0)
        self.assertEqual(seen["cast"], reserved)
        self.assertEqual(at_attach, {"team": reserved, "env": None})
        self.assertIsNone(seen["env"])
        self.assertNotIn(queue.ENTRY_ENV, os.environ)
        self.assertEqual((self.entry(a)["state"], self.entry(a)["task"]), ("started", seen["task"]))
        from agentkit import events
        self.assertEqual([e.type for e in events.for_task(seen["task"]) if e.type in ("queued", "dequeued")],
                         ["queued", "dequeued"])

    def test_g15_an_attach_that_fails_does_not_change_the_task(self):
        a = self.add()
        self.assertEqual(self.fill(), [a])
        err, seen = io.StringIO(), {}
        with mock.patch.object(queue, "attach", side_effect=queue.QueueError("gone")), redirect_stderr(err):
            self.assertEqual(self.run_task(seen, a), 0)
        self.assertIn("gone", err.getvalue())
        self.assertEqual(store.load(seen["task"]).status, Status.RUNNING)

    def test_g19_a_reserved_model_resting_fails_the_entry_before_any_record(self):
        a = self.add()
        self.assertEqual(self.fill(), [a])
        taskmod.rest(self.entry(a)["cast"]["implementer"], "rate limited")
        with self.assertRaises(SystemExit) as cm:
            self.run_task({}, a)
        self.assertIn("cast_changed", str(cm.exception.code))
        self.assertEqual((self.entry(a)["state"], self.entry(a)["reason"]), ("failed", "cast_changed"))
        self.assertEqual(self.task_records(), [])

    def test_g23_no_model_left_for_a_reserved_role_is_cast_changed(self):
        self.registry({"solo": {"runtime": "claude-code", "family": "fs", "reasoning": 1, "structured": 2,
                                "tool_use": 2, "cost": 0}, "j1": judge("agy-cli", "fj", 3),
                       "j2": judge("codex-cli", "fk")})
        a = self.add()
        self.assertEqual(self.fill(), [a])
        taskmod.rest("solo", "rate limited")
        with self.assertRaises(SystemExit):
            self.run_task({}, a)
        self.assertEqual((self.entry(a)["state"], self.entry(a)["reason"]), ("failed", "cast_changed"))
        self.assertEqual(self.task_records(), [])

    def test_a_released_reservation_runs_no_task(self):
        a = self.add()
        self.assertEqual(self.fill(), [a])
        queue.fail(a, "launcher_gone")
        with self.assertRaises(SystemExit):
            self.run_task({}, a)
        self.assertEqual(self.task_records(), [])

    def test_g24_the_launcher_adds_exit_and_log_to_a_fail_from_its_child(self):
        a = self.add()
        self.assertEqual(self.fill(), [a])
        fake = self.script("castfail.py", "from agentkit import queue\n"
                                          "queue.fail(os.environ['AGEHA_QUEUE_ENTRY'], 'cast_changed')\nsys.exit(1)\n")
        with mock.patch.object(queue, "run_command", return_value=[sys.executable, str(fake)]), \
                mock.patch.object(queue, "fill", return_value=[]) as fill:
            queue.launch(a)
        e = self.entry(a)
        self.assertEqual((e["state"], e["reason"], e["exit"]), ("failed", "cast_changed", 1))
        self.assertTrue(Path(e["log"]).is_file())
        fill.assert_called_once_with()

    def test_g19_a_recast_never_takes_a_model_on_a_full_endpoint(self):
        self.registry(CAPACITY_ONE)
        self.task("T-other", team={"implementer": "b1", "contract": "j1", "reviewer": "j1", "architect": "j2"})
        t = self.task("T-me", team={"implementer": "a1", "contract": "j1", "reviewer": "j1", "architect": "j2"})
        cast = taskmod._available_cast()
        self.assertEqual(cast.implementer.name, "a1")
        self.assertFalse(taskmod._recast(t, cast, "implementer", AgentError("down", "unavailable")))
        self.assertEqual(store.load("T-me").team["implementer"], "a1")
        self.set_status("T-other", Status.ESCALATED)  # the endpoint has room again
        t = store.load("T-me")
        with redirect_stdout(io.StringIO()):
            self.assertTrue(taskmod._recast(t, cast, "implementer", AgentError("down", "unavailable")))
        self.assertEqual(store.load("T-me").team["implementer"], "b1")


# ---------------------------------------------------------------- G20-G22: processes

class ProcessTest(Fixture):
    def test_g20_bin_ageha_queue_runs_from_any_directory(self):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["AGENT_TO_AGENT"] = "1"
        for argv in (["queue"], ["queue", "launch", "Q-9"]):
            p = subprocess.run([rexui.AGEHA, *argv], cwd=self.base, env=env, capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)

    def test_g21_only_the_cli_starts_a_task_process(self):
        callers = []
        for pkg in ("agentkit", "ageha"):
            for f in sorted((ROOT / pkg).rglob("*.py")):
                if f != ROOT / "agentkit" / "cli.py" and re.search(r"\btask\.(run|resume)\(", f.read_text()):
                    callers.append(str(f.relative_to(ROOT)))
        self.assertEqual(callers, [])

    def test_g22_an_exited_process_is_gone_before_it_is_reaped(self):
        self.set_max(1)
        p = REAL_POPEN(["sleep", "60"])
        try:
            self.task("T-zombie", pid=p.pid)
            a = self.add()
            os.kill(p.pid, signal.SIGKILL)
            self.assertTrue(wait_for(lambda: proc_state(p.pid) == "Z"))
            self.assertFalse(queue.alive(p.pid))
            self.assertTrue(store.pid_alive(p.pid))
            self.assertEqual(self.fill(), [a])  # the zombie holds no slot
            self.assertEqual(proc_state(p.pid), "Z")  # still not reaped when the check ran
        finally:
            p.kill()
            p.wait()


# ---------------------------------------------------------------- G25: the room check and the taking are one step

def _recast_in_child(tid: str, out: str, marker: str = "", kind: str = "unavailable") -> None:
    real = queue.busy_models

    def slow(task_id):
        busy = real(task_id)
        if marker:
            Path(marker).write_text("held")
        time.sleep(0.5)  # widen the window between reading the room and publishing the team
        return busy

    with mock.patch.object(queue, "busy_models", side_effect=slow), redirect_stdout(io.StringIO()):
        t = store.load(tid)
        cast = taskmod.fit.team(taskmod.registry.load())
        ok = taskmod._recast(t, cast, "implementer", AgentError("down", kind))
    Path(out).write_text(json.dumps(ok))


class RecastLockTest(Fixture):
    TEAM = {"implementer": "a1", "contract": "j1", "reviewer": "j1", "architect": "j2"}

    def test_g25_two_recasts_never_both_take_the_last_place(self):
        self.registry(CAPACITY_ONE)
        self.task("T1", team=dict(self.TEAM))
        self.task("T2", team=dict(self.TEAM))
        outs = [self.base / "r1.json", self.base / "r2.json"]
        procs = [FORK.Process(target=_recast_in_child, args=(tid, str(o))) for tid, o in zip(("T1", "T2"), outs)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
            self.assertEqual(p.exitcode, 0)
        self.assertEqual(sorted(json.loads(o.read_text()) for o in outs), [False, True])
        self.assertEqual(sorted(store.load(t).team["implementer"] for t in ("T1", "T2")), ["a1", "b1"])

    def test_g25_a_fill_during_a_recast_sees_the_published_team(self):
        self.registry(CAPACITY_ONE)
        self.task("T1", team=dict(self.TEAM))
        a = self.add()
        held, out, filled = self.base / "held", self.base / "r.json", self.base / "filled.json"
        parent = os.getpid()
        r = FORK.Process(target=_recast_in_child, args=("T1", str(out), str(held), "rate_limited"))
        r.start()
        self.assertTrue(wait_for(held.exists))  # the re-cast holds the lock and has read B's room

        def fill_child():
            with mock.patch.object(subprocess, "Popen", side_effect=lambda *x, **k: mock.Mock(pid=parent)):
                filled.write_text(json.dumps(queue.fill()))

        f = FORK.Process(target=fill_child)
        f.start()
        r.join(30)
        f.join(30)
        self.assertEqual((r.exitcode, f.exitcode), (0, 0))
        self.assertTrue(json.loads(out.read_text()))
        self.assertEqual(store.load("T1").team["implementer"], "b1")
        self.assertEqual(json.loads(filled.read_text()), [])  # its candidate cast needs b1's endpoint
        self.assertEqual(self.entry(a)["state"], "queued")


if __name__ == "__main__":
    unittest.main()
