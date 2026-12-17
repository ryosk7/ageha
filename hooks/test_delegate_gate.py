"""Tests for delegate_gate.py. Run: python3 -m unittest discover -s ~/.config/agents/hooks"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOOK = Path(__file__).resolve().with_name("delegate_gate.py")
sys.path.insert(0, str(HOOK.parent.parent))

from agentkit import settings  # noqa: E402


class DelegateGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.settings_dir = self.base / "cfg"
        self.env = {k: v for k, v in os.environ.items() if k != "CLAUDE_DIRECT_EDIT"}
        self.env["AGEHA_SETTINGS_DIR"] = str(self.settings_dir)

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

    def _set_direct_edit(self, repo: Path, value: str) -> Path:
        with mock.patch.dict(os.environ, {"AGEHA_SETTINGS_DIR": str(self.settings_dir)}), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True):
            return settings.set_project(settings.project_root(repo), {"direct_edit": value})

    def test_user_override_env(self):
        self.assertEqual(self.run_hook("Edit", self.repo / "app.py", env={**self.env, "CLAUDE_DIRECT_EDIT": "1"}), {})

    def test_direct_edit_allows_only_configured_repository(self):
        existing = self.repo / "app.py"
        existing.write_text("x = 1\n", encoding="utf-8")
        out = self.run_hook("Edit", existing)
        self.assert_denied(out)
        self.assertIn("ageha config set --project direct_edit on", out["hookSpecificOutput"]["permissionDecisionReason"])

        self._set_direct_edit(self.repo, "on")
        self.assertEqual(self.run_hook("Edit", existing), {})
        self.assertEqual(self.run_hook("Write", self.repo / "new/dir/file.py"), {})

        other = self.base / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.assert_denied(self.run_hook("Edit", other / "app.py"))

    def test_direct_edit_in_user_settings_file_is_ignored(self):
        self.settings_dir.mkdir(parents=True)
        (self.settings_dir / "settings.json").write_text(json.dumps({"direct_edit": "on"}), encoding="utf-8")
        self.assert_denied(self.run_hook("Edit", self.repo / "app.py"))

    def test_direct_edit_shared_across_worktrees(self):
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        wt = self.base / "wt"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", str(wt)], check=True)
        self._set_direct_edit(self.repo, "on")
        self.assertEqual(self.run_hook("Edit", wt / "app.py"), {})

    def test_settings_files_always_denied_even_with_override(self):
        self._set_direct_edit(self.repo, "on")
        user_file = self.settings_dir / "settings.json"
        proj_file = self.settings_dir / "projects" / "repo-deadbeef.json"
        upper_proj = self.settings_dir / "projects" / "repo-deadbeef.JSON"
        dotdot = self.repo / ".." / "cfg" / "settings.json"
        symlink_dir = self.base / "cfg-link"
        symlink_dir.symlink_to(self.settings_dir)
        via_symlink = symlink_dir / "projects" / "repo-deadbeef.json"
        env_override = {**self.env, "CLAUDE_DIRECT_EDIT": "1"}

        for target in (user_file, proj_file, upper_proj, dotdot, via_symlink):
            for env in (self.env, env_override):
                with self.subTest(target=str(target), override="CLAUDE_DIRECT_EDIT" in env):
                    out = self.run_hook("Edit", target, env=env)
                    self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
                    self.assertIn("ageha config", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_other_json_in_settings_dir_still_allowed(self):
        self.settings_dir.mkdir(parents=True)
        self.assertEqual(self.run_hook("Edit", self.settings_dir / "models.local.json"), {})
        self.assertEqual(self.run_hook("Edit", self.settings_dir / "projects" / "nested" / "x.json"), {})

    def test_invalid_or_unreadable_project_file_denies_with_system_message(self):
        pfile = self._set_direct_edit(self.repo, "on")
        pfile.write_text("{broken", encoding="utf-8")
        out = self.run_hook("Edit", self.repo / "app.py")
        self.assert_denied(out)
        self.assertIn("systemMessage", out)
        self.assertIn("SettingsError", out["systemMessage"])

        pfile.unlink()
        pfile.mkdir()  # unreadable as a regular file regardless of uid
        out2 = self.run_hook("Edit", self.repo / "app.py")
        self.assert_denied(out2)
        self.assertIn("systemMessage", out2)
        self.assertIn("SettingsError", out2["systemMessage"])

    def test_settings_import_failure_fails_closed(self):
        solo = self.base / "solo" / "delegate_gate.py"
        solo.parent.mkdir()
        solo.write_text(HOOK.read_text(encoding="utf-8"), encoding="utf-8")
        env = {**self.env, "CLAUDE_DIRECT_EDIT": "1"}
        env.pop("PYTHONPATH", None)
        p = subprocess.run([sys.executable, str(solo)], capture_output=True, text=True, env=env, cwd=self.base,
                           input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Edit",
                                             "cwd": str(self.base),
                                             "tool_input": {"file_path": str(self.settings_dir / "settings.json")}}))
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("ModuleNotFoundError", out["systemMessage"])


if __name__ == "__main__":
    unittest.main()
