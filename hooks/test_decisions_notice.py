"""decisions_notice: the orchestrator gets the person's decisions at every session start, from ageha's ledger,
the current repository's ledger and the private one; never for agent-to-agent sessions."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "decisions_notice.py"
ENTRY = "---\nid: {id}\ndate: 2026-12-10\narea: chat\nstatus: {status}\nbuilt: none\n---\n{text}\n"


class DecisionsNoticeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.config, self.repo = base / "config", base / "repo"
        (self.config / "ageha/decisions").mkdir(parents=True)
        (self.config / "ageha/decisions/P-0001.md").write_text(ENTRY.format(id="P-0001", status="open",
                                                                            text="PERSONAL-MARKER which address?"))
        (self.repo / "docs/decisions").mkdir(parents=True)
        (self.repo / "docs/decisions/D-0001.md").write_text(ENTRY.format(id="D-0001", status="active",
                                                                         text="PROJECT-MARKER no chat subcommand."))
        (self.repo / "docs/decisions/D-0002.md").write_text(ENTRY.format(id="D-0002", status="open",
                                                                         text="REPO-OPEN which way?"))
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.env = {k: v for k, v in os.environ.items() if k != "AGENT_TO_AGENT"}
        self.env["XDG_CONFIG_HOME"] = str(self.config)

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, env=None, cwd=None):
        p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"cwd": str(cwd or self.repo),
                                                                          "source": "compact"}),
                           capture_output=True, text=True, env=env or self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"] if p.stdout.strip() else ""

    def test_all_three_ledgers_reach_the_orchestrator(self):
        text = self.run_hook()
        self.assertIn("PROJECT-MARKER", text)                 # the current repository's ledger
        self.assertIn("PERSONAL-MARKER", text)                # the private ledger
        self.assertIn("D-0025", text)                         # ageha's own ledger (bare `ageha` is the chat)
        self.assertIn("needs the person's OK", text)
        self.assertLess(text.index("Open questions"), text.index("PERSONAL-MARKER"))
        self.assertLess(text.index("PERSONAL-MARKER"), text.index("REPO-OPEN"))  # personal open questions first

    def test_agent_to_agent_sessions_get_nothing(self):
        self.assertEqual(self.run_hook(env={**self.env, "AGENT_TO_AGENT": "1"}), "")

    def test_a_broken_ledger_is_reported_and_the_others_still_given(self):
        (self.repo / "docs/decisions/D-0002.md").write_text("no front matter\n")
        text = self.run_hook()
        self.assertIn("this repository ledger cannot be read", text)
        self.assertIn("PERSONAL-MARKER", text)

    def test_the_text_stays_small_and_cuts_with_a_pointer(self):
        sys.path.insert(0, str(HOOK.parent))
        import decisions_notice
        for n in range(2, 200):
            (self.config / f"ageha/decisions/P-{n:04d}.md").write_text(
                ENTRY.format(id=f"P-{n:04d}", status="active", text="long " * 80))
        text = self.run_hook()
        self.assertLessEqual(len(text), decisions_notice.MAX_CHARS)
        self.assertIn("PERSONAL-MARKER", text)  # open questions come before what is cut
        self.assertIn("read the rest in", text)

    def test_a_repository_is_given_once_whichever_worktree(self):
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "x"], check=True, env=self.env)
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True, env=self.env)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "-m", "ledger"], check=True, env=self.env)
        other = Path(self.tmp.name) / "wt"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", str(other)], check=True, env=self.env)
        sys.path.insert(0, str(HOOK.parent))
        import decisions_notice
        from unittest import mock
        with mock.patch.object(decisions_notice, "HERE", self.repo), mock.patch.dict(os.environ, self.env):
            labels = [label for label, _, _ in decisions_notice.sources(str(other))]
        self.assertEqual(len(labels), 2, labels)  # personal + the repository once, not once per worktree


if __name__ == "__main__":
    unittest.main()
