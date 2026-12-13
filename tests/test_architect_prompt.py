"""Roadmap process/S12 (D-0060 item 1): the architect cuts before it adds."""

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit.agents import ARCHITECT_PROMPT  # noqa: E402


class ArchitectPromptTest(unittest.TestCase):
    def setUp(self):
        self.text = ARCHITECT_PROMPT.format(brief="", issues="I", spec="S")

    def test_the_steps_come_in_order_before_any_addition(self):  # G1
        steps = ["(1) Cut first:", "or by declaring a case out of scope (`## Out of scope`)",
                 "(2) Narrow the work:", "(3) Fix allowed_paths.", "(4) Make an existing statement",
                 "Add a new guarantee or a new item only when the Goal cannot be met otherwise."]
        positions = [self.text.find(step) for step in steps]
        self.assertNotIn(-1, positions)
        self.assertEqual(positions, sorted(positions))

    def test_the_size_sentence_is_present(self):
        self.assertIn("- Keep the spec small: the amended body must stay within the size limits (guarantees and body "
                      "lines); an\n  amendment over them is refused.\n", self.text)
        self.assertNotIn("goes back to chief", self.text)

    def test_the_kept_sections_rule_is_still_present(self):  # G2
        self.assertIn("- Keep the purpose: in `## Goal`, `## Guarantees` and `## Must not`, keep every existing line "
                      "exactly as it is\n  and add new lines only", self.text)

    def test_the_converge_substring_stays_on_one_line(self):  # G4
        line = "or by declaring a case out of scope (`## Out of scope`) when the Goal does not need it."
        self.assertTrue(any(line in row for row in self.text.splitlines()))


if __name__ == "__main__":
    unittest.main()
