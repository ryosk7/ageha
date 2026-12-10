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
