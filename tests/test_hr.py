"""HR's missed-findings measure and its proposals (agentkit/hr.py, `ageha hr`; roadmap team/S4, D-0050)."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentkit import bots, events, hr, issues, store  # noqa: E402

RUN = "import sys; sys.path.insert(0, sys.argv.pop(1)); from ageha.cli import main; sys.exit(main())"


def blocking(reviewer: str) -> dict:
    return {"severity": "blocking", "reviewer": reviewer, "summary": "s", "reproduction": "run it"}


def review(task_id: str, reviewers: list[str], findings: list[dict], **extra) -> None:
    events.append(task_id, "reviewed", round=1, verdict="changes_requested", reviewers=reviewers,
                  blocking=sum(f["severity"] == "blocking" for f in findings), findings=findings, **extra)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.root = mock.patch.object(store, "ROOT", self.state)
        self.root.start()
        self.settings = mock.patch.dict(os.environ, {"AGENTKIT_STATE_DIR": str(self.state),
                                                     "AGEHA_SETTINGS_DIR": str(self.base / "settings")})
        self.settings.start()

    def tearDown(self):
        self.settings.stop()
        self.root.stop()
        self.tmp.cleanup()

    def six_rounds(self) -> None:
        for n in range(6):
            review(f"t{n}", ["A", "B"], [blocking("A"), blocking("A")])

    def ageha(self, *args):
        env = {**os.environ, "AGENTKIT_STATE_DIR": str(self.state), "AGEHA_SETTINGS_DIR": str(self.base / "settings"),
               "AGEHA_ONBOARDING": "0", "AGENT_TO_AGENT": "1"}
        return subprocess.run([sys.executable, "-I", "-c", RUN, str(ROOT), "hr", *args],
                              capture_output=True, text=True, env=env, cwd=self.base, timeout=60)


class MissedTest(Fixture):
    def test_g1_the_reviewer_who_missed_gets_a_proposal(self):
        self.six_rounds()
        now = time.time()
        self.assertEqual(hr.missed(now), {"A": (0, 6), "B": (6, 6)})
        [line] = hr.proposals(now)
        self.assertEqual(line, "B missed 6 of 6 blocking findings other reviewers found in 14 days; "
                               "propose another model for the review role")

    def test_g2_one_reviewer_or_no_blocking_finding_is_no_chance(self):
        review("solo", ["A"], [blocking("A")])
        review("calm", ["A", "B"], [])
        minor = {**blocking("A"), "severity": "minor", "downgraded": "blocking needs a reproduction"}
        review("downgraded", ["A", "B"], [minor])
        self.assertEqual(hr.missed(time.time()), {})
        self.assertEqual(hr.proposals(time.time()), [])

    def test_unavailable_reviewers_get_no_chance(self):
        review("t", ["A"], [blocking("A")], unavailable={"B": "rate limited"})
        review("u", ["A", "C"], [blocking("A")], unavailable={"B": "rate limited"})
        self.assertEqual(hr.missed(time.time()), {"A": (0, 1), "C": (1, 1)})

    def test_second_session_is_keyed_as_recorded(self):
        for n in range(5):
            review(f"t{n}", ["A", "A#2"], [blocking("A")])
        now = time.time()
        self.assertEqual(hr.missed(now), {"A": (0, 5), "A#2": (5, 5)})
        self.assertEqual([p.split(" ")[0] for p in hr.proposals(now)], ["A#2"])

    def test_below_min_chances_or_half_gives_no_proposal(self):
        for n in range(4):
            review(f"t{n}", ["A", "B"], [blocking("A")])
        self.assertEqual(hr.proposals(time.time()), [])  # 4 chances < 5
        review("t4", ["A", "B"], [blocking("B")])
        review("t5", ["A", "B"], [blocking("B")])
        review("t6", ["A", "B"], [blocking("B")])
        review("t7", ["A", "B"], [blocking("B")])
        self.assertEqual(hr.missed(time.time()), {"A": (4, 8), "B": (4, 8)})
        self.assertEqual(hr.proposals(time.time()), [])  # exactly one half is not above it

    def test_events_older_than_the_window_do_not_count(self):
        self.six_rounds()
        later = time.time() + 15 * 86400
        self.assertEqual(hr.missed(later), {})
        self.assertEqual(hr.missed(later, days=30), {"A": (0, 6), "B": (6, 6)})


class RunTest(Fixture):
    def test_run_without_act_files_nothing(self):
        self.six_rounds()
        self.assertEqual(len(hr.run(time.time(), act=False)), 1)
        self.assertEqual(issues.all(), [])

    def test_g3_file_once_per_reviewer(self):
        self.six_rounds()
        lines = hr.run(time.time(), act=True)
        hr.run(time.time(), act=True)
        [issue] = issues.all()
        self.assertEqual((issue.title, issue.body, issue.kind, issue.filed_by, issue.key),
                         (lines[0][:100], lines[0], "hr_proposal", "hr", "hr:review:B"))
        self.assertEqual([h["what"] for h in issue.history], ["filed", "seen_again"])

    def test_cli_prints_table_and_files_with_flag(self):
        self.six_rounds()
        out = self.ageha()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("A 0/6 0.00", out.stdout)
        self.assertIn("B 6/6 1.00", out.stdout)
        self.assertIn("B missed 6 of 6", out.stdout)
        self.assertEqual(issues.all(), [])
        out = self.ageha("--file")
        self.assertEqual(out.returncode, 0, out.stderr)
        out = self.ageha("--file")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(len(issues.all()), 1)

    def test_g4_nothing_but_the_issue_store_and_event_log_is_written(self):
        self.six_rounds()
        before = {p for p in self.base.rglob("*") if p.is_file()}
        hr.run(time.time(), act=True)
        after = {p for p in self.base.rglob("*") if p.is_file()} - before
        self.assertTrue(after)
        self.assertTrue(all(p.parent == issues.root() for p in after), sorted(map(str, after)))
        self.assertNotIn("models.json", json.dumps(sorted(map(str, after))))


if __name__ == "__main__":
    unittest.main()


BOT_MD = "---\nname: {name}\ntitle: {title}\nrole: builder\ntools: read\n---\nDo the work.\n"


def hire(name: str, **over) -> dict:
    return {"name": name, "title": "Keeps instructions tidy", "role": "custom", "tools": "read",
            "owns": ["hygiene_over_budget"], "triggers": ["weekly", "event:hygiene_over_budget"],
            "instructions": "Tidy the instruction files when they pass their budget.",
            "evidence": ["instructions ~/.claude/CLAUDE.md: 2600 / 2400 bytes OVER BUDGET"], **over}


class RecruitFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.bot("builder", "Implements small tasks")
        for p in (mock.patch.dict(os.environ, {"AGEHA_STATE_DIR": str(self.base / "chatstate")}),
                  mock.patch.object(hr, "_hygiene", return_value=["memory needs review (40 days old): m.md"]),
                  mock.patch.object(hr.task, "_available_cast",
                                    return_value=mock.Mock(architect=mock.Mock(name="architect")))):
            p.start()
            self.addCleanup(p.stop)

    def bot(self, name: str, title: str) -> None:
        d = self.base / "settings" / "bots" / name
        d.mkdir(parents=True)
        (d / "AGENTS.md").write_text(BOT_MD.format(name=name, title=title))

    def answer(self, reply: dict):
        p = mock.patch.object(hr.agents, "judge_call", return_value=reply)
        self.addCleanup(p.stop)
        return p.start()


class DigestTest(RecruitFixture):
    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def test_g1_every_section_is_there(self):
        now = time.time()
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "Tidy the global instructions by hand")
        self.git("commit", "-q", "--allow-empty", "-m", "Add the manager (#121)")
        (self.repo / "docs" / "decisions").mkdir(parents=True)
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        (self.repo / "docs" / "decisions" / "D-0099.md").write_text(
            f"---\nid: D-0099\ndate: {today}\narea: bots\n---\nHR recruits. More text.\n")
        (self.repo / "docs" / "decisions" / "D-0001.md").write_text(
            "---\nid: D-0001\ndate: 2020-01-01\narea: global\n---\nAn old one.\n")
        (self.repo / "docs" / "roadmaps").mkdir()
        (self.repo / "docs" / "roadmaps" / "team.md").write_text(
            "---\nname: team\ngoal: g\n---\n## Steps\n\n### S1: Done thing\nstatus: done\npurpose: p\n\n"
            "### S2: The editor\nstatus: todo\npurpose: p\n")
        issues.file("Instructions over budget", "body", "hygiene_over_budget", "manager")
        store.Task(id="t1", repo="/r", base="main", base_sha="0", mode="local", title="t1").save()
        from ageha import chatlog
        chatlog.ChatLog().add_message("you", "please tidy the memory files again")
        text = hr.digest(now, self.repo)
        for needle in ("## Issues, last 14 days", "I-0001 hygiene_over_budget filed_by=manager state=open",
                       "## Stopped tasks, last 14 days", "last 14 days: merged",
                       "Tidy the global instructions by hand", "please tidy the memory files again",
                       "D-0099", "HR recruits", "team/S2: The editor", "memory needs review",
                       "builder: Implements small tasks (role builder, tools read)"):
            self.assertIn(needle, text)
        for absent in ("Add the manager (#121)", "D-0001", "Done thing"):
            self.assertNotIn(absent, text)

    def test_g1_a_missing_chat_db_or_repository_gives_empty_sections(self):
        text = hr.digest(time.time(), self.repo)
        self.assertIn("## The person's chat messages, last 14 days\n\n", text)
        self.assertIn("## Work by hand (direct commits on main), last 14 days\n\n", text)
        self.assertFalse((self.base / "chatstate" / "chat.db").exists())

    def test_sections_are_capped_by_the_tunable(self):
        for n in range(12):
            issues.file(f"issue {n}", "b", f"kind{n}", "manager")
        with mock.patch.object(hr.tunables, "value", return_value=10):
            text = hr.digest(time.time(), self.repo)
        self.assertIn("I-0012 kind11", text)  # newest first
        self.assertNotIn("I-0002 kind1 ", text)


class RecruitTest(RecruitFixture):
    def test_g2_files_a_hire_and_a_retirement_and_writes_the_draft(self):
        call = self.answer({"hires": [hire("tidier"), hire("builder")],
                            "retire": [{"name": "builder", "evidence": ["no task used builder in 14 days"]}]})
        lines = hr.recruit(time.time(), self.repo, act=True)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[1], "architect")
        self.assertIs(call.call_args.args[4], hr.RECRUIT_SCHEMA)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("hire tidier (custom, tools read)"))
        self.assertTrue(lines[1].startswith("retire builder: no task used builder"))
        got = {(i.kind, i.key, i.filed_by, i.state) for i in issues.all()}
        self.assertEqual(got, {("hr_hire", "hire:tidier", "hr", "open"), ("hr_retire", "retire:builder", "hr", "open")})
        draft = self.state / "hr" / "tidier" / "AGENTS.md"
        text = draft.read_text()
        self.assertTrue(text.startswith("---\nname: tidier\ntitle: Keeps instructions tidy\nrole: custom\ntools: read\n"))
        self.assertTrue(text.endswith("---\nTidy the instruction files when they pass their budget.\n"))
        parsed = bots._parse(text, draft)  # the draft is what `ageha hire` reads
        self.assertEqual(parsed.owns, ("hygiene_over_budget",))
        self.assertEqual(parsed.triggers, ("weekly", "event:hygiene_over_budget"))
        [hired] = [i for i in issues.all() if i.kind == "hr_hire"]
        self.assertIn("OVER BUDGET", hired.body)
        self.assertIn(text, hired.body)
        self.assertFalse((self.base / "settings" / "bots" / "tidier").exists())  # no bot is created
        self.assertFalse(hr.due(time.time()))

    def test_g2_a_second_run_is_seen_again_not_new(self):
        self.answer({"hires": [hire("tidier")], "retire": [{"name": "builder", "evidence": ["unused"]}]})
        hr.recruit(time.time(), self.repo, act=True)
        hr.recruit(time.time(), self.repo, act=True)
        self.assertEqual(len(issues.all()), 2)
        for i in issues.all():
            self.assertEqual([h["what"] for h in i.history], ["filed", "seen_again"])

    def test_bad_names_are_dropped_and_a_dry_run_files_nothing(self):
        self.answer({"hires": [hire("Bad Name"), hire("../x")], "retire": [{"name": "ghost", "evidence": []}]})
        self.assertEqual(hr.recruit(time.time(), self.repo, act=True), [])
        self.assertEqual(issues.all(), [])
        self.answer({"hires": [hire("tidier")], "retire": []})
        (self.state / "hr" / "last_recruit").unlink()
        self.assertEqual(len(hr.recruit(time.time(), self.repo, act=False)), 1)
        self.assertEqual(issues.all(), [])
        self.assertFalse((self.state / "hr" / "tidier").exists())
        self.assertTrue(hr.due(time.time()))

    def test_a_failed_call_still_writes_the_stamp(self):
        p = mock.patch.object(hr.agents, "judge_call", side_effect=hr.agents.AgentError("limit", kind="rate_limited"))
        p.start()
        self.addCleanup(p.stop)
        [line] = hr.recruit(time.time(), self.repo, act=True)
        self.assertTrue(line.startswith("architect failed (rate_limited)"))
        self.assertFalse(hr.due(time.time()))


class DueTest(Fixture):
    def test_g3_due_without_stamp_not_within_a_day_due_after(self):
        now = time.time()
        self.assertTrue(hr.due(now))
        stamp = self.state / "hr" / "last_recruit"
        stamp.parent.mkdir(parents=True)
        stamp.write_text("x")
        os.utime(stamp, (now, now))
        self.assertFalse(hr.due(now + 3600))
        self.assertTrue(hr.due(now + 86400))
