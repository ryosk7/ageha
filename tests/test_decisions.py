"""The decision ledger (docs/decisions) and roadmaps (docs/roadmaps): the repository's own files are valid, the
parsers reject defects, and the person's decisions that can be checked mechanically stay true."""

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agentkit import decisions, roadmap  # noqa: E402

GOOD = "---\nid: D-0001\ndate: 2026-12-10\narea: chat\nstatus: active\nbuilt: none\n---\nBare `ageha` opens the chat.\n\nWhy: x\n"


class RepositoryLedgerTest(unittest.TestCase):
    def test_the_repository_ledger_is_valid(self):
        ledger = decisions.load_dir(ROOT / decisions.DIR)
        self.assertGreater(len(ledger), 0)
        for d in ledger:
            self.assertTrue(d.id.startswith("D-"), f"{d.id}: personal decisions (P-) do not belong in the repository")
            if d.enforced_by:
                self.assertTrue((ROOT / d.enforced_by.split("::")[0]).exists(), f"{d.id}: {d.enforced_by} is missing")

    def test_the_repository_roadmaps_are_valid(self):
        maps = roadmap.load_dir(ROOT / roadmap.DIR)
        self.assertIn("process", maps)
        ids = {d.id for d in decisions.load_dir(ROOT / decisions.DIR)}
        for r in maps.values():  # every decision a roadmap goal cites exists
            for cited in re.findall(r"\bD-[0-9]{4}\b", (ROOT / roadmap.DIR / f"{r.name}.md").read_text()):
                self.assertIn(cited, ids, f"roadmap {r.name} cites {cited}, which is not in the ledger")

    def test_no_personal_data_in_the_ledger(self):
        for f in [*(ROOT / decisions.DIR).glob("*.md"), *(ROOT / roadmap.DIR).glob("*.md"), ROOT / "AGENTS.md"]:
            self.assertNotRegex(f.read_text(), r"[\w.+-]+@[\w-]+\.[\w.]+", f"{f.name} contains an e-mail address")


class ChatIsBareAgehaTest(unittest.TestCase):
    """D-0025: bare `ageha` is the chat; there is no `chat` subcommand (written by mistake several times)."""

    def test_chat_is_not_a_subcommand(self):
        from ageha import cli
        self.assertNotRegex(cli.__doc__, r"(?m)^\s+ageha chat\b")
        self.assertNotIn("chat", {c for m in re.finditer(r"^  ageha ([a-z|]+)", cli.__doc__, re.M)
                                  for c in m.group(1).split("|")})

    def test_nothing_in_the_repository_documents_an_ageha_chat_command(self):
        hits = subprocess.run(["git", "-C", str(ROOT), "grep", "-n", "-I", "-E", r"ageha chat( |`|$)", "--",
                               ":!tests/test_decisions.py", ":!docs/decisions/"], capture_output=True, text=True).stdout
        self.assertEqual(hits, "", "`ageha chat` is not a command (D-0025): bare `ageha` launches the chat")


class LedgerParserTest(unittest.TestCase):
    def test_a_good_entry_parses(self):
        d = decisions.parse("D-0001.md", GOOD)
        self.assertEqual((d.id, d.area, d.status, d.built), ("D-0001", "chat", "active", "none"))
        self.assertEqual(d.statement, "Bare `ageha` opens the chat.")

    def test_defects_are_rejected(self):
        bad = {
            "no front matter": "Bare.\n",
            "id/file mismatch": GOOD,
            "unknown key": GOOD.replace("built: none\n", "built: none\nowner: x\n"),
            "bad area": GOOD.replace("area: chat", "area: misc"),
            "bad status": GOOD.replace("status: active", "status: maybe"),
            "bad built": GOOD.replace("built: none", "built: yes"),
            "superseded without target": GOOD.replace("status: active", "status: superseded"),
            "empty text": GOOD.split("---\nBare")[0] + "---\n",
        }
        for why, text in bad.items():
            name = "D-0002.md" if why == "id/file mismatch" else "D-0001.md"
            with self.subTest(why), self.assertRaises(decisions.LedgerError):
                decisions.parse(name, text)

    def test_cross_file_rules(self):
        a = decisions.parse("D-0001.md", GOOD)
        with self.assertRaises(decisions.LedgerError):
            decisions.check([a, a])
        s = decisions.parse("D-0002.md", GOOD.replace("D-0001", "D-0002").replace(
            "status: active", "status: superseded\nsuperseded_by: D-0009"))
        with self.assertRaises(decisions.LedgerError):
            decisions.check([a, s])

    def test_select_and_prompt(self):
        mk = lambda i, area, status: decisions.parse(f"{i}.md", GOOD.replace("D-0001", i).replace(
            "area: chat", f"area: {area}").replace("status: active", status))
        ledger = [mk("D-0001", "chat", "status: active"), mk("D-0002", "global", "status: active"),
                  mk("D-0003", "models", "status: active"), mk("D-0004", "chat", "status: open"),
                  mk("D-0005", "chat", "status: superseded\nsuperseded_by: D-0001")]
        chosen = [d.id for d in decisions.select(ledger, ("chat",))]
        self.assertEqual(chosen, ["D-0001", "D-0002", "D-0004"])  # area + global; never superseded
        self.assertEqual(len(decisions.select(ledger)), 4)  # no areas: everything not superseded
        text = decisions.prompt_section(decisions.select(ledger, ("chat",)))
        self.assertIn("- D-0001 [chat]", text)
        self.assertIn("OPEN QUESTIONS", text)
        self.assertLess(text.index("OPEN QUESTIONS"), text.index("DECISIONS"))  # open questions are never last
        self.assertLess(text.index("D-0004"), text.index("D-0001"))
        self.assertEqual(decisions.ids(ledger), ("D-0001", "D-0002", "D-0003"))
        self.assertEqual(decisions.prompt_section([]), "")

    def test_too_many_entries_raise_instead_of_being_cut(self):
        big = [decisions.parse(f"D-{i:04d}.md", GOOD.replace("D-0001", f"D-{i:04d}").replace(
            "Bare `ageha` opens the chat.", "x" * 400)) for i in range(1, 60)]
        with self.assertRaises(decisions.LedgerError):
            decisions.prompt_section(big)

    def test_a_misnamed_file_is_an_error_not_a_dropped_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "D-0041-chat.md").write_text(GOOD)
            with self.assertRaises(decisions.LedgerError):
                decisions.load_dir(Path(tmp))
            (Path(tmp) / "D-0041-chat.md").unlink()
            (Path(tmp) / "README.md").write_text("how to write an entry")
            self.assertEqual(decisions.load_dir(Path(tmp)), [])

    def test_changes_to_decisions_roadmaps_and_the_brief_need_the_person(self):
        from agentkit import policy
        for path in ("docs/decisions/D-0007.md", "docs/roadmaps/process.md", "AGENTS.md", "CLAUDE.md"):
            with self.subTest(path):
                reasons = policy.human_review_reasons([policy.Change("M", path, None)], "", ("**",))
                self.assertTrue(any(r.startswith("decision:") for r in reasons), reasons)

    def test_load_at_reads_the_commit_not_the_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / decisions.DIR).mkdir(parents=True)
            (repo / decisions.DIR / "D-0001.md").write_text(GOOD)
            env = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
            subprocess.run(["git", "-C", str(repo), *env, "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), *env, "commit", "-qm", "x"], check=True)
            sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
            (repo / decisions.DIR / "D-0001.md").write_text(GOOD.replace("opens the chat", "TAMPERED"))
            self.assertEqual(decisions.load_at(repo, sha)[0].statement, "Bare `ageha` opens the chat.")
            self.assertEqual(decisions.load_at(repo, "0" * 40), [])


ROADMAP = """---
name: demo
goal: Ship it.
---
intro

## Steps

### S1: First
status: done
pr: 3
purpose: Do the first thing,
  over two lines.

### S2: Second
status: todo
purpose: Then the second.
"""


class RoadmapParserTest(unittest.TestCase):
    def test_parse_and_prompt(self):
        r = roadmap.parse("demo.md", ROADMAP)
        self.assertEqual([s.id for s in r.steps], ["S1", "S2"])
        self.assertEqual(r.step("S1").purpose, "Do the first thing, over two lines.")
        self.assertEqual(r.step("S1").pr, "3")
        text = roadmap.prompt_section(r, "S2")
        self.assertIn("THIS TASK IS STEP S2: Second", text)
        self.assertIn("PURPOSE OF THIS STEP: Then the second.", text)
        self.assertIn("S1 First (done)", text)
        with self.assertRaises(roadmap.RoadmapError):
            r.step("S9")

    def test_defects_are_rejected(self):
        for why, text, name in [
            ("name mismatch", ROADMAP, "other.md"),
            ("no goal", ROADMAP.replace("goal: Ship it.\n", ""), "demo.md"),
            ("bad status", ROADMAP.replace("status: todo", "status: later"), "demo.md"),
            ("duplicate step", ROADMAP.replace("### S2", "### S1"), "demo.md"),
            ("no purpose", ROADMAP.replace("purpose: Then the second.\n", ""), "demo.md"),
        ]:
            with self.subTest(why), self.assertRaises(roadmap.RoadmapError):
                roadmap.parse(name, text)

    def test_refs(self):
        self.assertEqual(roadmap.split_ref("process/S5"), ("process", "S5"))
        for bad in ("process", "Process/S1", "process/5", "a/S1/x"):
            with self.subTest(bad), self.assertRaises(roadmap.RoadmapError):
                roadmap.split_ref(bad)


if __name__ == "__main__":
    unittest.main()
