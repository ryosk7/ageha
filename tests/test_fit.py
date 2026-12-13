"""agentkit/fit.py: decisions follow traits, never names."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import fit, registry, settings  # noqa: E402


def models(**profiles) -> dict:
    return {n: registry._model(n, {"runtime": "claude-code", **p}) for n, p in profiles.items()}


class FitTest(unittest.TestCase):
    def test_implementer_is_the_cheapest_capable_tool_user(self):
        ms = models(big={"tool_use": 3, "reasoning": 3, "cost": 2}, small={"tool_use": 2, "cost": 0},
                    weak={"tool_use": 1, "cost": 0})
        self.assertEqual(fit.implementer(ms).name, "small")

    def test_reviewer_avoids_the_implementers_family_and_prefers_calibration(self):
        ms = models(a={"family": "x", "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 2, "cost": 0},
                    b={"family": "y", "reasoning": 3, "calibration": 2, "structured": 3},
                    c={"family": "z", "reasoning": 3, "calibration": 3, "structured": 3})
        cast = fit.team(ms)
        self.assertEqual(cast.implementer.name, "a")
        self.assertEqual(cast.reviewer.name, "c")   # a is the implementer's family; c is better calibrated than b
        self.assertEqual(cast.contract.name, "a")   # no family to avoid for the contract
        self.assertEqual([m.name for m in fit.second_opinions(ms, cast.reviewer, cast.implementer)], ["b"])

    def test_the_only_reviewer_never_reviews_its_own_work(self):
        ms = models(a={"family": "x", "reasoning": 3, "structured": 2, "tool_use": 2},
                    b={"family": "y", "reasoning": 1, "structured": 2, "tool_use": 1})
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(ms)
        self.assertIn("review", str(ctx.exception))

    def test_the_next_implementer_is_tried_when_the_cheapest_is_the_only_reviewer(self):
        ms = models(A={"family": "x", "cost": 0, "tool_use": 2, "reasoning": 3, "structured": 2},
                    B={"family": "y", "cost": 1, "tool_use": 2, "reasoning": 1, "structured": 2})
        cast = fit.team(ms)
        self.assertEqual((cast.implementer.name, cast.reviewer.name), ("B", "A"))
        cast = fit.team(ms, {"review": "A"})
        self.assertEqual((cast.implementer.name, cast.reviewer.name), ("B", "A"))
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(ms, {"implement": "A", "review": "A"})
        self.assertIn("'A'", str(ctx.exception))
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(ms, {"implement": "A"})  # a pinned implementer is kept; nobody else can review
        self.assertIn("review", str(ctx.exception))

    def test_two_profiles_of_one_model_count_as_one_model(self):
        same = {"runtime": "claude-code", "endpoint": "http://e", "model_id": "m-1", "reasoning": 3,
                "structured": 2, "tool_use": 2}
        ms = models(P={**same, "family": "p"}, Q={**same, "family": "q"},
                    R={**same, "family": "r", "model_id": "m-2"})
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(ms, {"implement": "P", "review": "Q"})
        for part in ("review", "P", "Q", "own work"):
            self.assertIn(part, str(ctx.exception))
        cast = fit.team(ms, {"implement": "P", "review": "R"})
        self.assertEqual((cast.implementer.name, cast.reviewer.name), ("P", "R"))
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team({k: ms[k] for k in ("P", "Q")}, {"implement": "P"})  # Q is P under another name
        self.assertIn("review", str(ctx.exception))
        unset = models(P={**same, "family": "p", "model_id": ""}, Q={**same, "family": "q", "model_id": ""})
        cast = fit.team(unset, {"implement": "P", "review": "Q"})  # runtime defaults: the name alone decides
        self.assertEqual((cast.implementer.name, cast.reviewer.name), ("P", "Q"))

    def test_the_cheapest_implementer_never_reviews_itself_under_another_profile(self):
        same = {"runtime": "claude-code", "endpoint": "http://e", "model_id": "m-1", "reasoning": 3,
                "structured": 2, "tool_use": 2, "cost": 0}
        ms = models(P={**same, "family": "p"}, Q={**same, "family": "q"},
                    C={"family": "c", "tool_use": 2, "reasoning": 1, "cost": 1})
        cast = fit.team(ms)
        self.assertEqual(cast.implementer.name, "C")
        self.assertIn(cast.reviewer.name, ("P", "Q"))

    def test_the_first_role_that_cannot_be_filled_in_resolution_order_is_reported(self):
        ms = models(A={"family": "x", "tool_use": 2, "reasoning": 1, "structured": 2})
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(ms, {"implement": "A"})  # the contract reviewer is resolved before the code reviewer
        self.assertIn("role contract", str(ctx.exception))
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(ms)  # choosing the implementer fails first
        self.assertIn("besides the implementer", str(ctx.exception))

    def test_a_pinned_reviewer_is_never_the_implementer(self):
        ms = models(a={"family": "x", "cost": 0, "tool_use": 2, "reasoning": 3, "structured": 2},
                    b={"family": "y", "cost": 1, "tool_use": 2, "reasoning": 1, "structured": 2},
                    c={"family": "z", "cost": 2, "tool_use": 1, "reasoning": 3, "structured": 2})
        self.assertEqual(fit.team(ms).implementer.name, "a")  # unpinned: the cheapest implementer
        cast = fit.team(ms, {"review": "a"})
        self.assertEqual((cast.implementer.name, cast.reviewer.name), ("b", "a"))

    def test_casts_with_distinct_implementer_and_reviewer_are_unchanged(self):
        # a is the cheapest implementer and can review too; b and c can review as well
        ms = models(a={"family": "x", "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 2, "cost": 0},
                    b={"family": "y", "reasoning": 3, "calibration": 2, "structured": 3},
                    c={"family": "z", "reasoning": 3, "calibration": 3, "structured": 3})
        cast = fit.team(ms)
        self.assertEqual((cast.implementer.name, cast.reviewer.name), ("a", "c"))
        cast = fit.team(ms, {"review": "b"})
        self.assertEqual((cast.implementer.name, cast.reviewer.name), ("a", "b"))

    def test_renaming_a_model_changes_nothing_but_its_name(self):
        ms = models(one={"tool_use": 2, "cost": 0}, two={"reasoning": 3, "structured": 3, "tool_use": 3, "cost": 2})
        renamed = models(zzz={"tool_use": 2, "cost": 0}, aaa={"reasoning": 3, "structured": 3, "tool_use": 3, "cost": 2})
        self.assertEqual((fit.team(ms).implementer.name, fit.team(ms).reviewer.name), ("one", "two"))
        self.assertEqual((fit.team(renamed).implementer.name, fit.team(renamed).reviewer.name), ("zzz", "aaa"))

    def test_settings_follow_traits(self):
        ms = models(r={"thinking_runaway": True, "max_output_tokens": 16384, "good_diff_lines": 300, "concurrency": 2},
                    s={"max_output_tokens": 32000})
        self.assertEqual(fit.settings(ms["r"], "implement").thinking_budget, 4096)
        self.assertEqual(fit.settings(ms["r"], "implement").diff_limit, 300)
        self.assertEqual(fit.settings(ms["r"], "review").diff_limit, 0)
        self.assertEqual(fit.settings(ms["s"], "implement").thinking_budget, 0)
        self.assertEqual(fit.parallel_attempts(ms["r"], 4), 2)

    def test_council_takes_the_best_of_each_family_and_private_keeps_data_here(self):
        ms = models(a1={"family": "a", "reasoning": 3, "structured": 3}, a2={"family": "a", "reasoning": 2, "structured": 3},
                    b={"family": "b", "reasoning": 2, "structured": 2, "egress": False},
                    c={"family": "c", "reasoning": 1, "structured": 3})
        self.assertEqual({m.name for m in fit.council(ms)}, {"a1", "b"})
        self.assertEqual([m.name for m in fit.council(ms, private=True)], ["b"])

    def test_no_capable_model_is_a_clear_error(self):
        with self.assertRaises(fit.NoModel):
            fit.implementer(models(x={"tool_use": 1}))


class ProfilesTest(unittest.TestCase):
    """The shipped models.json and the overlay mechanism."""

    def test_overlay_adds_connection_values_and_can_disable_a_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            overlay = Path(tmp) / "o.json"
            overlay.write_text(json.dumps({"models": {"claude": {"model_id": "m-1", "aliases": ["c1"]},
                                                      "codex": {"disabled": True}}, "squash_trailer": "T: x"}))
            env = {"AGEHA_REGISTRY": str(HERE / "models.test.json"), "AGEHA_MODELS_OVERLAY": str(overlay),
                   "AGEHA_SETTINGS_DIR": tmp}
            with mock.patch.dict(os.environ, env):
                ms = registry.load()
                self.assertEqual(ms["claude"].model_id, "m-1")
                self.assertNotIn("codex", ms)
                self.assertEqual(registry.aliases(), {"c1": "claude"})
                self.assertEqual(settings.get("extra_trailer"), "T: x")  # its older place is still read

    def test_shipped_profiles_give_a_complete_team(self):
        with mock.patch.dict(os.environ, {"AGEHA_REGISTRY": str(HERE.parent / "models.json"),
                                          "AGEHA_MODELS_OVERLAY": "/nonexistent"}):
            ms = registry.load()
        cast = fit.team(ms)
        self.assertNotEqual(cast.implementer.family, cast.reviewer.family)
        self.assertGreaterEqual(len(fit.council(ms)), 2)


if __name__ == "__main__":
    unittest.main()
