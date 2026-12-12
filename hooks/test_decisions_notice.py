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

    def _ageha(self, entries):
        """A temp git repository standing in for ageha itself (decisions_notice.HERE), with these entries."""
        root = Path(self.tmp.name) / "ageha"
        (root / "docs/decisions").mkdir(parents=True)
        for id_, built, text in entries:
            (root / f"docs/decisions/{id_}.md").write_text(
                f"---\nid: {id_}\ndate: 2026-12-10\narea: process\nstatus: active\nbuilt: {built}\n---\n{text}\n")
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        return root

    def _notice(self, here, max_chars=None):
        sys.path.insert(0, str(HOOK.parent))
        import decisions_notice
        from unittest import mock
        with mock.patch.object(decisions_notice, "HERE", here), mock.patch.dict(os.environ, self.env), \
                mock.patch.object(decisions_notice, "MAX_CHARS", max_chars or decisions_notice.MAX_CHARS):
            return decisions_notice.notice(str(self.repo)), decisions_notice

    def test_a_text_that_fits_is_unchanged(self):
        here = self._ageha([("D-0005", "none", "AGEHA-SMALL one."), ("D-0006", "partial", "AGEHA-PART two.")])
        text, dn = self._notice(here)
        self.assertEqual(text, dn.RULES + "\n\n"
                         "Open questions (ask the person; never settle them yourself):\n"
                         "- P-0001 [chat] PERSONAL-MARKER which address?\n"
                         "- D-0002 [chat] REPO-OPEN which way?\n\n"
                         "Decisions not yet fully built:\n"
                         "- D-0005 [process] AGEHA-SMALL one.\n"
                         "- D-0006 [process] AGEHA-PART two. (partly built)\n"
                         "- D-0001 [chat] PROJECT-MARKER no chat subcommand.")

    def test_a_long_text_gives_only_agehas_unbuilt_decisions_by_id_before_cutting(self):
        (self.config / "ageha/decisions/P-0002.md").write_text(
            ENTRY.format(id="P-0002", status="active", text="PRIVATE-MARKER keep this whole."))
        ours = [(f"D-{n:04d}", "partial" if n == 10 else "none", f"AGEHA-LONG {n} " + "word " * 40)
                for n in range(10, 50)]
        here = self._ageha(ours)
        first, dn = self._notice(here, max_chars=10 ** 6)
        self.assertGreater(len(first), dn.MAX_CHARS)  # the fixture really needs the reduction
        private = "- P-0002 [chat] PRIVATE-MARKER keep this whole."
        at_hand = "- D-0001 [chat] PROJECT-MARKER no chat subcommand."
        self.assertIn(private, first.splitlines())
        self.assertIn(at_hand, first.splitlines())
        text, _ = self._notice(here)
        lines = text.splitlines()
        self.assertLessEqual(len(text), dn.MAX_CHARS)
        self.assertNotIn("[cut at", text)
        self.assertIn(private, lines)  # the private ledger is never reduced
        self.assertIn(at_hand, lines)  # nor the repository at hand
        for line in ("- P-0001 [chat] PERSONAL-MARKER which address?", "- D-0002 [chat] REPO-OPEN which way?"):
            self.assertIn(line, lines)  # open questions keep their full line
        expected = first
        for id_, built, statement in ours:
            mark = " (partly built)" if built == "partial" else ""
            self.assertIn(f"- {id_} [process]{mark}", lines)
            expected = expected.replace(f"- {id_} [process] {statement.strip()}{mark}\n", f"- {id_} [process]{mark}\n")
        self.assertEqual(text, expected)  # only ageha's unbuilt lines changed, nothing moved


if __name__ == "__main__":
    unittest.main()
