"""agentkit/observe.py: suggestions need evidence that can mean something."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentkit import observe, registry  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402


def task(**kw) -> Task:
    t = Task(id="t", repo="r", base="main", base_sha="0" * 40, mode="local", title="x")
    for k, v in kw.items():
        setattr(t, k, v)
    return t


def finding(reviewer: str, *, rule: bool = True, downgraded: bool = False) -> dict:
    f = {"severity": "minor" if downgraded else "blocking", "reviewer": reviewer, "summary": "s"}
    if rule:
        f["reproduction"] = "" if downgraded else "run it"
    if downgraded:
        f["downgraded"] = "blocking needs a reproduction"
    return f


MODELS = {"rev": registry._model("rev", {"runtime": "claude-code", "calibration": 2, "structured": 3}),
          "imp": registry._model("imp", {"runtime": "claude-code", "good_diff_lines": 300})}


class ObserveTest(unittest.TestCase):
    def test_calibration_counts_only_findings_made_under_the_reproduction_rule(self):
        old = [finding("rev", rule=False) for _ in range(10)]
        t = task(rounds=[{"review": {"reviewers": ["rev"], "findings": old}}])
        self.assertEqual(observe.suggest(MODELS, observe.collect([t], {})), [])
        new = [finding("rev", downgraded=True) for _ in range(4)] + [finding("rev") for _ in range(2)]
        t = task(rounds=[{"review": {"reviewers": ["rev"], "findings": new}}])
        [s] = observe.suggest(MODELS, observe.collect([t], {}))
        self.assertEqual((s.model, s.trait, s.proposed), ("rev", "calibration", 1))

    def test_unavailable_reviews_lower_structured(self):
        rounds = [{"review": {"reviewers": [], "findings": [], "unavailable": {"rev": "bad schema"}}}] * 3
        [s] = observe.suggest(MODELS, observe.collect([task(rounds=rounds)], {}))
        self.assertEqual((s.trait, s.proposed), ("structured", 2))

    def test_size_limit_moves_only_on_repeated_evidence_and_history_names_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            def stuck(lines: int) -> Task:
                patch = Path(tmp) / f"{lines}.patch"
                patch.write_text("\n".join(["+x"] * lines))
                return task(status=Status.ESCALATED, stop_reason="not_fixed", final_patch=str(patch),
                            rounds=[{"round": 1}, {"round": 2}])
            one = observe.collect([stuck(40)], {"history_implementer": "imp"})
            self.assertEqual(observe.suggest(MODELS, one), [])
            two = observe.collect([stuck(40), stuck(60)], {"history_implementer": "imp"})
            [s] = observe.suggest(MODELS, two)
            self.assertEqual((s.model, s.trait, s.proposed), ("imp", "good_diff_lines", 60))
            self.assertIn("not the spec or the harness", s.evidence)


if __name__ == "__main__":
    unittest.main()
