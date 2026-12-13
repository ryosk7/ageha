"""Roadmap process/S12 (D-0060 items 2 and 3): a blocking contract issue names a scenario a real caller produces,
and the purpose check asks whether the task moves its step forward."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentkit import roadmap  # noqa: E402
from agentkit.agents import normalize_contract, render_issues  # noqa: E402

SPEC = "## Goal\nAdd div(a, b) for integers.\n"
QUOTE = "Add div(a, b) for integers."
SCENARIO = "a caller runs div(4, 0) and the spec says nothing about what happens"


def issue(kind: str, **extra) -> dict:
    return {"kind": kind, "criterion": "Goal", "quote": QUOTE, "detail": "d", **extra}


class ScenarioGateTest(unittest.TestCase):
    KINDS = ("untestable", "contradictory", "missing_for_goal")

    def test_with_a_scenario_each_kind_blocks(self):  # G2
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                r = normalize_contract({"issues": [issue(kind, scenario=SCENARIO)]}, spec_text=SPEC)
                self.assertEqual((r["agree"], r["issues"], r["advice"]), (False, [f"{kind}: Goal: d"], []))

    def test_without_a_scenario_each_kind_is_advice(self):  # G1
        for kind in self.KINDS:
            for extra in ({}, {"scenario": ""}, {"scenario": "  \n"}):
                with self.subTest(kind=kind, extra=extra):
                    r = normalize_contract({"issues": [issue(kind, **extra)]}, spec_text=SPEC)
                    self.assertEqual(r, {"agree": True, "issues": [], "advice": [f"{kind}: Goal: d"],
                                         "findings": []})

    def test_decision_conflict_unsafe_and_legacy_need_no_scenario(self):  # G3
        r = normalize_contract({"issues": [
            {"kind": "decision_conflict", "criterion": "D-0001", "quote": QUOTE, "detail": "x"},
            {"kind": "unsafe", "criterion": "Goal", "quote": QUOTE, "detail": "y"},
            "legacy issue"]}, decision_ids=("D-0001",), spec_text=SPEC)
        self.assertEqual(r["issues"], ["decision_conflict: D-0001: x", "unsafe: Goal: y", "legacy issue"])
        self.assertEqual([f["scenario"] for f in r["findings"]], ["", "", ""])


class ScenarioReachesTheArchitectTest(unittest.TestCase):  # G6
    def test_a_blocking_finding_keeps_its_scenario_and_renders_it(self):
        r = normalize_contract({"issues": [issue("missing_for_goal", scenario=f"  {SCENARIO} ")]}, spec_text=SPEC)
        finding = r["findings"][0]
        self.assertEqual(finding["scenario"], SCENARIO)
        text = render_issues([{**finding, "id": "C1"}])
        self.assertIn(SCENARIO, text)
        self.assertEqual(text, f"C1. missing_for_goal: Goal: d (quote: {QUOTE!r}) (scenario: {SCENARIO!r})")

    def test_a_finding_without_a_scenario_key_renders_as_before(self):
        old = {"id": "C1", "kind": "untestable", "criterion": "AC1", "quote": "q", "detail": "d"}
        self.assertEqual(render_issues([old]), "C1. untestable: AC1: d (quote: 'q')")


class PurposeCheckTest(unittest.TestCase):
    def test_the_brief_says_a_task_need_not_complete_its_step(self):
        r = roadmap.Roadmap("process", "g", (roadmap.Step("S1", "t", "todo", "p"),))
        text = roadmap.prompt_section(r, "S1")
        self.assertIn("a task serves the step when it moves the step forward; it need not complete the step.",
                      text)


if __name__ == "__main__":
    unittest.main()
