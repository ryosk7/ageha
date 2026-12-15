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
sys.path[:0] = [str(HOOK.parent), str(HOOK.parent.parent)]  # the hook and agentkit, for in-process checks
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
        self.state = base / "state"  # never the real event log (chief's record is read from it)
        self.env["AGENTKIT_STATE_DIR"] = str(self.state)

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
        from agentkit import store
        with mock.patch.object(decisions_notice, "HERE", here), mock.patch.dict(os.environ, self.env), \
                mock.patch.object(decisions_notice, "MAX_CHARS", max_chars or decisions_notice.MAX_CHARS), \
                mock.patch.object(store, "ROOT", self.state):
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

    # ---- chief's own record (roadmap team/S5): before the decisions, never cut

    RECORD = "chief's record (your specs): sent back 0, too big 1, multi-stage 0"

    def _refuse(self, kinds=("guarantees",)):
        from agentkit import events, store
        from unittest import mock
        with mock.patch.object(store, "ROOT", self.state):
            events.append("chief", "spec_refused", title="t", problems=[k + ": x" for k in kinds], kinds=list(kinds))

    def test_a_refusal_puts_the_record_before_the_decisions(self):
        self._refuse()
        text = self.run_hook()
        self.assertIn(self.RECORD, text)
        self.assertLess(text.index(self.RECORD), text.index("PERSONAL-MARKER"))
        self.assertLess(text.index(self.RECORD), text.index("PROJECT-MARKER"))

    def test_an_empty_state_dir_has_no_record(self):
        self.state.mkdir()
        self.assertNotIn("chief's record", self.run_hook())
        self.assertFalse((self.state / "events.db").exists())  # reading the record creates nothing

    def test_agent_to_agent_sessions_get_no_record(self):
        self._refuse()
        self.assertEqual(self.run_hook(env={**self.env, "AGENT_TO_AGENT": "1"}), "")

    def test_the_record_survives_the_cut(self):
        self._refuse()
        here = self._ageha([(f"D-{n:04d}", "none", "word " * 60) for n in range(10, 30)])
        full, dn = self._notice(here, max_chars=10 ** 6)
        text, _ = self._notice(here, max_chars=len(dn.RULES) + len(self.RECORD) + 600)
        self.assertLess(len(text), len(full))
        self.assertIn("[cut at", text)
        self.assertTrue(text.startswith(dn.RULES + "\n\n" + self.RECORD), text[:600])
        text, _ = self._notice(here, max_chars=50)  # smaller than the rules: the rules and the record stay whole
        self.assertIn("[cut at", text)
        self.assertTrue(text.startswith(dn.RULES + "\n\n" + self.RECORD), text[:600])

    def test_no_ledger_entries_give_the_rules_and_the_record(self):
        self._refuse(("stages",))
        import decisions_notice
        from agentkit import store
        from unittest import mock
        with mock.patch.object(decisions_notice, "sources", return_value=[]), \
                mock.patch.object(store, "ROOT", self.state):
            text = decisions_notice.notice(str(self.repo))
        self.assertEqual(text, decisions_notice.RULES + "\n\nchief's record (your specs): sent back 0, too big 0, "
                         "multi-stage 1. Keep specs to one stage and within the size limits; see agent-task stats.")

    def test_a_broken_record_is_reported_and_the_decisions_still_given(self):
        self.state.mkdir()
        (self.state / "events.db").write_text("not a database")
        text = self.run_hook()
        self.assertIn("Broken (tell the person):", text)
        self.assertIn("chief's record cannot be read", text)
        self.assertIn("PROJECT-MARKER", text)

    # ---- changes merged without the person (roadmap team/S6): next to the record, never cut

    MERGED = ("2 changes merged without you since you last looked: `ageha merged` lists them, "
              "`ageha revert ID` undoes one.")

    def _auto_merged(self, *tids):
        from agentkit import events, store
        from agentkit.store import Status, Task
        from unittest import mock
        with mock.patch.object(store, "ROOT", self.state):
            for tid in tids:
                Task(id=tid, repo="", base="main", base_sha="0" * 40, mode="remote", title=tid, status=Status.MERGED,
                     merge_commit="abc", pr_url="https://github.com/o/r/pull/1").save()
                events.append(tid, "merged", commit="abc", pr="https://github.com/o/r/pull/1", human=False)

    def test_unseen_merges_are_counted_and_not_marked_seen(self):  # G2, G3
        self._auto_merged("t-a", "t-b")
        text = self.run_hook()
        self.assertIn(self.MERGED, text)
        self.assertLess(text.index(self.MERGED), text.index("PERSONAL-MARKER"))
        self.assertFalse((self.state / "merged.seen").exists())
        self.assertIn(self.MERGED, self.run_hook())  # a second session start still reports them

    def test_the_count_survives_the_cut_and_alone_is_content(self):  # G2
        self._auto_merged("t-a", "t-b")
        here = self._ageha([(f"D-{n:04d}", "none", "word " * 60) for n in range(10, 30)])
        text, dn = self._notice(here, max_chars=50)
        self.assertIn("[cut at", text)
        self.assertTrue(text.startswith(dn.RULES + "\n\n" + self.MERGED), text[:600])
        import decisions_notice
        from agentkit import store
        from unittest import mock
        with mock.patch.object(decisions_notice, "sources", return_value=[]), \
                mock.patch.object(store, "ROOT", self.state):
            self.assertEqual(decisions_notice.notice(str(self.repo)), decisions_notice.RULES + "\n\n" + self.MERGED)
        self.assertFalse((self.state / "merged.seen").exists())

    def test_a_failure_reading_the_count_adds_nothing(self):
        from agentkit import autorevert
        from unittest import mock
        self._auto_merged("t-a", "t-b")
        here = self._ageha([("D-0005", "none", "AGEHA-SMALL one.")])
        with mock.patch.object(autorevert, "unseen", side_effect=OSError("broken")):
            text, _ = self._notice(here)
        self.assertNotIn("merged without you", text)
        self.assertIn("PERSONAL-MARKER", text)


if __name__ == "__main__":
    unittest.main()
