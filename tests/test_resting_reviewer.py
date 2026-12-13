"""D-0061: a resting extra reviewer alone does not hold a change another family approved for the person."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentkit import registry, task  # noqa: E402
from agentkit.store import Task  # noqa: E402

MODELS = {n: registry.Model(name=n, runtime="cli", family=f)
          for n, f in {"impl": "one", "same": "one", "other": "two", "extra": "three"}.items()}


def _task(implementer: str, reviewers: list[str], unavailable: dict) -> Task:
    t = Task(id="t1", repo="/r", base="main", base_sha="0" * 40, mode="local", title="x")
    t.team = {"implementer": implementer}
    t.rounds = [{"review": {"reviewers": reviewers, "unavailable": unavailable}}]
    return t


class RestingReviewerTest(unittest.TestCase):
    def reasons(self, implementer: str, reviewers: list[str], why: str) -> list[str]:
        with mock.patch.object(registry, "load", return_value=MODELS):
            return task._unavailable_reasons(_task(implementer, reviewers, {"extra": why}))

    def test_a_resting_extra_reviewer_gives_no_reason_when_another_family_reviewed(self):  # G1
        self.assertEqual(self.reasons("impl", ["other"], task.RESTING), [])

    def test_a_resting_extra_reviewer_still_gives_a_reason_when_only_the_implementers_family_reviewed(self):  # G2
        self.assertEqual(len(self.reasons("impl", ["same"], task.RESTING)), 1)

    def test_a_resting_extra_reviewer_still_gives_a_reason_when_the_implementer_is_unknown(self):  # G2
        self.assertEqual(len(self.reasons("gone", ["other"], task.RESTING)), 1)

    def test_any_other_unavailable_reason_still_gives_a_reason(self):  # G3
        for why in ("rate_limited: quota in this task", "bad output", "not installed",
                    "took the primary review after a re-cast"):
            with self.subTest(why=why):
                r = self.reasons("impl", ["other"], why)
                self.assertEqual(r, [f"configured reviewer extra could not review: {why}"])


if __name__ == "__main__":
    unittest.main()
