"""The second independent review session while self-review is allowed (D-0064 item 2): task._review_round runs the
same reviewer again in a fresh session with agents.SECOND_LENS, and task._unavailable_reasons forgives a resting
reviewer only when two sessions reviewed."""

import contextlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import agents, fit, registry, reviewers, task  # noqa: E402

APPROVE = {"verdict": "approve", "findings": [], "previous": []}
BLOCK = {"verdict": "request_changes", "previous": [], "findings": [
    {"severity": "blocking", "basis": "spec", "detail": "breaks G1", "evidence": "x", "reproduction": "y",
     "category": "missing-edge-case", "criterion": "G1", "kind": "guarantee"}]}
ON = "2999-01-01T00:00:00+00:00"


def models(**profiles) -> dict:
    return {n: registry._model(n, {"runtime": "claude-code", **p}) for n, p in profiles.items()}


class Case(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.overlay = self.root / "models.local.json"
        self.overlay.write_text("{}")
        env = mock.patch.dict(os.environ, {"AGEHA_MODELS_OVERLAY": str(self.overlay)})
        env.start()
        self.addCleanup(env.stop)
        self.ms = models(a={"family": "f1"}, c={"family": "f2"})

    def self_review(self, on: bool):
        self.overlay.write_text(json.dumps({"self_review_until": ON} if on else {}))


class ReviewRoundTest(Case):
    def round(self, primary: dict, extra_results: dict, *, extra=(), when="risky", risky=False):
        """Run task._review_round with the cast (a, a, a, a); `extra_results` is what review_extra returns, keyed by
        model name, for each call. Returns (merged review, review_extra calls)."""
        cast = fit.Team(self.ms["a"], self.ms["a"], self.ms["a"], self.ms["a"])
        t = mock.Mock(rounds=[], context={}, dir=self.root, base_sha="base", id="t1")
        spec = mock.Mock(visible="spec", guarantees=("G1",), allowed_paths=("x.py",))
        calls = []

        def review_extra(ms, wt, prompt, log_dir, n, scratch, guarantees=(), decision_ids=()):
            calls.append(([m.name for m in ms], prompt, log_dir, n))
            return {m.name: extra_results[m.name] for m in ms}

        with contextlib.ExitStack() as s:
            s.enter_context(mock.patch.object(reviewers, "review_when", return_value=when))
            s.enter_context(mock.patch.object(reviewers, "chosen", return_value=[self.ms[n] for n in extra]))
            s.enter_context(mock.patch.object(reviewers, "review_extra", side_effect=review_extra))
            s.enter_context(mock.patch.object(task.gitutil, "changes", return_value=[]))
            s.enter_context(mock.patch.object(task.gitutil, "diff", return_value=""))
            s.enter_context(mock.patch.object(task.gitutil, "is_clean", return_value=True))
            s.enter_context(mock.patch.object(task, "_base_policy_text", return_value=None))
            s.enter_context(mock.patch.object(task.policy, "risk_reasons", return_value=["risky"] if risky else []))
            s.enter_context(mock.patch.object(task, "_step"))
            s.enter_context(mock.patch.object(task, "_out_of_service", return_value=set(self.resting)))
            s.enter_context(mock.patch.object(agents, "code_review_prompt", return_value="PROMPT"))
            s.enter_context(mock.patch.object(agents, "review_code", return_value=primary))
            review = task._review_round(t, spec, self.root, self.root / "wt", {}, 1, mock.Mock(label="make verify"),
                                        self.root / "scratch", None, self.ms, cast)
        return review, calls

    resting: tuple = ()

    def test_g1_resting_extra_reviewer_gets_a_second_session(self):
        self.self_review(True)
        self.resting = ("c",)
        review, calls = self.round(APPROVE, {"a": APPROVE}, extra=("c",), risky=True)
        self.assertEqual(review["reviewers"], ["a", "a#2"])
        self.assertEqual(review["verdict"], "approve")
        self.assertEqual(review["unavailable"], {"c": task.RESTING})
        self.assertEqual(len(calls), 1)
        names, prompt, log_dir, n = calls[0]
        self.assertEqual(names, ["a"])
        self.assertEqual(prompt, "PROMPT\n\n" + agents.SECOND_LENS)
        self.assertEqual((log_dir, n), (self.root / "logs", 1))

    def test_g1_a_blocking_finding_of_either_session_blocks(self):
        self.self_review(True)
        self.resting = ("c",)
        for primary, second in ((BLOCK, APPROVE), (APPROVE, BLOCK)):
            review, _ = self.round(primary, {"a": second}, extra=("c",), risky=True)
            self.assertEqual(review["verdict"], "request_changes")
            self.assertEqual(review["reviewers"], ["a", "a#2"])
            self.assertEqual([f["reviewer"] for f in review["findings"]], ["a" if primary is BLOCK else "a#2"])

    def test_low_risk_skip_also_gets_a_second_session(self):
        self.self_review(True)
        review, calls = self.round(APPROVE, {"a": APPROVE}, extra=("c",))
        self.assertEqual(review["reviewers"], ["a", "a#2"])
        self.assertEqual([c[0] for c in calls], [["a"]])

    def test_no_extra_reviewer_configured_gets_a_second_session(self):
        self.self_review(True)
        review, calls = self.round(APPROVE, {"a": APPROVE})
        self.assertEqual(review["reviewers"], ["a", "a#2"])

    def test_extra_reviewer_that_reviewed_needs_no_second_session(self):
        self.self_review(True)
        review, calls = self.round(APPROVE, {"c": APPROVE}, extra=("c",), risky=True)
        self.assertEqual(review["reviewers"], ["a", "c"])
        self.assertEqual([c[0] for c in calls], [["c"]])

    def test_g3_without_self_review_no_second_session(self):
        self.self_review(False)
        self.resting = ("c",)
        review, calls = self.round(APPROVE, {}, extra=("c",), risky=True)
        self.assertEqual(review["reviewers"], ["a"])
        self.assertEqual(calls, [])
        review, calls = self.round(APPROVE, {}, extra=("c",))
        self.assertEqual((review["reviewers"], calls), (["a"], []))

    def test_failed_second_session_is_unavailable_and_holds_the_merge(self):
        self.self_review(True)
        self.resting = ("c",)
        review, _ = self.round(APPROVE, {"a": "AgentError: limit"}, extra=("c",), risky=True)
        self.assertEqual(review["reviewers"], ["a"])
        self.assertEqual(review["unavailable"], {"c": task.RESTING, "a#2": "AgentError: limit"})
        t = mock.Mock(team={"implementer": "a"}, rounds=[{"review": review}])
        with mock.patch.object(registry, "load", return_value=self.ms):
            reasons = task._unavailable_reasons(t)
        self.assertEqual(len(reasons), 2)
        self.assertTrue(any("a#2" in r for r in reasons))


class UnavailableReasonsTest(Case):
    def reasons(self, reviewers_: list[str]) -> list[str]:
        t = mock.Mock(team={"implementer": "a"},
                      rounds=[{"review": {"reviewers": reviewers_, "unavailable": {"c": task.RESTING}}}])
        with mock.patch.object(registry, "load", return_value=self.ms):
            return task._unavailable_reasons(t)

    def test_g2_two_sessions_forgive_a_resting_reviewer(self):
        self.self_review(True)
        self.assertEqual(self.reasons(["a", "a#2"]), [])

    def test_g2_one_session_does_not(self):
        self.self_review(True)
        self.assertEqual(len(self.reasons(["a"])), 1)

    def test_without_self_review_two_sessions_do_not(self):
        self.self_review(False)
        self.assertEqual(len(self.reasons(["a", "a#2"])), 1)


if __name__ == "__main__":
    unittest.main()
