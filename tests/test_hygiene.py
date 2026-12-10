"""Tests for agenthygiene (refs, budget, memory, review, CLI, session notice) in an isolated fake home."""

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agenthygiene import budget, config, memory, refs  # noqa: E402

TODAY = dt.date(2026, 12, 8)


class Home(unittest.TestCase):
    """A fake $HOME with a CLAUDE.md that imports two files, a memory dir and a config pointing at them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / ".claude/projects/p/memory").mkdir(parents=True)
        (self.home / "agents").mkdir()
        (self.home / "bin").mkdir()
        self.mem = self.home / ".claude/projects/p/memory"
        (self.home / "agents/principles.md").write_text("# P\n" + "x" * 100 + "\n")
        (self.home / "agents/role.md").write_text("# Role\nRun `mytool run` and read `~/agents/principles.md`.\n")
        (self.home / ".claude/CLAUDE.md").write_text("@~/agents/principles.md\n@~/agents/role.md\n")
        tool = self.home / "bin/mytool"
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
        self.cfg_path = self.home / "hygiene.json"
        self.write_cfg()
        self.env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.home / 'bin'}:/usr/bin:/bin",
                    "AGENT_HYGIENE_CONFIG": str(self.cfg_path), "AGENT_HYGIENE_STATE_DIR": str(self.home / "state"),
                    "AGENT_OPTIMIZE_STATE_DIR": str(self.home / "optimize")}  # never the real pending report
        self.env.pop("AGENT_TO_AGENT", None)
        self._old = dict(os.environ)
        os.environ.update({k: self.env[k] for k in ("HOME", "PATH", "AGENT_HYGIENE_CONFIG")})

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old)
        self.tmp.cleanup()

    def write_cfg(self, **over):
        cfg = {"entrypoints": {"~/.claude/CLAUDE.md": 1000}, "memory_globs": ["~/.claude/projects/*/memory"],
               "memory_index_budget": 200, "memory_max_age_days": 30, "commands": ["mytool", "gonetool"],
               "subcommands": {"mytool": ["run", "check"]}, "retired": {"oldtool": "use mytool"},
               "runtime_prefixes": ["~/.local/state/"]}
        cfg.update(over)
        self.cfg_path.write_text(json.dumps(cfg))

    def cfg(self):
        return config.load(self.cfg_path)

    def memory_file(self, name, body="Fact.", verified=None, review_by=None):
        meta = (f"metadata:\n  type: project\n" + (f"  verified: {verified}\n" if verified else "")
                + (f"  review_by: {review_by}\n" if review_by else ""))
        p = self.mem / f"{name}.md"
        p.write_text(f"---\nname: {name}\ndescription: d\n{meta}---\n\n{body}\n")
        return p

    def cli(self, *args):
        return subprocess.run([str(ROOT / "bin/agent-hygiene"), *args], capture_output=True, text=True, env=self.env)


class RefsTest(Home):
    def issues(self, text):
        return [(i.kind, i.ref) for i in refs.check_text(Path("f.md"), text, self.cfg())]

    def test_existing_refs_are_fine(self):
        self.assertEqual(self.issues("Run `mytool run` on `~/agents/role.md`."), [])

    def test_missing_host_path(self):
        self.assertEqual(self.issues("See `~/agents/gone.md`."), [("path", "~/agents/gone.md")])

    def test_path_with_trailing_punctuation_and_in_fence(self):
        self.assertEqual(self.issues("```\ncat ~/agents/role.md\nls ~/nope/\n```\n"), [("path", "~/nope/")])

    def test_skipped_paths(self):
        text = ("`/opt/data/.claude/settings.json` `/api/oauth/validate` `~/.local/state/agent-task/` "
                "`~/x/<id>/task.json` `~/x/*.md` `$HOME/x`")
        self.assertEqual(self.issues(text), [])

    def test_missing_listed_command_only(self):
        self.assertEqual(self.issues("`gonetool --x` and `weak-test` and `title`"), [("command", "gonetool")])

    def test_env_prefixed_command(self):
        self.assertEqual(self.issues("`AGENT_TO_AGENT=1 gonetool -p`"), [("command", "gonetool")])

    def test_unknown_subcommand(self):
        self.assertEqual(self.issues("`mytool frobnicate`"), [("subcommand", "mytool frobnicate")])
        self.assertEqual(self.issues("`mytool --help` `mytool check`"), [])

    def test_retired_name_anywhere(self):
        self.assertEqual(self.issues("we used oldtool before"), [("retired", "oldtool")])
        self.assertEqual(self.issues("oldtools and my-oldtool are different words"), [])


class BudgetTest(Home):
    def test_resolves_imports_recursively_and_sums_bytes(self):
        (self.home / "agents/role.md").write_text("@~/agents/extra.md\n")
        (self.home / "agents/extra.md").write_text("e" * 50)
        ld = budget.measure(self.home / ".claude/CLAUDE.md", 1000)
        self.assertEqual(len(ld.files), 4)
        self.assertEqual(ld.total, sum(f.stat().st_size for f in ld.files))
        self.assertTrue(ld.ok)

    def test_over_budget_and_missing_import(self):
        self.assertFalse(budget.measure(self.home / ".claude/CLAUDE.md", 10).ok)
        (self.home / ".claude/CLAUDE.md").write_text("@~/agents/missing.md\n")
        ld = budget.measure(self.home / ".claude/CLAUDE.md", 1000)
        self.assertFalse(ld.ok)
        self.assertEqual(len(ld.missing), 1)

    def test_import_cycle_terminates(self):
        (self.home / "agents/role.md").write_text("@~/.claude/CLAUDE.md\n")
        self.assertEqual(len(budget.measure(self.home / ".claude/CLAUDE.md", 1000).files), 3)


class MemoryTest(Home):
    def test_stale_selection(self):
        self.memory_file("fresh", verified="2026-12-01")
        self.memory_file("old", verified="2026-10-01")
        self.memory_file("never")
        names = sorted(m.name for m in memory.stale((self.mem,), 30, TODAY))
        self.assertEqual(names, ["never", "old"])

    def test_touch_adds_or_updates_and_keeps_body(self):
        p = self.memory_file("m", body="Body **stays**.\n\nSecond line.")
        before_body = p.read_text().split("---\n", 2)[2]
        memory.touch(p, TODAY)
        self.assertEqual(memory.parse(p).verified, TODAY)
        memory.touch(p, dt.date(2027, 1, 1))
        self.assertEqual(memory.parse(p).verified, dt.date(2027, 1, 1))
        self.assertEqual(p.read_text().split("---\n", 2)[2], before_body)
        self.assertEqual(p.read_text().count("verified:"), 1)


class DeadlineTest(Home):
    def test_due_within_horizon_or_overdue(self):
        self.memory_file("soon", verified="2026-12-01", review_by="2026-12-20")
        self.memory_file("later", verified="2026-12-01", review_by="2027-03-01")
        self.memory_file("past", verified="2026-12-01", review_by="2026-11-01")
        self.memory_file("none", verified="2026-12-01")
        self.assertEqual(sorted(m.name for m in memory.due((self.mem,), 14, TODAY)), ["past", "soon"])

    def test_touch_keeps_review_by(self):
        p = self.memory_file("m", review_by="2027-01-15")
        memory.touch(p, TODAY)
        self.assertEqual(memory.parse(p).review_by, dt.date(2027, 1, 15))


class CliTest(Home):
    def test_clean_check_passes(self):
        self.memory_file("m", verified=dt.date.today().isoformat())
        r = self.cli("check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_stale_reference_in_memory_fails_check(self):
        self.memory_file("m", body="Config lives in `~/agents/moved.md`.", verified=dt.date.today().isoformat())
        r = self.cli("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("~/agents/moved.md", r.stdout)

    def test_instruction_globs_are_scanned(self):
        (self.home / "agents/skills").mkdir()
        (self.home / "agents/skills/SKILL.md").write_text("Run `gonetool`.\n")
        self.write_cfg(instruction_globs=["~/agents/skills/*.md"])
        r = self.cli("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("gonetool", r.stdout)

    def test_budget_overrun_fails_check(self):
        self.write_cfg(entrypoints={"~/.claude/CLAUDE.md": 10})
        r = self.cli("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("OVER BUDGET", r.stdout)

    def test_budget_warning_does_not_fail(self):
        total = budget.measure(self.home / ".claude/CLAUDE.md", 1).total
        self.write_cfg(entrypoints={"~/.claude/CLAUDE.md": int(total / 0.95)})
        r = self.cli("check")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("WARN", r.stdout)

    def test_budget_warning_alone_triggers_review(self):
        self.memory_file("m", verified=dt.date.today().isoformat())
        total = budget.measure(self.home / ".claude/CLAUDE.md", 1).total
        self.write_cfg(entrypoints={"~/.claude/CLAUDE.md": int(total / 0.95)})
        fake = self.home / "bin/fakeclaude"
        fake.write_text(f"#!/bin/sh\ncat > {self.home}/prompt\necho ok\n")
        fake.chmod(0o755)
        self.env["AGENT_HYGIENE_CLAUDE"] = str(fake)
        r = self.cli("review")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("WARN", (self.home / "prompt").read_text())

    def test_deadline_is_listed_but_does_not_fail(self):
        self.memory_file("m", verified=dt.date.today().isoformat(),
                         review_by=(dt.date.today() + dt.timedelta(days=3)).isoformat())
        r = self.cli("check")
        self.assertEqual(r.returncode, 0)
        self.assertIn("in 3 days", r.stdout)

    def test_failing_drift_check_alone_triggers_review(self):
        self.memory_file("m", verified=dt.date.today().isoformat())
        self.write_cfg(review_checks=["echo DRIFT; exit 1"])
        fake = self.home / "bin/fakeclaude"
        fake.write_text(f"#!/bin/sh\ncat > {self.home}/prompt\necho ok\n")
        fake.chmod(0o755)
        self.env["AGENT_HYGIENE_CLAUDE"] = str(fake)
        r = self.cli("review")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("FAILED", (self.home / "prompt").read_text())
        self.assertIn("DRIFT", (self.home / "prompt").read_text())

    def test_old_memory_is_listed_but_does_not_fail(self):
        self.memory_file("m", verified="2020-01-01")
        r = self.cli("check")
        self.assertEqual(r.returncode, 0)
        self.assertIn("needs review", r.stdout)

    def test_review_writes_pending_report_with_read_only_agent(self):
        self.memory_file("m")
        fake = self.home / "bin/fakeclaude"
        fake.write_text(f"#!/bin/sh\necho \"$@\" > {self.home}/argv\ncat > {self.home}/prompt\necho '## Proposals\n- keep as is'\n")
        fake.chmod(0o755)
        self.env["AGENT_HYGIENE_CLAUDE"] = str(fake)
        r = self.cli("review")
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = (self.home / "argv").read_text()
        self.assertIn("--disallowedTools Edit,Write", argv)
        self.assertIn(str(self.mem / "m.md"), (self.home / "prompt").read_text())
        report = Path((self.home / "state/pending").read_text())
        self.assertIn("keep as is", report.read_text())
        notice = subprocess.run([sys.executable, str(ROOT / "hooks/hygiene_notice.py")], capture_output=True,
                                text=True, env=self.env)
        self.assertIn("unread memory review proposal", json.loads(notice.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.cli("ack").returncode, 0)
        self.assertFalse((self.home / "state/pending").exists())

    def test_review_with_nothing_to_do_skips_llm(self):
        self.memory_file("m", verified=dt.date.today().isoformat())
        self.env["AGENT_HYGIENE_CLAUDE"] = "/bin/false"
        r = self.cli("review")
        self.assertEqual(r.returncode, 0)
        self.assertIn("nothing to review", r.stdout)


class NoticeTest(Home):
    def notice(self, **env):
        r = subprocess.run([sys.executable, str(ROOT / "hooks/hygiene_notice.py")], capture_output=True, text=True,
                           env={**self.env, **env})
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else {}

    def test_silent_when_clean(self):
        self.memory_file("m", verified=dt.date.today().isoformat())
        self.assertEqual(self.notice(), {})

    def test_reports_stale_reference(self):
        (self.home / "agents/role.md").write_text("Use `gonetool`.\n")
        out = self.notice()
        self.assertIn("gonetool", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("agent-hygiene", out["systemMessage"])

    def test_reports_due_deadline(self):
        self.memory_file("m", verified=dt.date.today().isoformat(),
                         review_by=(dt.date.today() + dt.timedelta(days=5)).isoformat())
        self.assertIn("deadline", self.notice()["hookSpecificOutput"]["additionalContext"])

    def test_skipped_for_agent_to_agent(self):
        (self.home / "agents/role.md").write_text("Use `gonetool`.\n")
        self.assertEqual(self.notice(AGENT_TO_AGENT="1"), {})


if __name__ == "__main__":
    unittest.main()
