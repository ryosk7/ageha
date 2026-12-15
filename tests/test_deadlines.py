"""Deadlines learned from merged tasks, and the manager's report of a task past it (agentkit/deadlines.py; team/S8)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import deadlines, events, issues, manager, store, task, tunables  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

NOW = 2_000_000_000.0
MIN = 60.0


class DeadlinesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        old_root = store.ROOT
        store.ROOT = self.root / "agent-task"
        self.addCleanup(setattr, store, "ROOT", old_root)
        self.enterContext(mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.root / "facts")}))
        self.enterContext(mock.patch.object(manager.subprocess, "Popen"))
        self.enterContext(mock.patch.object(manager, "_improve"))
        self.enterContext(mock.patch.object(manager, "_recruit"))
        self.enterContext(mock.patch.object(manager, "_learn"))
        self.enterContext(mock.patch.object(task, "resting", return_value={}))
        self.clock = NOW
        self.enterContext(mock.patch.object(store.time, "time", side_effect=lambda: self.clock))

    def at(self, ts: float, tid: str, type_: str) -> None:
        self.clock = ts
        events.append(tid, type_)

    def task(self, tid: str, roadmap: str, status: Status = Status.RUNNING) -> Task:
        t = Task(id=tid, repo="/r", base="main", base_sha="0", mode="local", title=tid, status=status)
        t.save()
        front = f"roadmap: {roadmap}\n" if roadmap else ""
        (t.dir / "spec.md").write_text(f"---\ntitle: {tid}\nallowed_paths: [a.py]\n{front}---\n\nGoal.\n")
        return t

    def merged(self, tid: str, roadmap: str, lead: float, start: float = NOW - 86400) -> None:
        self.task(tid, roadmap, Status.MERGED)
        self.at(start, tid, "task_started")
        self.at(start + lead, tid, "merged")

    def running(self, tid: str, roadmap: str, start: float) -> Task:
        t = self.task(tid, roadmap)
        self.at(start, tid, "task_started")
        self.clock = NOW
        return t

    # G1
    def test_deadline_is_first_event_plus_margin_times_p90_of_its_roadmap(self):
        for i in range(1, 11):
            self.merged(f"m{i}", "team/S2", i * 10 * MIN)
        t = self.running("r", "team/S8", NOW - 5 * MIN)
        times = deadlines.lead_times(NOW)
        self.assertEqual(sorted(times["team"]), [i * 10 * MIN for i in range(1, 11)])
        self.assertEqual(len(times["*"]), 10)
        self.assertEqual(deadlines.deadline(t, NOW, times), NOW - 5 * MIN + 135 * MIN)

    # G5
    def test_learned_tunables_change_the_deadline_on_the_next_call(self):
        for i in range(1, 11):
            self.merged(f"m{i}", "team/S2", i * 10 * MIN)
        t = self.running("r", "team/S8", NOW)
        tunables.learn("deadline_margin", 2.0, "test", samples=5, now=NOW)
        self.assertEqual(deadlines.deadline(t, NOW, deadlines.lead_times(NOW)), NOW + 180 * MIN)
        tunables.learn("deadline_min_samples", 11, "test", samples=5, now=NOW)
        self.assertIsNone(deadlines.deadline(t, NOW, deadlines.lead_times(NOW)))
        tunables.learn("deadline_window_s", 86400, "test", samples=5, now=NOW)
        self.assertEqual(deadlines.lead_times(NOW + 2 * 86400), {})

    def test_the_registered_tunables(self):
        got = {n: (tunables.REGISTRY[n].start, tunables.REGISTRY[n].rail, tunables.REGISTRY[n].integer)
               for n in ("deadline_window_s", "deadline_margin", "deadline_min_samples")}
        self.assertEqual(got, {"deadline_window_s": (1209600, (86400, 7776000), True),
                               "deadline_margin": (1.5, (1.0, 4.0), False),
                               "deadline_min_samples": (5, (2, 100), True)})

    def test_exactly_the_sample_minimum_is_enough(self):
        for i in range(5):
            self.merged(f"x{i}", "x/S1", 10 * MIN)
            self.merged(f"y{i}", "y/S1", 1000 * MIN)
        times = deadlines.lead_times(NOW)
        x = self.running("rx", "x/S2", NOW)
        self.assertEqual(deadlines.deadline(x, NOW, times), NOW + 15 * MIN)  # its own group, not "*"
        z = self.running("rz", "z/S1", NOW)
        self.assertEqual(deadlines.deadline(z, NOW, {"*": [MIN] * 5}), NOW + 1.5 * MIN)
        self.assertIsNone(deadlines.deadline(z, NOW, {"z": [MIN] * 4, "*": [MIN] * 4}))

    def test_a_task_merged_exactly_at_the_window_edge_counts(self):
        window = tunables.value("deadline_window_s")
        self.merged("edge", "team/S1", MIN, start=NOW - window - MIN)
        self.assertEqual(deadlines.lead_times(NOW), {"team": [MIN], "*": [MIN]})
        self.assertEqual(deadlines.lead_times(NOW + 1), {})

    def test_a_group_with_few_samples_falls_back_to_all(self):
        for i in range(1, 11):
            self.merged(f"m{i}", "team/S2", i * 10 * MIN)
        for i in range(3):
            self.merged(f"o{i}", "other/S1", 1000 * MIN)
        t = self.running("r", "other/S3", NOW)
        times = deadlines.lead_times(NOW)
        self.assertEqual(len(times["other"]), 3)
        # "*": 10..100 min and three of 1000 min; nearest-rank p90 of 13 is the 12th: 1000 min
        self.assertEqual(deadlines.deadline(t, NOW, times), NOW + 1.5 * 1000 * MIN)
        self.assertEqual(deadlines.deadline(t, NOW, {"other": [MIN] * 3, "*": [MIN] * 4}), None)

    def test_old_unmerged_and_roadmapless_tasks(self):
        self.merged("old", "team/S2", MIN, start=NOW - 15 * 86400)
        self.merged("plain", "", 2 * MIN)
        self.task("stopped", "team/S2", Status.ERROR)
        self.at(NOW - 3600, "stopped", "task_started")
        broken = self.task("broken", "", Status.MERGED)
        (broken.dir / "spec.md").write_text("not a spec")
        self.at(NOW - 600, "broken", "task_started")
        self.at(NOW - 300, "broken", "merged")
        times = {g: sorted(xs) for g, xs in deadlines.lead_times(NOW).items()}
        self.assertEqual(times, {"": [2 * MIN, 300.0], "*": [2 * MIN, 300.0]})

    # G2, G3
    def team_history(self):
        for i in range(1, 11):
            self.merged(f"m{i}", "team/S2", i * 10 * MIN)

    def test_a_running_task_past_its_deadline_is_reported_and_filed(self):
        self.team_history()
        t = self.running("r", "team/S8", NOW - 140 * MIN)
        self.at(NOW - MIN, "r", "step")  # active: not idle-overdue
        self.clock = NOW
        out = manager.sweep(NOW, True)
        self.assertEqual([(a["task"], a["action"]) for a in out], [(t.short, "report")])
        self.assertEqual(out[0]["why"], "past its deadline (5 min over 1.5 x the p90 of similar merged tasks)")
        (i,) = issues.all()
        self.assertEqual((i.kind, i.key, out[0]["issue"]), ("task_overdue", "task:r:running", i.id))
        # known behaviour: the inbox line marks `running` as reported, so neither running rule reports it again
        self.assertEqual(manager.sweep(NOW, True), [])

    def test_exactly_at_the_deadline_is_not_past_it(self):
        self.team_history()
        self.running("r", "team/S8", NOW - 135 * MIN)
        self.at(NOW - MIN, "r", "step")
        self.clock = NOW
        self.assertEqual(manager.sweep(NOW, True), [])
        self.assertEqual(len(manager.sweep(NOW + 1, True)), 1)

    def test_dry_run_reports_without_filing(self):
        self.team_history()
        self.running("r", "team/S8", NOW - 140 * MIN)
        self.at(NOW - MIN, "r", "step")
        self.clock = NOW
        out = manager.sweep(NOW, False)
        self.assertTrue(out[0]["why"].startswith("past its deadline"))
        self.assertEqual([a["action"] for a in out], ["report"])
        self.assertEqual(issues.all(), [])

    def test_before_the_deadline_or_without_one_nothing_is_reported(self):
        self.running("early", "team/S8", NOW - 130 * MIN)
        self.at(NOW - MIN, "early", "step")  # active: not idle-overdue
        self.clock = NOW
        self.assertEqual(manager.sweep(NOW, True), [])  # no merged tasks: no deadline
        self.team_history()
        self.assertEqual(manager.sweep(NOW, True), [])  # 135 min not yet passed

    def test_the_idle_rule_wins_when_both_apply_with_the_real_tunables(self):
        self.team_history()
        t = self.running("r", "team/S8", NOW - 300 * MIN)
        self.assertLess(deadlines.deadline(t, NOW, deadlines.lead_times(NOW)), NOW)
        out = manager.sweep(NOW, True)
        self.assertEqual(out[0]["why"], f"running with no event for {int(300 * MIN)}s")

    def test_the_idle_rule_wins_when_both_apply(self):
        self.team_history()
        self.running("r", "team/S8", NOW - 140 * MIN)
        with mock.patch.object(manager.tunables, "value",
                               side_effect=lambda k: 60 if k == "manager_overdue_s" else 10**9):
            out = manager.sweep(NOW, True)
        self.assertEqual(out[0]["why"], f"running with no event for {int(140 * MIN)}s")


if __name__ == "__main__":
    unittest.main()
