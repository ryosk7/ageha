"""`bots.hire` and `ageha hire NAME` (team/S14, D-0069): HR's drafted bot becomes a bot of the person's bots dir."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import bots, issues, store  # noqa: E402

RUN = "import sys; sys.path.insert(0, sys.argv.pop(1)); from ageha.cli import main; sys.exit(main())"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.root = mock.patch.object(store, "ROOT", self.state)
        self.root.start()
        self.env = mock.patch.dict(os.environ, {"AGEHA_SETTINGS_DIR": str(self.base / "cfg")})
        self.env.start()
        self.bots = self.base / "cfg" / "bots"

    def tearDown(self):
        self.env.stop()
        self.root.stop()
        self.tmp.cleanup()

    def draft(self, name, owns=(), triggers=(), folder=None) -> Path:
        d = self.state / "hr" / (folder or name)
        d.mkdir(parents=True, exist_ok=True)
        meta = {"name": name, "title": "Editor", "role": "custom", "owns": list(owns), "triggers": list(triggers)}
        f = d / "AGENTS.md"
        f.write_text("---\n" + yaml.safe_dump(meta) + "---\nTidy the instructions.\n", encoding="utf-8")
        return f

    def files(self) -> dict[Path, bytes]:
        return {p: p.read_bytes() for p in self.bots.rglob("*") if p.is_file()} if self.bots.exists() else {}

    def ageha(self, *args):
        env = {**os.environ, "AGENTKIT_STATE_DIR": str(self.state), "AGEHA_SETTINGS_DIR": str(self.base / "cfg"),
               "AGEHA_ONBOARDING": "0", "AGENT_TO_AGENT": "1"}
        return subprocess.run([sys.executable, "-I", "-c", RUN, str(ROOT), "hire", *args], capture_output=True,
                              text=True, env=env, cwd=self.base, timeout=60)


class HireTest(Fixture):
    def test_g2_hire_creates_the_bot(self):
        f = self.draft("editor", owns=["load_budget"], triggers=["weekly"])
        b = bots.hire(f)
        d = self.bots / "editor"
        self.assertEqual((b.name, b.owns, b.triggers, b.dir), ("editor", ("load_budget",), ("weekly",), d))
        self.assertEqual((d / "AGENTS.md").read_bytes(), f.read_bytes())
        self.assertEqual((d / "CLAUDE.md").read_text(encoding="utf-8"), bots.CLAUDE_MD)
        self.assertTrue((d / "memory").is_dir())
        self.assertEqual(bots.owner("load_budget").name, "editor")

    def test_g2_hiring_again_is_refused_and_changes_nothing(self):
        bots.hire(self.draft("editor", owns=["load_budget"]))
        (self.bots / "editor" / "memory" / "note.md").write_text("mine", encoding="utf-8")
        before = self.files()
        self.draft("editor", owns=["other"])
        with self.assertRaises(bots.BotError) as ctx:
            bots.hire(self.state / "hr" / "editor" / "AGENTS.md")
        self.assertIn("already exists", str(ctx.exception))
        self.assertEqual(self.files(), before)

    def test_g2_a_kind_another_bot_owns_is_refused_and_changes_nothing(self):
        bots.hire(self.draft("editor", owns=["load_budget"]))
        before = self.files()
        with self.assertRaises(bots.BotError) as ctx:
            bots.hire(self.draft("tidier", owns=["other", "load_budget"]))
        self.assertIn("editor already owns load_budget", str(ctx.exception))
        self.assertEqual(self.files(), before)
        self.assertFalse((self.bots / "tidier").exists())

    def test_a_folder_without_agents_md_does_not_count_as_a_bot(self):
        (self.bots / "editor").mkdir(parents=True)
        (self.bots / "editor" / "CLAUDE.md").write_text(bots.CLAUDE_MD, encoding="utf-8")
        self.assertEqual(bots.hire(self.draft("editor")).name, "editor")

    def test_folder_and_name_must_agree_and_a_missing_draft_is_a_bot_error(self):
        with self.assertRaises(bots.BotError):
            bots.hire(self.draft("editor", folder="other"))
        with self.assertRaises(bots.BotError) as ctx:
            bots.hire(self.state / "hr" / "nobody" / "AGENTS.md")
        self.assertIn("no such draft", str(ctx.exception))
        self.assertEqual(self.files(), {})


class CliTest(Fixture):
    def test_g3_hire_prints_and_closes_the_open_or_taken_hire_issue(self):
        self.draft("editor", owns=["load_budget", "memory_tidy"], triggers=["event:load_budget"])
        a = issues.file("hire editor", "", "hire", "hr", key="hire:editor")
        other = issues.file("hire tidier", "", "hire", "hr", key="hire:tidier")
        issues.take(a.id, "chief")
        r = self.ageha("editor")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "hired editor: owns load_budget, memory_tidy; triggers event:load_budget")
        closed = issues.get(a.id)
        self.assertEqual(closed.state, "closed")
        self.assertEqual((closed.history[-1]["who"], closed.history[-1]["text"]), ("chief", "hired by chief"))
        self.assertEqual(issues.get(other.id).state, "open")
        self.assertTrue((self.bots / "editor" / "AGENTS.md").is_file())

    def test_empty_owns_and_triggers_print_none(self):
        self.draft("editor")
        r = self.ageha("editor")
        self.assertEqual((r.returncode, r.stdout), (0, "hired editor: owns none; triggers none\n"), r.stderr)

    def test_g3_a_missing_draft_or_bad_name_exits_1(self):
        for name in ("nobody", "Foo", "../x"):
            with self.subTest(name=name):
                r = self.ageha(name)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("ageha hire:", r.stderr)
                self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(self.bots.exists())


if __name__ == "__main__":
    unittest.main()
