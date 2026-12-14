"""The round's values between nodes are kept in the checkpoint and rebuild the round (pipeline-graph/S3)."""

import copy
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from agentkit import decide, graph, spec as specmod, store, task as taskmod, verify  # noqa: E402
from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402
from test_task import RepoFixture  # noqa: E402

FIELDS = ("n", "prompt", "base_prompt", "brief", "context", "budget", "conflicts", "decision_ids", "review", "v",
          "d", "rnd", "rev_rounds")


def _state(t: store.Task, **kw) -> taskmod.RoundState:
    base = dict(t=t, spec=None, repo=Path("/r"), scratch=Path("/s"), models={}, cast=None, resume_from=None,
                budget=1000, brief="brief", context="ctx", conflicts=["a.py"], wt=Path(t.worktree),
                decision_ids=("D-0001", "D-0043"), base_prompt="base", prompt="base more", n=2)
    base.update(kw)
    return taskmod.RoundState(**base)


def _task() -> store.Task:
    t = store.Task(id="T1", repo="/r", base="main", base_sha="0" * 40, mode="local", title="t", worktree="/w")
    t.rounds = [{"round": 1, "revision": 1, "outcome": "verify failed"}, {"round": 2, "revision": 2},
                {"round": 3, "revision": 2, "head": "h"}]
    t.context = {"revision": 2, "decisions": ["D-0001"], "environment_repaired": True}
    return t


def _rebuild(t: store.Task, values: dict) -> taskmod.RoundState:
    return taskmod.round_from_values(t, None, Path("/r"), Path("/s"), {}, None, None, values)


class RoundValuesTest(unittest.TestCase):
    def test_values_are_plain_json_and_rebuild_an_equal_round(self):  # G2
        t = _task()
        s = _state(t, rnd=t.rounds[-1], rev_rounds=[t.rounds[1], t.rounds[2]],
                   v=verify.Result(True, "make verify", "exit 0", "tail"),
                   d=decide.Decision(decide.MERGE, "approved", "ok"),
                   review={"verdict": "approve", "findings": []})
        values = taskmod.round_values(s)
        self.assertEqual(json.loads(json.dumps(values)), values)
        self.assertEqual(values["rev_rounds"], [1, 2])
        saved = copy.deepcopy(t)
        r = _rebuild(saved, json.loads(json.dumps(values)))
        for f in FIELDS:
            self.assertEqual(getattr(r, f), getattr(s, f), f)
        self.assertIs(r.rnd, saved.rounds[-1])
        self.assertTrue(all(x is y for x, y in zip(r.rev_rounds, saved.rounds[1:])))
        self.assertEqual(saved.context, t.context)
        self.assertEqual(r.wt, Path("/w"))

    def test_values_are_a_copy_not_the_live_records(self):
        t = _task()
        s = _state(t, rnd=t.rounds[-1], rev_rounds=[t.rounds[-1]])
        values = taskmod.round_values(s)
        s.rnd["verify_ok"] = True
        t.context["revision"] = 3
        self.assertNotIn("verify_ok", values["rnd"])
        self.assertEqual(values["task_context"]["revision"], 2)

    def test_budget_stop_keeps_rev_rounds_none(self):  # G5, second half
        t = _task()
        s = _state(t, rnd=t.rounds[-1])
        r = _rebuild(copy.deepcopy(t), taskmod.round_values(s))
        self.assertIsNone(r.rev_rounds)
        self.assertEqual(r.rnd, s.rnd)

    def test_saved_positions_are_kept_not_recomputed(self):
        # the implement node's budget stop on a later round leaves the previous round's list (not yet recomputed)
        t = _task()
        s = _state(t, rnd=t.rounds[-1], rev_rounds=[t.rounds[1]])
        r = _rebuild(copy.deepcopy(t), taskmod.round_values(s))
        self.assertEqual(r.rev_rounds, [t.rounds[1]])

    def test_no_round_record_yet(self):
        t = _task()
        s = _state(t)
        saved = copy.deepcopy(t)
        r = _rebuild(saved, taskmod.round_values(s))
        self.assertIsNone(r.rnd)
        self.assertIsNone(r.v)
        self.assertIsNone(r.d)
        self.assertEqual(saved.rounds, t.rounds)


class RoundCheckpointTest(RepoFixture):
    def _run(self, wrap) -> tuple[int, dict]:
        from agenttrace import otlp
        spec = specmod.parse(self.spec.read_text())
        out, err = io.StringIO(), io.StringIO()
        old_root = store.ROOT
        store.ROOT = self.state
        try:
            with mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.object(otlp, "load_config", return_value=None), \
                    mock.patch.dict(graph.ROUND_NODES, {n: wrap(n, f) for n, f in graph.ROUND_NODES.items()}), \
                    mock.patch.object(verify, "test_strength",
                                      return_value=verify.TestStrength(True, ("tests/test_calc.py",), "fails before")), \
                    redirect_stdout(out), redirect_stderr(err):
                rc = taskmod.run(self.repo, spec, "main", "local")
        finally:
            store.ROOT = old_root
        stdout = out.getvalue()
        return rc, json.loads(stdout[stdout.index("{\n"):])

    def test_each_round_node_checkpoints_its_round_values_and_verify_rebuilds(self):  # G1, G5
        self.script("implement-1.sh", "printf 'def div(a, b):\\n    return a // b\\n' >> calc.py\n")
        records: list[dict] = []

        def wrap(name, fn):
            def node(state, config):
                update = fn(state, config)
                rs = graph._runtime(config).round
                records.append({"node": name, "update": update["round"], "now": taskmod.round_values(rs),
                                "saved": store.load(rs.t.id), "rnd": copy.deepcopy(rs.rnd),
                                "context": copy.deepcopy(rs.t.context), "state": rs})
                return update
            return node

        rc, r = self._run(wrap)
        self.assertEqual((rc, r["status"]), (0, "merged"), r)
        self.assertEqual([x["node"] for x in records], ["implement", "verify", "intent", "review", "decide"])
        db = self.state / "tasks" / r["task"] / "graph.sqlite"
        with SqliteSaver.from_conn_string(str(db)) as saver:
            checkpoints = list(reversed(list(saver.list({"configurable": {"thread_id": r["task"]}}))))
        by_step = {cp.metadata["step"]: cp.checkpoint["channel_values"] for cp in checkpoints}
        # checkpoint steps of a one-round merge: 1 prepare, 2-6 the round nodes, 7 finish
        for i, rec in enumerate(records):
            self.assertEqual(rec["update"], rec["now"], rec["node"])
            self.assertEqual(by_step[i + 2]["round"], rec["now"], rec["node"])

        verify_rec = records[1]
        self.assertTrue(verify_rec["rnd"]["tests_catch_change"])
        self.assertNotIn("tests_catch_change", verify_rec["saved"].rounds[-1])  # set without saving the Task
        t = verify_rec["saved"]
        rebuilt = taskmod.round_from_values(t, None, self.repo, Path("/s"), {}, None, None, by_step[3]["round"])
        self.assertEqual(rebuilt.rnd, verify_rec["rnd"])
        self.assertIs(rebuilt.rnd, t.rounds[-1])
        self.assertEqual(t.context, verify_rec["context"])
        self.assertEqual(rebuilt.v, verify_rec["state"].v)
        self.assertEqual([x for x in rebuilt.rev_rounds], [t.rounds[-1]])


if __name__ == "__main__":
    unittest.main()
