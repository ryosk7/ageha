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

from agentkit import events, hr, issues, store  # noqa: E402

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
