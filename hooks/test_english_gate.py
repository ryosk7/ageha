"""Tests for english_gate.py. Run: python3 -m unittest discover -s hooks"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOOK = Path(__file__).resolve().with_name("english_gate.py")
sys.path.insert(0, str(HOOK.parent.parent))

from agentkit import settings  # noqa: E402

JA = "設計メモ: ここに説明を書く"


class EnglishGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.other = self.base / "other"
        for r in (self.repo, self.other):
            r.mkdir()
            subprocess.run(["git", "init", "-q", str(r)], check=True)
        self.settings_dir = self.base / "cfg"
        self.env = {**os.environ, "AGEHA_SETTINGS_DIR": str(self.settings_dir)}

    def tearDown(self):
        self.tmp.cleanup()

    def set_language(self, repo: Path, value: str) -> None:
        with mock.patch.dict(os.environ, {"AGEHA_SETTINGS_DIR": str(self.settings_dir)}):
            settings.set_project(settings.project_root(repo), {"content_language": value})

    def run_hook(self, tool, tool_input, cwd=None):
        p = subprocess.run([sys.executable, str(HOOK)], capture_output=True, text=True, env=self.env,
                           input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool,
                                             "cwd": str(cwd or self.repo), "tool_input": tool_input}))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else {}

    def write(self, path, content, cwd=None):
        return self.run_hook("Write", {"file_path": str(path), "content": content}, cwd)

    def assert_denied(self, out) -> str:
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("content_language = en", reason)
        return reason

    def test_write_with_japanese_denied_new_file_and_existing_tracked_file(self):
        self.set_language(self.repo, "en")
        reason = self.assert_denied(self.write(self.repo / "docs/new/design.md", "# Design\n" + JA + "\n"))
        self.assertIn(JA, reason)
        self.assertIn("docs/new/design.md", reason)
        tracked = self.repo / "README.md"
        tracked.write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "README.md"], check=True)
        self.assert_denied(self.write(tracked, JA))
        self.assert_denied(self.write("README.md", JA))  # relative to cwd

    def test_quotes_at_most_three_lines_cut_to_120_chars(self):
        self.set_language(self.repo, "en")
        long_line = "あ" * 200
        reason = self.assert_denied(self.write(self.repo / "a.md", "\n".join([long_line, "い", "う", "え"])))
        self.assertIn("あ" * 120, reason)
        self.assertNotIn("あ" * 121, reason)
        self.assertIn("う", reason)
        self.assertNotIn("え", reason)

    def test_edit_and_multiedit_with_japanese_denied(self):
        self.set_language(self.repo, "en")
        self.assert_denied(self.run_hook("Edit", {"file_path": str(self.repo / "a.py"),
                                                  "old_string": "x", "new_string": "# コメント"}))
        self.assert_denied(self.run_hook("MultiEdit", {"file_path": str(self.repo / "a.py"), "edits": [
            {"old_string": "a", "new_string": "first"},
            {"old_string": "b", "new_string": "二番目"},
            {"old_string": "c", "new_string": "third"}]}))

    def test_english_accents_and_fullwidth_digit_allowed(self):
        self.set_language(self.repo, "en")
        for text in ("Plain English.\n", "Café, naïve, résumé — é", "\uff11"):
            with self.subTest(text=text):
                self.assertEqual(self.write(self.repo / "a.md", text), {})

    def test_halfwidth_katakana_denied(self):
        self.set_language(self.repo, "en")
        self.assert_denied(self.write(self.repo / "a.md", "\uff76\uff80\uff76\uff85"))

    def test_edit_removing_japanese_allowed(self):
        self.set_language(self.repo, "en")
        self.assertEqual(self.run_hook("Edit", {"file_path": str(self.repo / "a.md"),
                                                "old_string": JA, "new_string": "Design notes"}), {})

    def test_unset_or_empty_setting_allows_japanese(self):
        self.assertEqual(self.write(self.repo / "a.md", JA), {})
        self.set_language(self.repo, "")
        self.assertEqual(self.write(self.repo / "a.md", JA), {})

    def test_setting_does_not_affect_another_repository(self):
        self.set_language(self.repo, "en")
        self.assertEqual(self.write(self.other / "a.md", JA, cwd=self.other), {})
        self.assertEqual(self.write(self.other / "new/dir/a.md", JA), {})

    def test_outside_repository_allowed(self):
        self.set_language(self.repo, "en")
        self.assertEqual(self.write(self.base / "scratch/x.md", JA, cwd=self.base), {})

    def test_own_error_allows_with_system_message(self):
        self.set_language(self.repo, "en")
        with mock.patch.dict(os.environ, {"AGEHA_SETTINGS_DIR": str(self.settings_dir)}):
            pfile = settings.project_file(settings.project_root(self.repo))
        pfile.write_text("{broken", encoding="utf-8")
        out = self.write(self.repo / "a.md", JA)
        self.assertNotIn("hookSpecificOutput", out)
        self.assertIn("english gate hook error", out["systemMessage"])
        p = subprocess.run([sys.executable, str(HOOK)], capture_output=True, text=True, env=self.env, input="not json")
        self.assertEqual(p.returncode, 0)
        self.assertIn("english gate hook error", json.loads(p.stdout)["systemMessage"])

    def test_other_tools_allowed(self):
        self.set_language(self.repo, "en")
        self.assertEqual(self.run_hook("Read", {"file_path": str(self.repo / "a.md")}), {})


if __name__ == "__main__":
    unittest.main()
