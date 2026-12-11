"""Spec amendments inside a task (roadmap lifecycle/S1): what an architect may change, and grounding."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentkit import spec  # noqa: E402

RAW = ("---\ntitle: Add div\nallowed_paths:\n  - calc.py\nacceptance:\n  - 'true'\nroadmap: process/S1\n---\n\n"
       "## Goal\nCallers can divide.\nIntegers only.\n\n## Guarantees\n- G1: div(4, 2) == 2\n\n## Must not\n"
       "- Change add.\n")


class AmendTest(unittest.TestCase):
    def setUp(self):
        self.old = spec.parse(RAW)

    def test_front_matter_other_than_allowed_paths_is_kept(self):
        new = spec.amend(self.old, ["calc.py", "test_calc.py"], self.old.body + "\n## Out of scope\nFloats.\n")
        self.assertEqual((new.title, new.acceptance, new.roadmap), (self.old.title, ("true",), "process/S1"))
        self.assertEqual(new.allowed_paths, ("calc.py", "test_calc.py"))
        self.assertEqual(spec.amendment_problems(self.old, new), [])

    def test_adding_lines_to_kept_sections_is_fine(self):
        body = self.old.body.replace("Integers only.\n", "Integers  only.\nFast too.\n")
        self.assertEqual(spec.amendment_problems(self.old, spec.amend(self.old, ["calc.py"], body)), [])

    def test_changing_a_kept_line_is_a_problem_even_when_its_text_survives(self):
        body = self.old.body.replace("Callers can divide.", "Never: Callers can divide.")
        problems = spec.amendment_problems(self.old, spec.amend(self.old, ["calc.py"], body))
        self.assertEqual(problems, ["'## Goal' lost: Callers can divide."])
        body = self.old.body.replace("Callers can divide.\nIntegers only.", "Callers can divide. Integers only.")
        self.assertEqual(len(spec.amendment_problems(self.old, spec.amend(self.old, ["calc.py"], body))), 2)

    def test_personal_ids_are_recognised(self):
        self.assertTrue(spec.cites_personal('{"how": "see P-0042"}'))
        self.assertFalse(spec.cites_personal("D-0042 and AP-00421"))

    def test_removing_from_a_kept_section_or_a_guarantee_is_a_problem(self):
        body = self.old.body.replace("Integers only.\n", "").replace("- Change add.\n", "")
        problems = spec.amendment_problems(self.old, spec.amend(self.old, ["calc.py"], body))
        self.assertEqual(problems, ["'## Goal' lost: Integers only.", "'## Must not' lost: - Change add."])
        body = self.old.body.replace("- G1: div(4, 2) == 2", "- G2: div(4, 2) == 2")
        problems = spec.amendment_problems(self.old, spec.amend(self.old, ["calc.py"], body))
        self.assertIn("guarantees removed: G1", problems)

    def test_an_invalid_amendment_raises(self):
        with self.assertRaises(spec.SpecError):
            spec.amend(self.old, [], self.old.body)
        with self.assertRaises(spec.SpecError):
            spec.amend(self.old, ["calc.py"], "  ")

    def test_grounded_needs_a_real_quote_of_some_length(self):
        self.assertTrue(spec.grounded("Callers  can\ndivide", self.old.body))
        self.assertFalse(spec.grounded("divide", self.old.body))  # too short to tie to one place
        self.assertFalse(spec.grounded("Callers can multiply", self.old.body))


if __name__ == "__main__":
    unittest.main()
