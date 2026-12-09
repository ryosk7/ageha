"""Tests for delegate_gate.py. Run: python3 -m unittest discover -s ~/.config/agents/hooks"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).with_name("delegate_gate.py")


class DelegateGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.env = {k: v for k, v in os.environ.items() if k != "CLAUDE_DIRECT_EDIT"}

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, tool, path, env=None, key="file_path"):
        p = subprocess.run([sys.executable, str(HOOK)], capture_output=True, text=True, env=env or self.env,
                           input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool,
                                             "cwd": str(self.repo), "tool_input": {key: str(path)}}))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else {}

    def assert_denied(self, out):
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("agent-task run", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_code_in_repo_denied_for_each_edit_tool(self):
        for tool in ("Edit", "Write", "MultiEdit"):
            self.assert_denied(self.run_hook(tool, self.repo / "src/app.py"))

    def test_notebook_in_repo_denied(self):
        self.assert_denied(self.run_hook("NotebookEdit", self.repo / "a.ipynb", key="notebook_path"))

    def test_new_file_in_new_subdir_denied(self):
        self.assert_denied(self.run_hook("Write", self.repo / "new/deep/dir/x.ts"))

    def test_relative_path_resolved_against_cwd(self):
        self.assert_denied(self.run_hook("Write", "main.go"))

    def test_docs_in_repo_allowed(self):
        for name in ("README.md", "docs/spec.MDX", "notes.txt"):
            self.assertEqual(self.run_hook("Write", self.repo / name), {})

    def test_outside_git_allowed(self):
        self.assertEqual(self.run_hook("Write", self.base / "scratch/x.py"), {})

    def test_other_tools_allowed(self):
        self.assertEqual(self.run_hook("Read", self.repo / "app.py"), {})

    def test_user_override_env(self):
        self.assertEqual(self.run_hook("Edit", self.repo / "app.py", env={**self.env, "CLAUDE_DIRECT_EDIT": "1"}), {})


if __name__ == "__main__":
    unittest.main()
