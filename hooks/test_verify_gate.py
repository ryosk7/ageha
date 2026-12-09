"""Tests for verify_gate.py. Run: python3 -m unittest discover -s ~/.config/agents/hooks"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).with_name("verify_gate.py")


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.repo = base / "repo"
        self.repo.mkdir()
        self.state = base / "state"
        self.env = {**os.environ, "AGENT_VERIFY_STATE_DIR": str(self.state),
                    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        self.git("init", "-q")
        (self.repo / ".gitignore").write_text("counter\n")
        self.make("verify:\n\t@echo run >> counter\n\t@test ! -e FAIL || (echo boom; exit 1)\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, env=self.env)

    def make(self, text):
        (self.repo / "Makefile").write_text(text)

    def hook(self, event, session="s1", cwd=None):
        p = subprocess.run([sys.executable, str(HOOK)], capture_output=True, text=True, env=self.env,
                           input=json.dumps({"hook_event_name": event, "session_id": session,
                                             "cwd": str(cwd or self.repo)}))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else {}

    def runs(self):
        c = self.repo / "counter"
        return len(c.read_text().splitlines()) if c.exists() else 0

    def test_outside_git_is_noop(self):
        self.assertEqual(self.hook("Stop", cwd=self.tmp.name), {})

    def test_unchanged_tree_is_not_verified(self):
        self.hook("SessionStart")
        self.assertEqual(self.hook("Stop"), {})
        self.assertEqual(self.runs(), 0)

    def test_change_that_passes_allows_stop_and_is_cached(self):
        self.hook("SessionStart")
        (self.repo / "a.txt").write_text("x")
        self.assertEqual(self.hook("Stop"), {})
        self.assertEqual(self.hook("Stop"), {})
        self.assertEqual(self.runs(), 1)

    def test_failure_blocks_with_output(self):
        self.hook("SessionStart")
        (self.repo / "FAIL").write_text("")
        out = self.hook("Stop")
        self.assertEqual(out["decision"], "block")
        self.assertIn("boom", out["reason"])

    def test_block_cap_then_warns(self):
        self.hook("SessionStart")
        (self.repo / "FAIL").write_text("")
        for _ in range(3):
            self.assertEqual(self.hook("Stop")["decision"], "block")
        out = self.hook("Stop")
        self.assertNotIn("decision", out)
        self.assertIn("NOT verified", out["systemMessage"])

    def test_fix_after_failure_passes(self):
        self.hook("SessionStart")
        (self.repo / "FAIL").write_text("")
        self.assertEqual(self.hook("Stop")["decision"], "block")
        (self.repo / "FAIL").unlink()
        (self.repo / "a.txt").write_text("x")
        self.assertEqual(self.hook("Stop"), {})

    def test_preexisting_dirty_tree_not_gated_until_session_changes_it(self):
        (self.repo / "FAIL").write_text("")  # dirty before the session started
        self.hook("SessionStart")
        self.assertEqual(self.hook("Stop"), {})
        (self.repo / "b.txt").write_text("y")
        self.assertEqual(self.hook("Stop")["decision"], "block")

    def test_committed_change_without_baseline_compares_to_head(self):
        (self.repo / "a.txt").write_text("x")  # no SessionStart recorded
        self.assertEqual(self.hook("Stop", session="other"), {})
        self.assertEqual(self.runs(), 1)

    def test_no_entrypoint_is_noop(self):
        self.make("build:\n\ttrue\n")
        (self.repo / "FAIL").write_text("")
        self.assertEqual(self.hook("Stop"), {})

    def test_package_json_entrypoint(self):
        (self.repo / "Makefile").unlink()
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"verify": "exit 3"}}))
        out = self.hook("Stop")
        self.assertEqual(out["decision"], "block")
        self.assertIn("npm run verify", out["reason"])

    def test_variable_named_verify_is_not_a_target(self):
        self.make("verify := yes\n")
        (self.repo / "FAIL").write_text("")
        self.assertEqual(self.hook("Stop"), {})


if __name__ == "__main__":
    unittest.main()
