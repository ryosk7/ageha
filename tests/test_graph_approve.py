"""A task that waits for the person ends in a graph interrupt; only `task.approve` resumes it (pipeline-graph/S4).

A task the policy holds for a human stops in the `await_human` node as a LangGraph interrupt. `task.approve`,
after its human check, writes a one-time token and resumes the interrupt to merge; a resume without that
token merges nothing, and a continue never resumes it.
"""

import io
import json
import os
import sys
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from agentkit import events, gitutil, graph, human, store, task as taskmod  # noqa: E402
from test_task import RepoFixture  # noqa: E402


class GraphApproveTest(RepoFixture):
    def waiting_task(self) -> str:
        self.script("implement-1.sh", "echo 'x = 1' > other.py\n")  # other.py: not allowed -> a human decides
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (3, "needs_human"), r)
        self.assertTrue(r["human_reasons"], r)
        return r["task"]

    @contextmanager
    def inproc(self, out=None):
        """In-process with the fixture's state and env, tracing off, and the human check passing."""
        from agenttrace import otlp
        env = {k: v for k, v in self.env.items()
               if k.startswith(("AGENTKIT_", "AGEHA_", "GIT_", "FAKE_", "AGENTTRACE_"))}
        old_root = store.ROOT
        store.ROOT = self.state
        try:
            with mock.patch.dict(os.environ, env), mock.patch.object(otlp, "load_config", return_value=None), \
                    mock.patch.object(human, "human_terminal", return_value=True), \
                    redirect_stdout(out if out is not None else io.StringIO()):
                yield
        finally:
            store.ROOT = old_root

    def waits(self, tid) -> bool:
        with self.inproc():
            return graph.awaits_approval(store.load(tid))

    def status(self, tid) -> str:
        return json.loads((self.state / "tasks" / tid / "task.json").read_text())["status"]

    def token_file(self, tid) -> Path:
        return self.state / "tasks" / tid / taskmod.APPROVAL_TOKEN

    def test_g1_a_held_task_waits_as_an_interrupt_and_approve_merges_it_through_the_graph(self):
        tid = self.waiting_task()
        self.assertTrue(self.waits(tid))
        before = self.git("rev-parse", "main")
        real = taskmod._finalize
        with mock.patch.object(taskmod, "_finalize", side_effect=real) as fin, self.inproc():
            code = taskmod.approve(tid)
        self.assertEqual(code, 0)
        self.assertEqual(self.status(tid), "merged")
        self.assertNotEqual(self.git("rev-parse", "main"), before)
        self.assertEqual(fin.call_count, 1)
        self.assertTrue(fin.call_args.kwargs["approved_by_human"])
        self.assertFalse(self.waits(tid))  # the interrupt was resumed: nothing waits any more
        self.assertFalse(self.token_file(tid).exists())  # the one-time token is gone

    def test_g2_a_resume_without_the_token_or_with_a_wrong_one_merges_nothing(self):
        tid = self.waiting_task()
        before = self.git("rev-parse", "main")
        with self.inproc():
            t = store.load(tid)
            with self.assertRaises(taskmod.GateFailure) as cm:
                graph.resume_approval(t, {"approved_via": "chat", "report": False})
            self.assertIn("without a human approval", str(cm.exception))
            self.token_file(tid).write_text("the-right-token")
            with self.assertRaises(taskmod.GateFailure):
                graph.resume_approval(t, {"approved_via": "chat", "token": "a-wrong-token", "report": False})
            self.token_file(tid).unlink()
        self.assertEqual(self.git("rev-parse", "main"), before)
        self.assertEqual(self.status(tid), "needs_human")
        self.assertTrue(self.waits(tid))

    def test_g3_continue_never_resumes_the_approval(self):
        tid = self.waiting_task()
        before = self.git("rev-parse", "main")
        task_json = self.state / "tasks" / tid / "task.json"
        saved = task_json.read_text()
        with self.inproc():
            code = taskmod.continue_task(store.load(tid))
            continued = [e for e in events.for_task(tid) if e.type == "continued"]
            t = store.load(tid)
            rt = graph.Runtime(task=t, repo=self.repo, start=t.base_sha, scratch=t.dir / "scratch", models={},
                               cast=None)
            out = graph.run_task(rt, t.dir / "graph.sqlite", continue_=True)
        self.assertEqual(code, taskmod.EXIT[taskmod.Status.NEEDS_HUMAN])
        self.assertEqual(out, {"exit_code": taskmod.EXIT[taskmod.Status.NEEDS_HUMAN]})
        self.assertEqual(continued, [])
        self.assertEqual(task_json.read_text(), saved)  # the task is left as it was
        self.assertEqual(self.git("rev-parse", "main"), before)
        self.assertTrue(self.waits(tid))

    def test_g4_a_task_without_a_waiting_interrupt_is_approved_as_before(self):
        tid = self.waiting_task()
        db = self.state / "tasks" / tid / "graph.sqlite"
        db.unlink()  # a task from before this change: no checkpoint
        before = self.git("rev-parse", "main")
        with mock.patch.object(graph, "resume_approval") as resumed, self.inproc():
            code = taskmod.approve(tid)
        self.assertEqual(code, 0)
        self.assertEqual(self.status(tid), "merged")
        self.assertNotEqual(self.git("rev-parse", "main"), before)
        self.assertFalse(resumed.called)
        self.assertFalse(db.exists())  # looking for an interrupt did not create a checkpoint

    def reasons(self, tid) -> list:
        return json.loads((self.state / "tasks" / tid / "task.json").read_text())["human_reasons"]

    def _fails_once(self, exc: BaseException):
        tid = self.waiting_task()
        before = self.git("rev-parse", "main")
        reasons = self.reasons(tid)
        real = taskmod._finalize
        calls = {"n": 0}

        def finalize(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise exc
            return real(*a, **kw)

        with mock.patch.object(taskmod, "_finalize", finalize), self.inproc():
            with self.assertRaises(type(exc)):
                taskmod.approve(tid)
            self.assertEqual(self.status(tid), "needs_human")
            self.assertEqual(self.reasons(tid), reasons)  # the failed attempt left the hold as it was
            self.assertEqual(self.git("rev-parse", "main"), before)
            self.assertTrue(graph.awaits_approval(store.load(tid)))
            self.assertFalse(self.token_file(tid).exists())
            code = taskmod.approve(tid)  # a later approval, with a new token, resumes it again
        self.assertEqual(code, 0)
        self.assertEqual(self.status(tid), "merged")
        self.assertNotEqual(self.git("rev-parse", "main"), before)
        self.assertFalse(self.waits(tid))

    def test_g6_a_gate_failure_during_the_approval_propagates_and_a_second_approval_merges(self):
        self._fails_once(taskmod.GateFailure("a gate failed (test)"))

    def test_g6_a_signal_during_the_approval_propagates_and_a_second_approval_merges(self):
        self._fails_once(taskmod.Interrupted("SIGHUP"))

    def test_g6_a_git_error_during_the_approval_propagates_and_a_second_approval_merges(self):
        self._fails_once(gitutil.GitError("git failed (test)"))

    def test_g6_after_a_wrong_token_a_later_approval_merges(self):
        tid = self.waiting_task()
        before = self.git("rev-parse", "main")
        with self.inproc():
            self.token_file(tid).write_text("the-right-token")
            with self.assertRaises(taskmod.GateFailure):
                graph.resume_approval(store.load(tid), {"approved_via": "chat", "token": "a-wrong-token"})
            self.token_file(tid).unlink()
            self.assertEqual(self.git("rev-parse", "main"), before)
            code = taskmod.approve(tid)  # writes a new token; the failed attempt's value is not handed on
        self.assertEqual(code, 0)
        self.assertEqual(self.status(tid), "merged")
        self.assertNotEqual(self.git("rev-parse", "main"), before)
        self.assertFalse(self.waits(tid))
        self.assertFalse(self.token_file(tid).exists())

    def test_g7_the_chat_approval_prints_no_report(self):
        # report=False reaches `_finalize` through the resume value: no JSON report on stdout. (The merge gate's
        # progress line, which `_finalize` prints on every path, is not a report.)
        tid = self.waiting_task()
        out = io.StringIO()
        with self.inproc(out):
            code = taskmod.approve(tid, via="chat", report=False)
        self.assertEqual(code, 0)
        self.assertNotIn("{", out.getvalue())
        self.assertNotIn('"status"', out.getvalue())
        for line in out.getvalue().splitlines():
            self.assertTrue(line.startswith("[agent-task]"), out.getvalue())


if __name__ == "__main__":
    unittest.main()
