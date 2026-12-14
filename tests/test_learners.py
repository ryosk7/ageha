"""The learners (agentkit/learners.py, `ageha learn`; roadmap adaptive/S2): the agent timeout and the mentor time
move with how long finished agent calls took, each change audited with its evidence."""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import cli  # noqa: E402
from agentkit import events, learners, manager, store, task, tunables  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

NOW = 2_000_000_000.0


class LearnersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_root = store.ROOT
        store.ROOT = self.root / "agent-task"
        self._env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.root / "facts")})
        self._env.start()
        self.n = 0

    def tearDown(self):
        self._env.stop()
        store.ROOT = self._old_root
        self.tmp.cleanup()

    def ev(self, tid: str, ts: float, type_: str, **payload):
        with mock.patch.object(events.time, "time", return_value=ts):
            events.append(tid, type_, **payload)

    def call(self, kind: str, seconds: float, outcome: str | None = None, start: float = NOW - 86400,
             who: list[str] | None = None):
        """One task with one agent call of `kind` that lasted `seconds` and ended with `outcome` (default: the
        kind's outcome event); `who` names the models on the step event (none by default)."""
        self.n += 1
        tid = f"t{self.n:03d}"
        Task(id=tid, repo="/r", base="main", base_sha="0", mode="local", title=tid, status=Status.MERGED,
             created=start).save()
        if who is None:
            self.ev(tid, start, "step", kind=kind)
        else:
            self.ev(tid, start, "step", kind=kind, who=who)
        self.ev(tid, start + seconds, outcome or learners.OUTCOME[kind])

    def test_g1_finished_implement_calls_move_both_values_with_their_evidence(self):
        for s in range(100, 2001, 100):  # 20 calls
            self.call("implement", s)
        lines = learners.run(NOW)
        # p95 = sorted[min(19, int(0.95 * 20))] = 2000 -> 3000; p75 = sorted[int(0.75 * 20)] = 1600
        self.assertEqual(tunables.value("agent_timeout_s"), 3000)
        self.assertEqual(tunables.value("mentor_after_s"), 1600)
        (a,) = tunables.audit("agent_timeout_s")
        (m,) = tunables.audit("mentor_after_s")
        self.assertEqual((a["old"], a["new"], a["samples"]), (3600, 3000, 20))
        self.assertEqual(a["evidence"], "p95 of 20 finished agent calls in 14 days: 2000 s")
        self.assertEqual((m["old"], m["new"], m["samples"]), (900, 1600, 20))
        self.assertEqual(m["evidence"], "p75 of 20 finished implement calls in 14 days: 1600 s")
        self.assertTrue(all(learners.MOVED in line for line in lines), lines)

    def test_g2_too_few_samples_move_nothing(self):
        for s in range(100, 100 * tunables.REGISTRY["mentor_after_s"].min_samples, 100):
            self.call("implement", s)
        lines = learners.run(NOW)
        self.assertEqual(tunables.audit(), [])
        self.assertEqual((tunables.value("agent_timeout_s"), tunables.value("mentor_after_s")), (3600, 900))
        self.assertFalse(any(learners.MOVED in line for line in lines), lines)

    def test_g2_a_change_under_ten_percent_moves_nothing(self):
        for _ in range(10):
            self.call("implement", 2500)  # 3750 against 3600 and 2500 against 900: only the mentor time moves
        learners.run(NOW)
        self.assertEqual(tunables.audit("agent_timeout_s"), [])
        self.assertEqual(tunables.value("agent_timeout_s"), 3600)
        self.assertEqual(tunables.value("mentor_after_s"), 2500)

    def test_g2_a_value_beyond_the_rail_that_clamps_to_the_current_one_moves_nothing(self):
        for _ in range(10):
            self.call("implement", 60)  # the mentor time would be 60, its rail starts at 300
        learners.run(NOW)
        self.assertEqual(tunables.value("mentor_after_s"), 300)
        learners.run(NOW)  # the second run finds 300 again and leaves the audit alone
        self.assertEqual([e["new"] for e in tunables.audit("mentor_after_s")], [300])

    def test_g3_a_stopped_call_is_not_a_sample(self):
        for s in range(100, 2001, 100):
            self.call("implement", s)
        for _ in range(20):
            self.call("implement", 6000, outcome="stopped")
        self.assertEqual(sorted(learners.durations(NOW)["implement"]), list(range(100, 2001, 100)))
        learners.run(NOW)
        self.assertEqual(tunables.value("agent_timeout_s"), 3000)

    def test_a_call_interrupted_by_another_step_or_older_than_14_days_is_not_a_sample(self):
        Task(id="tx", repo="/r", base="main", base_sha="0", mode="local", title="tx", status=Status.MERGED,
             created=NOW).save()
        self.ev("tx", NOW - 300, "step", kind="implement")
        self.ev("tx", NOW - 200, "step", kind="verify")
        self.ev("tx", NOW - 100, "implemented")  # follows another step: not the end of the implement call
        self.call("implement", 100, start=NOW - 15 * 86400)
        self.assertEqual(learners.durations(NOW), {})

    def test_short_implement_calls_cannot_set_the_timeout_below_long_review_calls(self):
        for i in range(20):
            self.call("implement", 120 + i * 14)  # 120..386 s
            self.call("review", 700)
        learners.run(NOW)
        self.assertGreaterEqual(tunables.value("agent_timeout_s"), 700)
        self.assertLess(tunables.value("mentor_after_s"), 700)

    def test_g1_the_slowest_model_with_enough_calls_sets_the_values(self):
        for _ in range(30):
            self.call("implement", 300, who=["A"])
        for _ in range(10):
            self.call("implement", 3000, who=["B"])
        lines = learners.run(NOW)
        self.assertEqual(tunables.value("agent_timeout_s"), 4500)  # B's p95 3000 * 1.5
        self.assertEqual(tunables.value("mentor_after_s"), 3000)  # B's p75
        (a,) = tunables.audit("agent_timeout_s")
        (m,) = tunables.audit("mentor_after_s")
        self.assertEqual(a["samples"], 10)
        self.assertEqual(a["evidence"],
                         "p95 of 10 finished agent calls of B in 14 days: 3000 s; the largest of 2 models")
        self.assertEqual(m["evidence"],
                         "p75 of 10 finished implement calls of B in 14 days: 3000 s; the largest of 2 models")
        self.assertIn("agent_timeout_s: moved 3600 -> 4500 (p95 of 10 finished agent calls of B", lines[0])

    def test_g2_a_model_with_too_few_calls_is_left_out(self):
        for _ in range(30):
            self.call("implement", 300, who=["A"])
        for _ in range(3):
            self.call("implement", 3000, who=["B"])
        learners.run(NOW)
        self.assertEqual(tunables.value("agent_timeout_s"), 450)  # A's p95 300 * 1.5
        (a,) = tunables.audit("agent_timeout_s")
        self.assertEqual((a["new"], a["samples"]), (450, 30))
        self.assertEqual(a["evidence"], "p95 of 30 finished agent calls in 14 days: 300 s")

    def test_no_model_with_enough_calls_names_the_largest_group(self):
        for _ in range(4):
            self.call("implement", 300, who=["A"])
        for _ in range(3):
            self.call("implement", 3000, who=["B"])
        lines = learners.run(NOW)
        self.assertEqual(tunables.audit(), [])
        need = tunables.REGISTRY["agent_timeout_s"].min_samples
        self.assertEqual(lines[0], f"agent_timeout_s: unchanged (4 finished agent calls in 14 days, {need} needed)")

    def test_a_call_with_several_names_counts_for_each_and_unnamed_calls_form_one_group(self):
        for _ in range(10):
            self.call("review", 2000, who=["A", "B"])
            self.call("review", 1000)
        lines = learners.run(NOW)
        self.assertEqual(tunables.value("agent_timeout_s"), 3000)
        (a,) = tunables.audit("agent_timeout_s")
        self.assertEqual(a["evidence"],
                         "p95 of 10 finished agent calls of A in 14 days: 2000 s; the largest of 3 models")
        self.assertIn("mentor_after_s: unchanged (0 finished implement calls", lines[1])

    def verification(self, seconds: float, between: tuple[tuple[str, dict], ...] = (),
                     after: tuple[tuple[str, dict], ...] = (), start: float = NOW - 86400, **verified):
        """One task with one round in task.py's order: step(implement), implemented, step(verify, round=1),
        `between`, verified(make verify) `seconds` after the verify step, then `after`."""
        self.n += 1
        tid = f"v{self.n:03d}"
        Task(id=tid, repo="/r", base="main", base_sha="0", mode="local", title=tid, status=Status.MERGED,
             created=start).save()
        self.ev(tid, start - 100, "step", kind="implement")
        self.ev(tid, start - 10, "implemented")
        self.ev(tid, start, "step", kind="verify", round=1)
        for i, (type_, payload) in enumerate(between):
            self.ev(tid, start + 1 + i, type_, **payload)
        payload = {"round": 1, "ok": True, "label": "make verify", "summary": "exit 0"} | verified
        self.ev(tid, start + seconds, "verified", **payload)
        for i, (type_, payload) in enumerate(after):
            self.ev(tid, start + seconds + 1 + i, type_, **payload)

    def test_g1_finished_verifications_move_the_verify_timeout_with_its_evidence(self):
        for i in range(20):
            self.verification(60 + 3 * i)  # 60..117 s
        lines = learners.run(NOW)
        # p95 = sorted[min(19, int(0.95 * 20))] = 117 -> 234
        self.assertEqual(tunables.value("verify_timeout_s"), 234)
        (v,) = tunables.audit("verify_timeout_s")
        self.assertEqual((v["old"], v["new"], v["samples"]), (900, 234, 20))
        self.assertEqual(v["evidence"], "p95 of 20 finished verifications in 14 days: 117 s")
        self.assertIn("verify_timeout_s: moved 900 -> 234 (p95 of 20 finished verifications", lines[2])

    def test_g1_the_verify_timeout_is_clamped_to_its_rail(self):
        for _ in range(10):
            self.verification(10)  # 20 s, below the rail
        learners.run(NOW)
        self.assertEqual(tunables.value("verify_timeout_s"), tunables.REGISTRY["verify_timeout_s"].rail[0])

    def test_no_verification_in_the_window_adds_no_line(self):
        self.verification(100, start=NOW - 15 * 86400)
        self.assertEqual(len(learners.run(NOW)), 2)
        self.verification(100)
        lines = learners.run(NOW)
        need = tunables.REGISTRY["verify_timeout_s"].min_samples
        self.assertEqual(lines[2], f"verify_timeout_s: unchanged (1 finished verifications in 14 days, {need} needed)")

    def test_g2_other_checks_timeouts_repairs_and_interrupted_verifications_are_not_samples(self):
        acceptance = (("verified", {"round": 1, "ok": True, "label": "acceptance", "summary": "1 passed"}),)
        mutation = (("verified", {"round": 1, "ok": True, "label": "mutation testing", "summary": "3 of 3 killed"}),)
        for _ in range(3):
            self.verification(100, after=acceptance + mutation)  # samples; the later events are neither
            self.verification(5000, summary="timed out after 900s", ok=False)
            self.verification(5000, label="acceptance")
            self.verification(5000, label="mutation testing")
            self.verification(5000, label="tests on the original code")
            self.verification(5000, between=(("step", {"kind": "review"}),))
            self.verification(5000, between=(("stopped", {}),))
            self.verification(5000, between=(("environment_repaired", {"round": 1, "ok": True}),))
            self.verification(5000, start=NOW - 15 * 86400)
            self.verification(150, ok=False, summary="exit 2")  # a failed verification still finished
        self.assertEqual(sorted(learners._verifications(NOW)), [100] * 3 + [150] * 3)
        self.assertEqual(learners.durations(NOW), {"implement": [90.0] * 27})  # unchanged; 3 are too old
        learners.run(NOW)
        self.assertEqual(tunables.value("verify_timeout_s"), 300)  # p95 150 * 2

    def test_dry_run_learns_nothing(self):
        for s in range(100, 2001, 100):
            self.call("implement", s)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["learn", "--dry-run"]), 0)
        self.assertIn("agent_timeout_s: would move 3600 -> 3000", out.getvalue())
        self.assertEqual(tunables.audit(), [])

    def test_the_manager_sweep_runs_the_learners_and_says_only_when_something_moved(self):
        err = io.StringIO()
        with mock.patch.object(task, "resting", return_value={}), redirect_stderr(err):
            manager.sweep(NOW, act=True)
        self.assertEqual(err.getvalue(), "")
        for s in range(100, 2001, 100):
            self.call("implement", s)
        with mock.patch.object(task, "resting", return_value={}), redirect_stderr(err):
            manager.sweep(NOW, act=False)  # a dry sweep learns nothing
        self.assertEqual(tunables.audit(), [])
        with mock.patch.object(task, "resting", return_value={}), redirect_stderr(err):
            manager.sweep(NOW, act=True)
        self.assertIn("agent_timeout_s: moved 3600 -> 3000", err.getvalue())

    def test_a_learner_failure_does_not_stop_the_sweep(self):
        err = io.StringIO()
        with mock.patch.object(learners, "run", side_effect=OSError("disk")), redirect_stderr(err):
            self.assertEqual(manager.sweep(NOW, act=True), [])
        self.assertEqual(err.getvalue().strip(), "learners failed: OSError: disk")


if __name__ == "__main__":
    unittest.main()
