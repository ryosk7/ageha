"""The person's temporary opt-in to self-review (registry.self_review_until, fit.team, D-0063)."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import fit, registry, task  # noqa: E402


def models(**profiles) -> dict:
    return {n: registry._model(n, {"runtime": "claude-code", **p}) for n, p in profiles.items()}


class OverlayCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "models.local.json"
        env = mock.patch.dict(os.environ, {"AGEHA_MODELS_OVERLAY": str(self.path)})
        env.start()
        self.addCleanup(env.stop)

    def write(self, **data):
        self.path.write_text(json.dumps(data))


class SelfReviewUntilTest(OverlayCase):
    def test_unset_is_never(self):
        self.write()
        self.assertEqual(registry.self_review_until(), 0.0)
        self.assertFalse(registry.self_review_allowed())

    def test_before_and_after_the_time(self):
        self.write(self_review_until="2026-12-15T23:40:00+00:00")
        at = registry.self_review_until()
        self.assertTrue(registry.self_review_allowed(at - 1))
        self.assertFalse(registry.self_review_allowed(at))

    def test_a_time_without_zone_or_not_a_time_stops(self):
        for raw in ("2026-12-15T23:40:00", "tomorrow", 5):
            self.write(self_review_until=raw)
            with self.assertRaises(SystemExit):
                registry.self_review_until()


class TeamSelfReviewTest(unittest.TestCase):
    def setUp(self):
        self.ms = models(a={"family": "f1", "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3},
                         b={"family": "f2", "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3})

    def test_pinned_self_review_needs_the_opt_in(self):
        roles = {"implement": "a", "review": "a", "contract": "a", "architect": "a"}
        with self.assertRaises(fit.NoModel):
            fit.team(self.ms, roles)
        cast = fit.team(self.ms, roles, self_review=True)
        self.assertEqual({cast.implementer.name, cast.reviewer.name, cast.contract.name, cast.architect.name}, {"a"})

    def test_derived_reviewer_still_avoids_the_implementer(self):
        cast = fit.team(self.ms, {"implement": "a"}, self_review=True)
        self.assertEqual(cast.reviewer.name, "b")


class MentorAndMergeTest(OverlayCase):
    def test_same_model_mentors_only_with_the_opt_in(self):
        ms = models(a={"family": "f1"})
        cast = fit.Team(ms["a"], ms["a"], ms["a"], ms["a"])
        self.write()
        self.assertIsNone(task._mentor_for(cast, ms["a"]))
        self.write(self_review_until="2999-01-01T00:00:00+00:00")
        self.assertEqual(task._mentor_for(cast, ms["a"]).name, "a")

    def test_resting_reviewer_does_not_hold_a_self_reviewed_merge(self):
        ms = models(a={"family": "f1"}, c={"family": "f2"})
        t = mock.Mock(team={"implementer": "a"},
                      rounds=[{"review": {"reviewers": ["a"], "unavailable": {"c": task.RESTING}}}])
        with mock.patch.object(registry, "load", return_value=ms):
            self.write()
            self.assertEqual(len(task._unavailable_reasons(t)), 1)
            self.write(self_review_until="2999-01-01T00:00:00+00:00")
            self.assertEqual(task._unavailable_reasons(t), [])


if __name__ == "__main__":
    unittest.main()
