"""The regression-suite runner itself: a wrong expectation must fail (the suite is not a rubber stamp)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class EvalRunnerTest(unittest.TestCase):
    def run_cases(self, cases: dict) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            for name, case in cases.items():
                (Path(tmp) / f"{name}.json").write_text(json.dumps(case))
            return subprocess.run([str(ROOT / "bin" / "ageha"), "eval"], capture_output=True, text=True,
                                  env={**os.environ, "AGEHA_EVALS_DIR": tmp}, timeout=300)

    def test_wrong_expectation_fails_with_detail(self):
        p = self.run_cases({"good": {"incident": "x", "files": {"implement-1.sh": "echo '# x' >> calc.py\n"},
                                     "expect": {"status": "merged", "rounds": 1}},
                            "bad": {"incident": "x", "files": {"implement-1.sh": "echo '# x' >> calc.py\n"},
                                    "expect": {"status": "escalated"}}})
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("OK  good", p.stdout)
        self.assertIn("NG  bad: status: expected 'escalated', got 'merged'", p.stdout)
        self.assertIn("1/2", p.stdout)

    def test_evals_are_a_judge_path(self):
        sys.path.insert(0, str(ROOT))
        from agentkit import policy
        self.assertTrue(policy.match("evals/cases/x.json", policy.JUDGE_GLOBS))


if __name__ == "__main__":
    unittest.main()
