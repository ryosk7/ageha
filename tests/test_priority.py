"""Roadmap team/S8 (D-0058): priority reviews are due at set moments, and each review is recorded with its reason."""

import io
import json
import multiprocessing
import os
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import cli  # noqa: E402
from agentkit import events, priority, store  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

NOW = 1_800_000_000.0


class PriorityFixture(unittest.TestCase):
    """A temp store.ROOT with hand-made tasks and events; nothing touches the real state dirs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.env = mock.patch.dict(os.environ, {"AGENTKIT_STATE_DIR": str(self.state),
                                                "XDG_CONFIG_HOME": str(self.base / "config"),
                                                "AGEHA_SETTINGS_DIR": str(self.base / "settings"),
                                                "AGEHA_ONBOARDING": "0", "AGEHA_REX": "0"})
        self.env.start()
        self.root = mock.patch.object(store, "ROOT", self.state)
        self.root.start()
        self.decisions = self.base / "decisions"
        self.decisions.mkdir()

    def tearDown(self):
        self.root.stop()
        self.env.stop()
        self.tmp.cleanup()

    def task(self, task_id: str, roadmap: str | None = None, resumed_from: str | None = None) -> None:
        Task(id=task_id, repo="/r", base="main", base_sha="0", mode="local", title=task_id, status=Status.ESCALATED,
             resumed_from=resumed_from, context={"roadmap": roadmap} if roadmap else {}).save()

    def event(self, task_id: str, type_: str, ts: float, **payload) -> None:
        with closing(events._connect()) as con:
            seq = con.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE task_id = ?", (task_id,)).fetchone()[0]
            con.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?)", (task_id, seq, ts, type_, json.dumps(payload)))

    def decision(self, d: Path, name: str, mtime: float) -> Path:
        f = d / name
        f.write_text("x\n")
        os.utime(f, (mtime, mtime))
        return f

    def lines(self, now: float = NOW, dirs: list[Path] | None = None) -> list[str]:
        return priority.due(now, [self.decisions] if dirs is None else dirs)[0]

    def review(self, now: float = NOW, dirs: list[Path] | None = None) -> None:
        moments, until, decisions_until = priority.due(now, [self.decisions] if dirs is None else dirs)
        priority.record("reviewed", moments, until, decisions_until, now)


class DueTest(PriorityFixture):
    def test_each_moment_once_in_order_with_short_ids(self):  # G1
        self.task("t-merge", roadmap="team/S8")
        self.task("t-plain")
        self.task("t-late")
        self.event("t-late", "stopped", 10, reason="timeout")
        self.event("t-merge", "merged", 20)
        self.event("t-plain", "merged", 21)
        self.event("t-plain", "model_unavailable", 30, model="m1", kind="rate_limited")
        self.decision(self.decisions, "D-0001.md", 40)
        self.assertEqual(self.lines(), [f"step merged: team/S8 ({store.short_id('t-merge')})",
                                        f"task ran out of time: {store.short_id('t-late')}",
                                        "model out of service: m1", "new decision: D-0001"])

    def test_after_record_only_later_events(self):  # G2
        self.task("a", roadmap="r/S1")
        self.task("b", roadmap="r/S2")
        self.event("a", "merged", 10)
        self.review()
        self.assertEqual(self.lines(now=NOW + 60), [])
        self.event("b", "merged", 20)
        self.assertEqual(self.lines(now=NOW + 60), [f"step merged: r/S2 ({store.short_id('b')})"])
        self.assertEqual(self.lines(now=NOW + 24 * 3600 + 1), [f"step merged: r/S2 ({store.short_id('b')})"])
        self.assertEqual(json.loads((self.state / "priority.json").read_text())[0]["covered_until"], 10)

    def test_stopped_resumed_and_stopped_again_is_stopped_twice(self):  # G3
        self.task("first")
        self.task("second", resumed_from="first")
        self.event("first", "stopped", 10, reason="no_progress")
        self.assertEqual(self.lines(), [])
        self.event("second", "stopped", 20, reason="max_rounds")
        self.assertEqual(self.lines(), [f"task stopped twice: {store.short_id('second')}"])

    def test_three_stops_list_stopped_twice_once(self):
        self.task("a")
        self.task("b", resumed_from="a")
        self.task("c", resumed_from="b")
        for tid, ts in (("a", 10), ("b", 20), ("c", 30)):
            self.event(tid, "stopped", ts, reason="no_progress")
        self.assertEqual(self.lines(), [f"task stopped twice: {store.short_id('b')}"])

    def test_second_stop_that_times_out_is_only_ran_out_of_time(self):
        self.task("a")
        self.event("a", "stopped", 10, reason="no_progress")
        self.event("a", "stopped", 20, reason="timeout")
        self.assertEqual(self.lines(), [f"task ran out of time: {store.short_id('a')}"])

    def test_model_listed_once_and_covered_by_a_review(self):
        self.task("a")
        self.task("b")
        self.event("a", "model_unavailable", 10, model="m1", kind="rate_limited")
        self.event("b", "model_unavailable", 20, model="m1", kind="unavailable")
        self.assertEqual(self.lines(), ["model out of service: m1"])
        self.review()
        self.assertEqual(self.lines(), [])

    def test_decision_in_a_directory_not_passed_is_listed_later(self):
        other = self.base / "personal"
        other.mkdir()
        self.decision(self.decisions, "D-0001.md", 10)
        self.decision(other, "P-0001.md", 20)
        self.review(dirs=[self.decisions])
        self.assertEqual(self.lines(dirs=[self.decisions, other]), ["new decision: P-0001"])
        self.review(dirs=[self.decisions, other])
        self.decision(other, "P-0002.md", 30)
        self.assertEqual(self.lines(dirs=[self.decisions, other]), ["new decision: P-0002"])

    def test_readme_and_dotfiles_are_not_decisions(self):
        self.decision(self.decisions, "D-0001.md", 10)
        self.review()
        self.decision(self.decisions, "README.md", 50)
        self.decision(self.decisions, ".gitkeep", 50)
        self.decision(self.decisions, "notes.md", 50)
        self.assertEqual(self.lines(), [])
        self.assertEqual(priority.due(NOW, [self.decisions])[2], {str(self.decisions.resolve()): 10})

        self.decision(self.decisions, "D-0002.md\n", 50)
        self.assertEqual(priority.due(NOW, [self.decisions]), ([], 0.0, {str(self.decisions.resolve()): 10}))

    def test_same_directory_by_two_paths_is_listed_once(self):
        link = self.base / "link"
        link.symlink_to(self.decisions)
        self.decision(self.decisions, "D-0001.md", 10)
        self.assertEqual(priority.due(NOW, [self.decisions, link]),
                         (["new decision: D-0001"], 0.0, {str(self.decisions.resolve()): 10}))


def _record_many(root: str, tag: str) -> None:
    store.ROOT = Path(root)
    for i in range(20):
        priority.record(f"{tag}-{i}", [], 0.0, {f"/{tag}/{i}": float(i)}, NOW)


class RecordTest(PriorityFixture):
    def test_overlapping_records_from_two_processes_keep_every_entry(self):
        procs = [multiprocessing.Process(target=_record_many, args=(str(self.state), tag)) for tag in ("p", "q")]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
            self.assertEqual(p.exitcode, 0)
        rec = json.loads((self.state / "priority.json").read_text())
        self.assertEqual(sorted((r["reason"], r["decisions_until"]) for r in rec),
                         sorted((f"{t}-{i}", {f"/{t}/{i}": float(i)}) for t in ("p", "q") for i in range(20)))


class CliTest(PriorityFixture):
    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(cli, "_decision_dirs", return_value=[]):
            rc = cli.main(["priority", *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_lists_then_done_records_and_prints(self):
        self.task("a", roadmap="team/S8")
        self.event("a", "merged", 10)
        step = f"step merged: team/S8 ({store.short_id('a')})"
        rc, out, _ = self.main()
        self.assertEqual((rc, out), (0, step + "\n"))
        rc, out, _ = self.main("done", "nothing to reorder")
        self.assertEqual((rc, out), (0, step + "\nRecorded.\n"))
        rec = json.loads((self.state / "priority.json").read_text())
        self.assertEqual([(r["reason"], r["moments"]) for r in rec], [("nothing to reorder", [step])])
        self.assertLessEqual(rec[0]["at"], time.time())
        self.assertEqual(self.main(), (0, "No priority review is due.\n", ""))

    def test_done_without_reason_exits_2_and_records_nothing(self):  # G4
        rc, _, err = self.main("done")
        self.assertEqual(rc, 2)
        self.assertIn("ageha priority", err)
        self.assertFalse((self.state / "priority.json").exists())


if __name__ == "__main__":
    unittest.main()
