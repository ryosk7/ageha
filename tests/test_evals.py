"""The regression-suite runner itself: a wrong expectation must fail (the suite is not a rubber stamp)."""

import json
import os
import subprocess
import sys
import tempfile
import time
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

    def test_probe_repo_starts_green_and_the_probe_asks_for_real_work(self):
        sys.path.insert(0, str(ROOT))
        from agentkit import evals
        with tempfile.TemporaryDirectory() as tmp:
            repo = evals._probe_repo(Path(tmp) / "probe")
            self.assertEqual(subprocess.run(["make", "-s", "verify"], cwd=repo, capture_output=True).returncode, 0)
            spec = evals.PROBE.read_text()
            acceptance = spec.split("acceptance:\n  - ", 1)[1].split("\n", 1)[0]
            self.assertNotEqual(subprocess.run(acceptance, shell=True, cwd=repo, capture_output=True).returncode, 0)

    def test_probe_repo_commits_with_no_host_identity(self):
        # G5: the commit carries its own identity, so the probe repository builds with HOME at an empty
        # temp dir and no GIT_* identity variables; and it is never signed, so an inherited signing policy whose
        # key cannot be used does not stop it either.
        sys.path.insert(0, str(ROOT))
        from unittest import mock
        from agentkit import evals
        for signing in (False, True):
            with self.subTest(signing=signing), tempfile.TemporaryDirectory() as home, \
                    tempfile.TemporaryDirectory() as tmp:
                env = {k: v for k, v in os.environ.items()
                       if not k.startswith("GIT_") and k not in ("EMAIL", "XDG_CONFIG_HOME")}
                env.update({"HOME": home, "GIT_CONFIG_NOSYSTEM": "1"})
                if signing:
                    (Path(home) / ".gitconfig").write_text("[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = false\n")
                with mock.patch.dict(os.environ, env, clear=True):
                    repo = evals._probe_repo(Path(tmp) / "probe")
                head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                                      text=True, env=env)
                self.assertEqual(head.returncode, 0, head.stderr)

    def test_verify_recipe_unsets_the_caller_variables_first(self):
        # G4: the calling pipeline's report file and tab never reach the tests that spawn bin/ageha.
        recipe = (ROOT / "Makefile").read_text().split("\nverify:\n", 1)[1].split("\n", 1)[0]
        self.assertTrue(recipe.lstrip("\t").startswith("set -eu; unset AGEHA_REPORT AGEHA_IN_TAB AGEHA_CALLER_PID;"),
                        recipe)
        dry = subprocess.run(["make", "--no-print-directory", "-n", "verify"], cwd=ROOT, capture_output=True,
                             text=True, env={**os.environ, "AGEHA_REPORT": "/nonexistent/x.json"})
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("set -eu; unset AGEHA_REPORT AGEHA_IN_TAB AGEHA_CALLER_PID;", dry.stdout)

    def history_output(self, history: Path, content: str | None) -> tuple[int, list[str]]:
        """Run evals.main(["--history"]) with HISTORY patched to `history`; return (rc, printed lines)."""
        sys.path.insert(0, str(ROOT))
        import contextlib
        import io
        from unittest import mock
        from agentkit import evals
        if content is not None:
            history.write_text(content)
        buf = io.StringIO()
        with mock.patch.object(evals, "HISTORY", history), contextlib.redirect_stdout(buf):
            rc = evals.main(["--history"])
        return rc, buf.getvalue().splitlines()

    def test_history_prints_recorded_runs_newest_last(self):
        ts1, ts2 = 1765500000.0, 1765507200.0
        rows = ({"ts": ts1, "spec": "s1", "k": 3, "statuses": ["merged", "merged", "escalated"], "pass": False,
                 "team": {"implementer": "impl", "contract": "ct", "reviewer": "rev"}},
                {"ts": ts2, "spec": "s2", "k": 2, "statuses": ["merged", "merged"], "pass": True,
                 "team": {"implementer": "impl", "contract": "ct", "reviewer": "rev"}})
        with tempfile.TemporaryDirectory() as tmp:
            rc, lines = self.history_output(Path(tmp) / "pass-k.jsonl", "".join(json.dumps(r) + "\n" for r in rows))
        self.assertEqual(rc, 0)
        self.assertEqual(len(lines), 2)
        self.assertIn(time.strftime("%Y-%m-%d %H:%M", time.localtime(ts1)), lines[0])
        self.assertIn("pass^3: failed (2/3)", lines[0])
        self.assertIn("impl", lines[0])
        self.assertIn("rev", lines[0])
        self.assertIn(time.strftime("%Y-%m-%d %H:%M", time.localtime(ts2)), lines[1])
        self.assertIn("pass^2: passed (2/2)", lines[1])

    def test_history_with_no_file_or_no_valid_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, lines = self.history_output(Path(tmp) / "missing" / "pass-k.jsonl", None)
            self.assertEqual(rc, 0)
            self.assertEqual(lines, ["No records yet."])
            rc, lines = self.history_output(Path(tmp) / "empty.jsonl", "")
            self.assertEqual(rc, 0)
            self.assertEqual(lines, ["No records yet."])
            rc, lines = self.history_output(Path(tmp) / "invalid.jsonl", "not json\n")
            self.assertEqual(rc, 0)
            self.assertEqual(lines, ["No records yet."])

    def test_history_skips_invalid_lines(self):
        row = {"ts": 1765500000.0, "spec": "s", "k": 3, "statuses": ["merged", "merged", "merged"], "pass": True,
               "team": {"implementer": "impl", "contract": "ct", "reviewer": "rev"}}
        with tempfile.TemporaryDirectory() as tmp:
            rc, lines = self.history_output(Path(tmp) / "pass-k.jsonl", "not json\n" + json.dumps(row) + "\n\n")
        self.assertEqual(rc, 0)
        self.assertEqual(len(lines), 1)
        self.assertIn("pass^3: passed (3/3)", lines[0])
        self.assertIn("impl", lines[0])
        self.assertIn("rev", lines[0])

    def test_every_real_run_is_recorded_with_the_cast(self):
        sys.path.insert(0, str(ROOT))
        from unittest import mock
        from agentkit import evals
        with tempfile.TemporaryDirectory() as tmp:
            history = Path(tmp) / "pass-k.jsonl"
            env = {"AGEHA_REGISTRY": str(ROOT / "tests" / "models.test.json"),
                   "AGEHA_MODELS_OVERLAY": str(Path(tmp) / "none.json")}
            with mock.patch.object(evals, "HISTORY", history), mock.patch.dict(os.environ, env):
                evals.record(evals.PROBE, 2, ["merged", "escalated"])
            [row] = [json.loads(ln) for ln in history.read_text().splitlines()]
            self.assertEqual((row["k"], row["pass"], row["team"]["implementer"]), (2, False, "impl"))


if __name__ == "__main__":
    unittest.main()
