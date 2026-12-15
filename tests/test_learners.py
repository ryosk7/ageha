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

    def merged_task(self, rounds: int = 1, spec_text: str | None = None, status: Status = Status.MERGED,
                    merged_at: float | None = NOW - 3600, before: tuple[str, ...] = ()) -> str:
        """One task with the events of `before`, `rounds` implemented events, a `merged` event at `merged_at`
        (none when None) and `spec_text` as its spec.md (none when None)."""
        self.n += 1
        tid = f"m{self.n:03d}"
        t = Task(id=tid, repo="/r", base="main", base_sha="0", mode="local", title=tid, status=status,
                 created=NOW - 86400)
        t.save()
        ts = NOW - 86400
        for type_ in before:
            ts += 1
            self.ev(tid, ts, type_)
        for _ in range(rounds):
            ts += 1
            self.ev(tid, ts, "implemented")
        if merged_at is not None:
            self.ev(tid, merged_at, "merged")
        if spec_text is not None:
            (t.dir / "spec.md").write_text(spec_text)
        return tid

    @staticmethod
    def spec_text(lines: int, guarantees: int) -> str:
        """A spec whose body has `lines` lines, `guarantees` of them declaring G1..Gn."""
        body = ["## Guarantees", ""] + [f"- G{i}: holds." for i in range(1, guarantees + 1)]
        body += [f"filler {i}" for i in range(lines - len(body))]
        return "---\ntitle: t\nallowed_paths:\n  - a.py\n---\n" + "\n".join(body) + "\n"

    def test_g1_ten_merged_tasks_of_one_to_four_rounds_set_the_round_rail(self):
        for i in range(10):
            self.merged_task(rounds=1 + i % 4)  # 1..4 rounds
        lines = learners.run(NOW)
        # p95 = sorted[min(9, int(9.5))] = 4 -> 8, the start value: within 10%
        self.assertEqual(tunables.audit("round_rail"), [])
        self.assertIn("round_rail: unchanged at 8 (p95 of 10 merged tasks in 14 days: 4 rounds", lines[-1])
        tunables.learn("round_rail", 20, "an earlier value", 10, now=NOW)
        lines = learners.run(NOW)
        self.assertEqual(tunables.value("round_rail"), 8)
        r = tunables.audit("round_rail")[-1]
        self.assertEqual((r["old"], r["new"], r["samples"]), (20, 8, 10))
        self.assertEqual(r["evidence"], "p95 of 10 merged tasks in 14 days: 4 rounds")
        self.assertIn(f"round_rail{learners.MOVED}20 -> 8", lines[-1])

    def test_g1_ten_merged_tasks_of_one_to_three_rounds_lower_the_round_rail(self):
        for i in range(10):
            self.merged_task(rounds=1 + i % 3)  # p95 = 3 -> 6
        learners.run(NOW)
        self.assertEqual(tunables.value("round_rail"), 6)
        (r,) = tunables.audit("round_rail")
        self.assertEqual((r["new"], r["samples"]), (6, 10))
        self.assertEqual(r["evidence"], "p95 of 10 merged tasks in 14 days: 3 rounds")

    def test_round_rail_counts_only_the_rounds_after_the_last_amendment(self):
        for _ in range(10):
            self.merged_task(rounds=1, before=("implemented",) * 5 + ("spec_amended",))
        self.assertEqual(learners._merged(NOW)[0], [1] * 10)

    def test_the_round_rail_is_an_integer_rounded_up(self):
        with mock.patch.object(learners, "_merged", return_value=([1.6] * 10, [], [])):
            lines = learners.run(NOW, dry_run=True)
        self.assertIn("round_rail: would move 8 -> 4 ", lines[-1])  # ceil(3.2) = 4, not round(3.2) = 3
        with mock.patch.object(learners, "_merged", return_value=([1.6] * 10, [], [])):
            learners.run(NOW)
        self.assertEqual(tunables.value("round_rail"), 4)
        self.assertEqual(tunables.audit("round_rail")[0]["asked"], 4)

    def test_g2_spec_sizes_of_merged_tasks_set_the_size_limits(self):
        for i in range(10):
            self.merged_task(spec_text=self.spec_text(50 + 5 * i, 3 + i % 6))  # 50..95 lines, 3..8 guarantees
        self.merged_task(spec_text="no front matter at all\n")  # does not parse: skipped
        self.merged_task()  # no spec.md: skipped
        _, spec_lines, guarantees = learners._merged(NOW)
        self.assertEqual(sorted(spec_lines), list(range(50, 100, 5)))
        lines = learners.run(NOW)
        # lines p90 = sorted[9] = 95 -> ceil(118.75) = 119; guarantees sorted 3,3,4,4,5,5,6,7,8,8: p90 = 8 -> 10
        self.assertEqual(tunables.value("spec_max_lines"), 119)
        self.assertEqual(tunables.value("spec_max_guarantees"), 10)
        (sl,) = tunables.audit("spec_max_lines")
        (sg,) = tunables.audit("spec_max_guarantees")
        self.assertEqual((sl["old"], sl["new"], sl["samples"]), (160, 119, 10))
        self.assertEqual(sl["evidence"], "p90 of 10 merged tasks in 14 days: 95 body lines")
        self.assertEqual((sg["old"], sg["new"], sg["samples"]), (12, 10, 10))
        self.assertEqual(sg["evidence"], "p90 of 10 merged tasks in 14 days: 8 guarantees")
        self.assertIn("spec_max_lines: moved 160 -> 119", lines[-2])
        self.assertIn("spec_max_guarantees: moved 12 -> 10", lines[-1])

    def test_g3_tasks_that_did_not_merge_or_merged_before_the_window_are_not_samples(self):
        text = self.spec_text(60, 4)
        for status in (Status.ESCALATED, Status.NEEDS_HUMAN, Status.DISCARDED, Status.ERROR):
            for _ in range(5):
                self.merged_task(rounds=4, spec_text=text, status=status)
        for _ in range(5):
            self.merged_task(rounds=4, spec_text=text, merged_at=NOW - 15 * 86400)  # merged 15 days ago
            self.merged_task(rounds=4, spec_text=text, merged_at=None)  # status merged, no merged event
        self.assertEqual(learners._merged(NOW), ([], [], []))
        lines = learners.run(NOW)
        self.assertFalse(any(line.startswith(("round_rail", "spec_max_")) for line in lines), lines)
        self.assertEqual(tunables.audit(), [])

    def test_the_timeout_learners_do_not_round_up(self):
        for _ in range(10):
            self.call("implement", 2000.1)  # 3000.15 rounds to 3000 (not up to 3001); 2000.1 to 2000
        learners.run(NOW)
        self.assertEqual(tunables.value("agent_timeout_s"), 3000)
        self.assertEqual(tunables.value("mentor_after_s"), 2000)
        self.assertNotEqual(tunables.audit("agent_timeout_s")[0]["asked"], 3001)

    def test_a_task_merged_exactly_14_days_ago_is_a_sample_and_one_second_earlier_is_not(self):
        edge = NOW - 14 * 86400
        self.merged_task(rounds=2, merged_at=edge)
        self.merged_task(rounds=3, merged_at=edge - 1)
        self.assertEqual(learners._merged(NOW)[0], [2])

    SENSITIVE = {"ran": True, "reasons": ["sensitive path: x"]}

    def reviewed(self, diff_lines=None, blocking_by: str = "B", extra_review=SENSITIVE, at: float = NOW - 3600):
        """One task with one `reviewed` event: primary reviewer A, extra reviewer B, a blocking finding of
        `blocking_by` and a minor one of the other; `diff_lines` and `extra_review` left out when None."""
        self.n += 1
        tid = f"r{self.n:03d}"
        Task(id=tid, repo="/r", base="main", base_sha="0", mode="local", title=tid, status=Status.MERGED,
             created=at).save()
        findings = [{"severity": "blocking", "reviewer": blocking_by, "detail": "x"},
                    {"severity": "minor", "reviewer": "A" if blocking_by != "A" else "B", "detail": "y"}]
        payload = {"round": 1, "verdict": "request_changes", "reviewers": ["A", "B"], "findings": findings}
        if diff_lines is not None:
            payload["diff_lines"] = diff_lines
        if extra_review is not None:
            payload["extra_review"] = extra_review
        self.ev(tid, at, "reviewed", **payload)

    def test_g2_g5_extra_reviewers_blocking_findings_move_the_risk_limit_to_their_p10(self):
        for d in range(50, 501, 50):  # 10 samples
            self.reviewed(d)
        for d in range(1, 20):
            self.reviewed(d, blocking_by="A")  # only the primary found a blocking issue: no sample
        self.assertEqual(sorted(learners._extra_blocking_diffs(NOW)), list(range(50, 501, 50)))
        lines = learners.run(NOW)
        # p10 = sorted[int(0.1 * 10)] = 100
        self.assertEqual(tunables.value("risk_diff_lines"), 100)
        (r,) = tunables.audit("risk_diff_lines")
        self.assertEqual((r["old"], r["new"], r["samples"]), (200, 100, 10))
        self.assertEqual(r["evidence"], "p10 of 10 diffs with an extra reviewer's blocking finding in 14 days: "
                                        "100 lines")
        self.assertIn(f"risk_diff_lines{learners.MOVED}200 -> 100", lines[-1])

    def test_g1_the_reviewed_event_carries_the_diff_size_and_the_extra_review(self):
        review = {"verdict": "approve", "findings": [], "reviewers": ["A"], "diff_lines": 42}
        state = mock.Mock(rnd={"extra_review": self.SENSITIVE}, n=1, t=mock.Mock(id="tx"))
        with mock.patch.object(task, "_review_round", return_value=review), \
                mock.patch.object(task.tracing, "annotate_round"):
            self.assertIsNone(task._round_review(state))
        (e,) = [e for e in events.for_task("tx") if e.type == "reviewed"]
        self.assertEqual((e.payload["diff_lines"], e.payload["extra_review"]), (42, self.SENSITIVE))

    def test_g3_events_without_diff_lines_are_ignored(self):
        for _ in range(10):
            self.reviewed()
        self.assertEqual(learners._extra_blocking_diffs(NOW), [])
        self.assertFalse(any(line.startswith("risk_diff_lines") for line in learners.run(NOW)))
        self.assertEqual(tunables.value("risk_diff_lines"), 200)

    def test_g5_missing_extra_review_is_not_a_sample(self):
        self.reviewed(100, extra_review=None)
        self.assertEqual(learners._extra_blocking_diffs(NOW), [])

    def test_g5_extra_review_that_did_not_run_is_not_a_sample(self):
        self.reviewed(100, extra_review={"ran": False, "reasons": []})
        self.reviewed(100, extra_review={"ran": False, "reasons": ["sensitive path: x"]})
        self.assertEqual(learners._extra_blocking_diffs(NOW), [])

    def test_g5_a_diff_size_reason_alone_is_not_a_sample(self):
        self.reviewed(300, extra_review={"ran": True, "reasons": ["diff size: 300 added/removed lines (more than 200)"]})
        self.assertEqual(learners._extra_blocking_diffs(NOW), [])

    def test_g5_ran_in_an_earlier_round_alone_is_not_a_sample(self):
        self.reviewed(100, extra_review={"ran": True, "reasons": ["ran in an earlier round"]})
        self.assertEqual(learners._extra_blocking_diffs(NOW), [])

    def test_g5_a_blocking_finding_only_from_the_primarys_second_session_is_not_a_sample(self):
        self.reviewed(100, blocking_by="A#2")
        self.assertEqual(learners._extra_blocking_diffs(NOW), [])

    def test_g6_a_diff_size_reason_beside_an_independent_one_is_a_sample_above_the_limit(self):
        self.reviewed(300, extra_review={"ran": True, "reasons": [
            "diff size: 300 added/removed lines (more than 200)", "sensitive path: x"]})
        self.assertEqual(learners._extra_blocking_diffs(NOW), [300])

    def test_risk_limit_samples_need_the_window_and_enough_of_them(self):
        self.reviewed(100, at=NOW - 15 * 86400)
        self.assertEqual(learners._extra_blocking_diffs(NOW), [])
        for _ in range(tunables.REGISTRY["risk_diff_lines"].min_samples - 1):
            self.reviewed(50)
        need = tunables.REGISTRY["risk_diff_lines"].min_samples
        self.assertIn(f"risk_diff_lines: unchanged ({need - 1} diffs with an extra reviewer's blocking finding in "
                      f"14 days, {need} needed)", learners.run(NOW)[-1])
        self.assertEqual(tunables.value("risk_diff_lines"), 200)

    def test_the_manager_sweep_runs_the_learners_and_says_only_when_something_moved(self):
        err = io.StringIO()
        with mock.patch.object(task, "resting", return_value={}), mock.patch.object(manager, "_recruit"), \
                redirect_stderr(err):
            manager.sweep(NOW, act=True)
        self.assertEqual(err.getvalue(), "")
        for s in range(100, 2001, 100):
            self.call("implement", s)
        with mock.patch.object(task, "resting", return_value={}), mock.patch.object(manager, "_recruit"), \
                redirect_stderr(err):
            manager.sweep(NOW, act=False)  # a dry sweep learns nothing
        self.assertEqual(tunables.audit(), [])
        with mock.patch.object(task, "resting", return_value={}), mock.patch.object(manager, "_recruit"), \
                redirect_stderr(err):
            manager.sweep(NOW, act=True)
        self.assertIn("agent_timeout_s: moved 3600 -> 3000", err.getvalue())

    def test_a_learner_failure_does_not_stop_the_sweep(self):
        err = io.StringIO()
        with mock.patch.object(learners, "run", side_effect=OSError("disk")), mock.patch.object(manager, "_recruit"), \
                redirect_stderr(err):
            self.assertEqual(manager.sweep(NOW, act=True), [])
        self.assertEqual(err.getvalue().strip(), "learners failed: OSError: disk")


if __name__ == "__main__":
    unittest.main()
