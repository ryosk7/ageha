"""A task whose run process died continues from its last finished node (pipeline-graph/S3).

`ageha resume ID` on such a task keeps the same task and runs the graph on from its checkpoint, so the
agent calls that already finished are not paid for again; a stale task (its process gone without a recorded
stop) is reconciled and continued the same way. When the checkpoint has nothing left to run, the work starts
over in a new task, as resume always did.
"""

import io
import json
import os
import sqlite3
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from agentkit import events, graph, spec as specmod, store, task as taskmod  # noqa: E402
from test_task import RepoFixture  # noqa: E402


class GraphContinueTest(RepoFixture):
    def _graph(self, entry, crash_node=None) -> tuple[int, dict]:
        """Run one entry point (taskmod.run / taskmod.resume) in-process with the fake agents.

        crash_node, when named, makes that round node die like a killed process (an unrecorded Interrupted)
        on its first visit, leaving the task stopped as interrupted with its checkpoint intact."""
        from agenttrace import otlp
        out, err = io.StringIO(), io.StringIO()
        crashed = {"done": False}

        def wrap(name, fn):
            def node(state, config):
                if name == crash_node and not crashed["done"]:
                    crashed["done"] = True
                    raise taskmod.Interrupted("the run process died (test)")
                return fn(state, config)
            return node

        old_root = store.ROOT
        store.ROOT = self.state
        try:
            with mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.object(otlp, "load_config", return_value=None), \
                    mock.patch.dict(graph.ROUND_NODES, {n: wrap(n, f) for n, f in graph.ROUND_NODES.items()}), \
                    redirect_stdout(out), redirect_stderr(err):
                rc = entry()
        finally:
            store.ROOT = old_root
        return rc, json.loads(out.getvalue()[out.getvalue().index("{\n"):])

    def _crash_before_review(self) -> dict:
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")
        spec = specmod.parse(self.spec.read_text())
        rc, r = self._graph(lambda: taskmod.run(self.repo, spec, "main", "local"), crash_node="review")
        self.assertEqual(r["status"], "error", r)
        self.assertEqual(self.task_state(r)["stop_reason"], "interrupted")
        return r

    def _one_task(self, r) -> None:
        self.assertEqual(len(list((self.state / "tasks").iterdir())), 1,
                         [p.name for p in (self.state / "tasks").iterdir()])

    def _stopped_events(self, task_id):
        con = sqlite3.connect(self.state / "events.db")
        try:
            rows = con.execute("SELECT payload FROM events WHERE task_id = ? AND type = 'stopped'",
                               (task_id,)).fetchall()
        finally:
            con.close()
        return [json.loads(raw) for raw, in rows]

    def test_resume_continues_the_same_task_from_the_checkpoint_and_pays_each_call_once(self):
        # the run dies in the review node: prepare, implement, verify and intent already finished and
        # checkpointed; `ageha resume` continues this task from review, not from the start
        r1 = self._crash_before_review()
        tid = r1["task"]
        self.assertTrue(Path(self.task_state(r1)["worktree"]).is_dir())  # the work survived the crash
        self.assertTrue((self.state / "tasks" / tid / "graph.sqlite").is_file())  # the checkpoint survived
        self.assertEqual((self.calls("implement"), self.calls("intent"), self.calls("review")), (1, 1, 0))

        rc, r2 = self._graph(lambda: taskmod.resume(tid, None))
        self.assertEqual((rc, r2["status"]), (0, "merged"), r2)
        self.assertEqual(r2["task"], tid)  # the same task, not a new one
        self._one_task(r2)
        self.assertIsNone(self.task_state(r2)["resumed_from"])
        # the finished calls (implement, intent) ran once in total; only the un-finished review ran, once
        self.assertEqual((self.calls("implement"), self.calls("intent"), self.calls("review")), (1, 1, 1))

    def test_resume_reconciles_a_stale_task_and_continues_it(self):
        # a crash that left no recorded stop (a reboot): the task still says running, its pid is gone
        r1 = self._crash_before_review()
        tid = r1["task"]
        f = self.state / "tasks" / tid / "task.json"
        d = json.loads(f.read_text())
        d.update(status="running", pid=2 ** 22 + 12345, stop_reason=None)  # a pid that does not exist
        f.write_text(json.dumps(d))

        rc, r2 = self._graph(lambda: taskmod.resume(tid, None))
        self.assertEqual((rc, r2["status"]), (0, "merged"), r2)
        self.assertEqual(r2["task"], tid)  # resumed the same task, by itself
        self._one_task(r2)
        self.assertTrue(any(e.get("reconciled") for e in self._stopped_events(tid)))  # reconciled, then continued
        self.assertEqual((self.calls("implement"), self.calls("review")), (1, 1))

    def test_resume_starts_over_in_a_new_task_when_the_checkpoint_has_nothing_left(self):
        # the run died before it checkpointed anything: there is nothing to continue, so the work starts over
        # in a new task that supersedes the old one, as resume always did
        r1 = self._crash_before_review()
        tid = r1["task"]
        db = self.state / "tasks" / tid / "graph.sqlite"
        db.unlink()
        with graph.open_saver(db):  # the checkpoint store exists but holds no checkpoint of this task
            pass

        rc, r2 = self._graph(lambda: taskmod.resume(tid, None))
        self.assertEqual((rc, r2["status"]), (0, "merged"), r2)
        self.assertNotEqual(r2["task"], tid)  # a new task
        self.assertEqual(len(list((self.state / "tasks").iterdir())), 2)
        self.assertEqual(self.task_state(r2)["resumed_from"], tid)
        old = json.loads((self.state / "tasks" / tid / "task.json").read_text())
        self.assertEqual(old["status"], "discarded")  # the old task was retired as superseded
        self.assertEqual(self.calls("implement"), 2)  # the work redid the implement it had not checkpointed

    def test_g1_a_task_interrupted_after_implement_continues_at_verify(self):
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")
        spec = specmod.parse(self.spec.read_text())
        _, r1 = self._graph(lambda: taskmod.run(self.repo, spec, "main", "local"), crash_node="verify")
        tid = r1["task"]
        self.assertEqual(self.task_state(r1)["stop_reason"], "interrupted")
        self.assertEqual((self.calls("implement"), self.calls("review")), (1, 0))

        rc, r2 = self._graph(lambda: taskmod.resume(tid, None))
        self.assertEqual((rc, r2["status"], r2["task"]), (0, "merged", tid), r2)
        self._one_task(r2)
        self.assertEqual((self.calls("implement"), self.calls("review")), (1, 1))  # not implemented again

    def test_g2_a_task_interrupted_during_prepare_continues_from_prepare(self):
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")
        spec = specmod.parse(self.spec.read_text())
        real = taskmod._contract
        died = {"done": False}

        def contract(*a, **kw):  # dies after the worktree is made, inside prepare, before any round
            if not died["done"]:
                died["done"] = True
                raise taskmod.Interrupted("the run process died (test)")
            return real(*a, **kw)

        with mock.patch.object(taskmod, "_contract", contract):
            _, r1 = self._graph(lambda: taskmod.run(self.repo, spec, "main", "local"))
            tid = r1["task"]
            self.assertEqual(self.task_state(r1)["stop_reason"], "interrupted")
            self.assertTrue(Path(self.task_state(r1)["worktree"]).is_dir())
            self.assertEqual(self.calls("implement"), 0)
            rc, r2 = self._graph(lambda: taskmod.resume(tid, None))
        self.assertEqual((rc, r2["status"], r2["task"]), (0, "merged", tid), r2)
        self._one_task(r2)
        self.assertEqual((self.calls("implement"), self.calls("review")), (1, 1))

    def test_g3_a_task_stopped_for_another_reason_resumes_as_a_new_task(self):
        tid = self._crash_before_review()["task"]
        f = self.state / "tasks" / tid / "task.json"
        d = json.loads(f.read_text())
        d["stop_reason"] = "timeout"
        f.write_text(json.dumps(d))

        rc, r2 = self._graph(lambda: taskmod.resume(tid, None))
        self.assertEqual((rc, r2["status"]), (0, "merged"), r2)
        self.assertNotEqual(r2["task"], tid)
        self.assertEqual(self.task_state(r2)["resumed_from"], tid)

    def test_g3_resume_with_a_spec_resumes_as_a_new_task(self):
        tid = self._crash_before_review()["task"]
        spec = specmod.parse(self.spec.read_text())
        rc, r2 = self._graph(lambda: taskmod.resume(tid, spec))
        self.assertEqual((rc, r2["status"]), (0, "merged"), r2)
        self.assertNotEqual(r2["task"], tid)
        self.assertEqual(self.task_state(r2)["resumed_from"], tid)

    def test_g4_a_cast_name_gone_from_the_registry_stops_naming_it_and_leaves_the_task(self):
        tid = self._crash_before_review()["task"]
        f = self.state / "tasks" / tid / "task.json"
        d = json.loads(f.read_text())
        d["team"]["implementer"] = "gone-model"
        f.write_text(json.dumps(d))
        before = f.read_text()

        old_root = store.ROOT
        store.ROOT = self.state
        try:
            with mock.patch.dict(os.environ, self.env, clear=True), redirect_stdout(io.StringIO()), \
                    redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    taskmod.resume(tid, None)
        finally:
            store.ROOT = old_root
        self.assertIn("gone-model", str(cm.exception))
        self.assertEqual(f.read_text(), before)  # the task stays as it was


if __name__ == "__main__":
    unittest.main()
