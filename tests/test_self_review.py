"""The person's temporary opt-in to self-review (registry.self_review_until, fit.team, D-0063)."""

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
from agentkit import fit, registry, task  # noqa: E402
from agentkit.runtimes import AgentError  # noqa: E402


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


ABLE = {"reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3}


class IndependenceTest(OverlayCase):
    def test_unset_is_model(self):
        self.write()
        self.assertEqual(registry.independence(), "model")
        self.assertFalse(registry.self_review_allowed())

    def test_session_allows_self_review_whatever_the_time(self):
        self.write(independence="session", self_review_until="2000-01-01T00:00:00+00:00")
        self.assertEqual(registry.independence(), "session")
        self.assertTrue(registry.self_review_allowed())
        self.assertTrue(registry.self_review_allowed(4e9))

    def test_model_keeps_the_time_rule(self):
        self.write(independence="model", self_review_until="2026-12-15T23:40:00+00:00")
        at = registry.self_review_until()
        self.assertTrue(registry.self_review_allowed(at - 1))
        self.assertFalse(registry.self_review_allowed(at))

    def test_any_other_value_stops_naming_it(self):
        for raw in ("other", True, 5, None, ["session"]):
            self.write(independence=raw)
            with self.assertRaises(SystemExit) as cm:
                registry.independence()
            self.assertIn(repr(raw), str(cm.exception))
            with self.assertRaises(SystemExit):
                registry.self_review_allowed()

    def test_one_model_in_service_gets_a_full_cast_from_the_overlay(self):
        base = json.loads(registry.registry_path().read_text())["models"]
        local = {n: {"disabled": True} for n in base}
        local["solo"] = {"runtime": "claude-code", "family": "fs", **ABLE}
        self.write(models=local, independence="session")
        cast = fit.team(registry.load(), registry.roles(), self_review=registry.self_review_allowed())
        self.assertEqual({cast.implementer.name, cast.contract.name, cast.reviewer.name, cast.architect.name},
                         {"solo"})
        self.write(models=local)
        with self.assertRaises(fit.NoModel):
            fit.team(registry.load(), registry.roles(), self_review=registry.self_review_allowed())


class DerivedSelfReviewTest(unittest.TestCase):
    def test_one_able_model_takes_every_role(self):
        ms = models(a={"family": "f1", **ABLE})
        cast = fit.team(ms, self_review=True)
        self.assertEqual({cast.implementer.name, cast.contract.name, cast.reviewer.name, cast.architect.name},
                         {"a"})
        with self.assertRaises(fit.NoModel):
            fit.team(ms)

    def test_two_models_still_split_the_roles(self):
        ms = models(a={"family": "f1", **ABLE}, b={"family": "f2", **ABLE})
        for self_review in (False, True):
            cast = fit.team(ms, self_review=self_review)
            self.assertNotEqual(cast.reviewer.name, cast.implementer.name)
            self.assertNotEqual(cast.architect.name, cast.contract.name)

    def test_an_implementer_that_cannot_review_leaves_the_review_to_another(self):
        # cheap only implements; a can do both: a reviews cheap's work as without self-review
        ms = models(cheap={"family": "f0", "tool_use": 3, "cost": 0},
                    a={"family": "f1", **ABLE, "cost": 5})
        cast = fit.team(ms, self_review=True)
        self.assertEqual((cast.implementer.name, cast.reviewer.name), ("cheap", "a"))

    def test_no_model_able_to_review_is_still_no_model(self):
        ms = models(a={"family": "f1", "tool_use": 3})
        with self.assertRaises(fit.NoModel):
            fit.team(ms, self_review=True)

    def test_pinned_implementer_reviews_itself_only_when_no_other_can(self):
        ms = models(a={"family": "f1", **ABLE}, w={"family": "f2", "tool_use": 3})
        self.assertEqual(fit.team(ms, {"implement": "a"}, self_review=True).reviewer.name, "a")
        with self.assertRaises(fit.NoModel):
            fit.team(ms, {"implement": "a"})


class RecastAuthorTest(OverlayCase):
    def recast(self):
        ms = models(a={"family": "f1", **ABLE}, c={"family": "f2", **ABLE})
        cast = fit.Team(ms["a"], ms["c"], ms["c"], ms["a"])
        t = mock.Mock(id="T-1", context={"amended_by": ["a"]})
        with mock.patch.object(registry, "load", return_value=ms), \
                mock.patch.object(task, "resting", return_value={}), \
                mock.patch.object(task.queue, "lock", return_value=contextlib.nullcontext()), \
                mock.patch.object(task.queue, "busy_models", return_value=set()), \
                mock.patch.object(task.events, "append"), mock.patch.object(task, "_say"):
            ok = task._recast(t, cast, "contract", AgentError("down", "unavailable"))
        return ok, cast

    def test_an_author_judges_its_amendment_only_with_self_review(self):
        self.write()
        ok, cast = self.recast()
        self.assertFalse(ok)
        self.assertEqual(cast.contract.name, "c")
        self.write(independence="session")
        ok, cast = self.recast()
        self.assertTrue(ok)
        self.assertEqual(cast.contract.name, "a")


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
                      rounds=[{"review": {"reviewers": ["a", "a#2"], "unavailable": {"c": task.RESTING}}}])
        with mock.patch.object(registry, "load", return_value=ms):
            self.write()
            self.assertEqual(len(task._unavailable_reasons(t)), 1)
            self.write(self_review_until="2999-01-01T00:00:00+00:00")
            self.assertEqual(task._unavailable_reasons(t), [])


if __name__ == "__main__":
    unittest.main()
