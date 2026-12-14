"""team/S7: an approval from the terminal returns at once; the merge runs on in a forked, detached child (G1-G3, G5, G6).

The merge (`task._finalize`) is patched with a fake that blocks until the test creates a release file: the merge
runs in another process, so the signal crosses processes through the file system. The forked children inherit the
patches and always end with os._exit (task._fork_merge); the test reaps them with os.waitpid.
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import approval  # noqa: E402
from agentkit import events, graph, human, rexui, spec, store, task, tracing  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

DEADLINE = 30.0


def _wait_for(path: Path) -> None:
    end = time.monotonic() + DEADLINE
    while not path.exists():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {path}")
        time.sleep(0.01)


class BackgroundApproveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.gates = self.tmp / "gates"
        self.gates.mkdir()
        self.order = self.tmp / "order"
        self.fail = set()
        self.children: list[int] = []
        self.patches = [
            mock.patch.object(store, "ROOT", self.state),
            mock.patch.object(rexui, "_handoff", rexui.Handoff()),
            mock.patch.object(human, "human_terminal", return_value=True),
            mock.patch.object(tracing, "begin", return_value=mock.MagicMock()),
            mock.patch.object(graph, "awaits_approval", return_value=False),
            mock.patch.object(spec, "parse", return_value=None),
            mock.patch.object(task, "_finalize", side_effect=self._fake_finalize),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        for name in [p.name[:-len(".started")] for p in self.gates.glob("*.started")]:
            (self.gates / f"{name}.release").touch()
        for pid in self.children:
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_finalize(self, t, _spec, approved_by_human, report=True, on_resume=None):
        (self.gates / f"{t.id}.started").touch()
        _wait_for(self.gates / f"{t.id}.release")
        if t.id in self.fail:
            raise RuntimeError("boom in the merge")
        with open(self.order, "a") as f:
            f.write(t.id + "\n")
        t.finish(Status.MERGED, "merged by the fake")
        events.append(t.id, "merged", commit="0" * 40, human=approved_by_human)
        return 0

    def _held(self, task_id: str) -> Task:
        wt = self.tmp / "wt" / task_id
        wt.mkdir(parents=True)
        t = Task(id=task_id, repo=str(self.tmp / "repo"), base="main", base_sha="0" * 40, mode="local",
                 title=f"Task {task_id}", status=Status.NEEDS_HUMAN, branch=f"agent/{task_id}", worktree=str(wt))
        t.save()
        (t.dir / "spec.md").write_text("---\ntitle: x\n---\n")
        (t.dir / "logs").mkdir()  # a real held task already has logs/ from its rounds
        (t.dir / "logs" / "implement-1.log").write_text("round 1\n")
        return t

    def _approve(self, task_id: str) -> tuple[int, int]:
        rc = task.approve(task_id, via="terminal", report=False, background=True)
        pid = [e for e in events.for_task(task_id) if e.type == "merge_started"][-1].payload["pid"]
        self.children.append(pid)
        return rc, pid

    def _reap(self, pid: int) -> int:
        _, status = os.waitpid(pid, 0)
        self.children.remove(pid)
        return os.waitstatus_to_exitcode(status)

    def test_g1_background_approval_returns_before_the_merge_and_the_task_merges_afterwards(self):
        self._held("t-a")
        rc, pid = self._approve("t-a")
        self.assertEqual(rc, 0)
        _wait_for(self.gates / "t-a.started")
        self.assertEqual(store.load("t-a").status, Status.NEEDS_HUMAN)  # returned while the merge still runs
        types = [e.type for e in events.for_task("t-a")]
        self.assertEqual(types[-2:], ["approved", "merge_started"])
        (self.gates / "t-a.release").touch()
        self.assertEqual(self._reap(pid), 0)
        self.assertEqual(store.load("t-a").status, Status.MERGED)
        self.assertTrue((store.load("t-a").dir / "logs" / "merge.log").is_file())
        self.assertTrue((store.load("t-a").dir / "logs" / "implement-1.log").is_file())
        self.assertFalse(task.merging(store.load("t-a")))

    def test_approval_approve_in_the_background_is_not_classified_as_merged(self):
        self._held("t-a")
        result = approval.approve("t-a", "terminal", report=False, background=True)
        pid = [e for e in events.for_task("t-a") if e.type == "merge_started"][-1].payload["pid"]
        self.children.append(pid)
        self.assertEqual((result.kind, result.code), ("background", 0))
        self.assertEqual(result.task.status, Status.NEEDS_HUMAN)
        (self.gates / "t-a.release").touch()
        self.assertEqual(self._reap(pid), 0)

    def test_terminal_review_through_the_real_approve_prints_the_background_line_not_merged(self):
        self._held("t-a")
        lines = []
        with mock.patch("ageha.views.approval_summary", return_value="summary"):
            rc = approval.review("t-a", via="terminal", ask=lambda _q: "y",
                                 out=mock.Mock(write=lambda s: lines.append(s), flush=lambda: None))
        self.assertEqual(rc, 0)
        pid = [e for e in events.for_task("t-a") if e.type == "merge_started"][-1].payload["pid"]
        self.children.append(pid)
        text = "".join(lines)
        self.assertIn("Approved. Merging in the background; `ageha watch` shows its progress.", text)
        self.assertNotIn("Merged.", text)
        (self.gates / "t-a.release").touch()
        self.assertEqual(self._reap(pid), 0)

    def test_a_finished_unreaped_child_is_not_counted_as_merging(self):
        self._held("t-a")
        self.fail.add("t-a")
        _, pid = self._approve("t-a")
        (self.gates / "t-a.release").touch()
        end = time.monotonic() + DEADLINE
        while task.merging(store.load("t-a")):  # the ended child is reaped by merging(), not left a zombie
            if time.monotonic() > end:
                raise AssertionError("the ended merge child still counts as merging")
            time.sleep(0.01)
        self.children.remove(pid)
        self.assertEqual(len([e for e in events.for_task("t-a") if e.type == "merge_failed"]), 1)
        self.assertEqual([t.id for t in approval.candidates()], ["t-a"])

    def test_g2_human_check_runs_before_the_fork(self):
        self._held("t-a")
        with mock.patch.object(human, "human_terminal", return_value=False), \
                mock.patch.object(os, "fork", side_effect=AssertionError("forked")):
            with self.assertRaises(human.NotHuman):
                task.approve("t-a", via="terminal", report=False, background=True)
        self.assertEqual(events.for_task("t-a"), [])
        self.assertEqual(store.load("t-a").status, Status.NEEDS_HUMAN)

    def test_g3_a_merge_that_raises_in_the_child_leaves_merge_failed_and_the_task_not_merged(self):
        self._held("t-a")
        self.fail.add("t-a")
        _, pid = self._approve("t-a")
        (self.gates / "t-a.release").touch()
        self.assertEqual(self._reap(pid), 1)
        failed = [e for e in events.for_task("t-a") if e.type == "merge_failed"]
        self.assertEqual(len(failed), 1)
        self.assertIn("boom in the merge", failed[0].payload["error"])
        self.assertEqual(store.load("t-a").status, Status.NEEDS_HUMAN)
        self.assertIn("boom in the merge", (store.load("t-a").dir / "logs" / "merge.log").read_text())

    def test_g5_two_background_merges_run_one_after_another_in_approval_order(self):
        self._held("t-a")
        self._held("t-b")
        _, pid_a = self._approve("t-a")
        _wait_for(self.gates / "t-a.started")  # A holds the merge lock
        _, pid_b = self._approve("t-b")
        (self.gates / "t-b.release").touch()  # B's merge would finish at once if it could start
        time.sleep(0.5)
        self.assertFalse((self.gates / "t-b.started").exists())
        (self.gates / "t-a.release").touch()
        self.assertEqual(self._reap(pid_a), 0)
        self.assertEqual(self._reap(pid_b), 0)
        self.assertEqual(self.order.read_text().split(), ["t-a", "t-b"])
        self.assertEqual(store.load("t-b").status, Status.MERGED)

    def test_g6_a_task_being_merged_is_not_offered_approved_or_discarded(self):
        self._held("t-a")
        self._held("t-b")
        _, pid = self._approve("t-a")
        _wait_for(self.gates / "t-a.started")
        self.assertTrue(task.merging(store.load("t-a")))
        self.assertEqual([t.id for t in approval.candidates()], ["t-b"])
        before = [e.type for e in events.for_task("t-a")]
        for act in (lambda: task.approve("t-a", via="terminal", report=False, background=True),
                    lambda: task.discard("t-a")):
            with self.assertRaises(SystemExit) as ctx:
                act()
            self.assertIn("already being merged in the background", str(ctx.exception))
            self.assertIn(f"pid {pid}", str(ctx.exception))
        self.assertEqual([e.type for e in events.for_task("t-a")], before)
        self.assertEqual(store.load("t-a").status, Status.NEEDS_HUMAN)
        self.assertTrue(Path(store.load("t-a").worktree).is_dir())
        (self.gates / "t-a.release").touch()
        self.assertEqual(self._reap(pid), 0)
        self.assertEqual(store.load("t-a").status, Status.MERGED)

    def test_terminal_review_prints_the_background_line_and_chat_stays_in_the_foreground(self):
        seen = []

        def fake_approve(task_id, via, report=True, background=False):
            seen.append((via, background))
            return approval.Result(kind="background" if background else "merged", code=0, task=store.load(task_id))

        self._held("t-a")
        lines = []
        with mock.patch.object(approval, "approve", side_effect=fake_approve), \
                mock.patch("ageha.views.approval_summary", return_value="summary"):
            for via in ("terminal", "chat"):
                rc = approval.review("t-a", via=via, ask=lambda _q: "y",
                                     out=mock.Mock(write=lambda s: lines.append(s), flush=lambda: None))
                self.assertEqual(rc, 0)
        self.assertEqual(seen, [("terminal", True), ("chat", False)])
        text = "".join(lines)
        self.assertIn("Approved. Merging in the background; `ageha watch` shows its progress.", text)
        self.assertIn("Merged.", text)


if __name__ == "__main__":
    unittest.main()
