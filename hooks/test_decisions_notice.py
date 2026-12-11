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

    def test_agent_to_agent_sessions_get_nothing(self):
        self.assertEqual(self.run_hook(env={**self.env, "AGENT_TO_AGENT": "1"}), "")

    def test_a_broken_ledger_is_reported_not_hidden(self):
        (self.repo / "docs/decisions/D-0002.md").write_text("no front matter\n")
        p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"cwd": str(self.repo)}),
                           capture_output=True, text=True, env=self.env)
        self.assertIn("cannot be read", json.loads(p.stdout)["systemMessage"])


if __name__ == "__main__":
    unittest.main()
