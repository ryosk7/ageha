"""The manager files what it cannot resolve in the shared issue store (agentkit/manager.py; team/S2, D-0054)."""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import issues, manager, store, task  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

NOW = 2_000_000_000.0


class ManagerIssuesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_root = store.ROOT
        store.ROOT = self.root / "agent-task"
        patches = [
            mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.root / "facts")}),
            mock.patch.object(manager.subprocess, "Popen"),
            mock.patch.object(task, "resting", return_value={}),
            mock.patch.object(store.time, "time", return_value=NOW),
            mock.patch.object(manager, "_improve"),
            mock.patch.object(manager, "_recruit"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        store.ROOT = self._old_root
        self.tmp.cleanup()

    def task(self, tid: str, status: Status, stop_reason=None, message="", title=None) -> Task:
        t = Task(id=tid, repo="/r", base="main", base_sha="0", mode="local", title=title or tid, status=status,
                 stop_reason=stop_reason, message=message, created=NOW)
        t.save()
        return t

    def sweep(self, act=True):
        return manager.sweep(NOW, act)

    # G1
    def test_a_stopped_task_files_one_issue_and_the_key_deduplicates(self):
        t = self.task("a", Status.ESCALATED, "consult", "m" * 2500, title="T" * 100)
        out = self.sweep()
        self.assertEqual(len(out), 1)
        filed = issues.all()
        self.assertEqual(len(filed), 1)
        i = filed[0]
        self.assertEqual(out[0]["issue"], i.id)
        self.assertEqual(i.title, f"{t.short} escalated (consult): {'T' * 80}")
        self.assertEqual(i.body, "m" * 2000 + "\n\n" + out[0]["why"])
        self.assertEqual((i.kind, i.filed_by, i.task, i.key, i.state),
                         ("task_stopped", "manager", "a", "task:a:escalated", "open"))
        # the inbox check skips it on the next sweep; without the inbox, the key keeps a second issue out
        self.assertEqual(self.sweep(), [])
        manager.inbox_path().unlink()
        again = self.sweep()
        self.assertEqual(again[0]["issue"], i.id)
        filed = issues.all()
        self.assertEqual(len(filed), 1)
        self.assertEqual([h["what"] for h in filed[0].history], ["filed", "seen_again"])

    def test_an_overdue_running_task_is_filed_as_overdue(self):
        self.task("r", Status.RUNNING)
        with mock.patch.object(manager.tunables, "value",
                               side_effect=lambda k: -1 if k == "manager_overdue_s" else 10**9):
            out = self.sweep()
        self.assertEqual([a["action"] for a in out], ["report"])
        (i,) = issues.all()
        self.assertEqual((i.kind, i.key), ("task_overdue", "task:r:running"))
        self.assertEqual(out[0]["issue"], i.id)

    def test_an_error_stop_without_a_worktree_is_filed(self):
        self.task("e", Status.ERROR, "timeout")
        out = self.sweep()
        (i,) = issues.all()
        self.assertEqual((i.kind, i.key, out[0]["issue"]), ("task_stopped", "task:e:error", i.id))

    # G2
    def test_dry_run_files_nothing(self):
        self.task("a", Status.ESCALATED, "consult")
        out = self.sweep(act=False)
        self.assertEqual([a["action"] for a in out], ["report"])
        self.assertNotIn("issue", out[0])
        self.assertEqual(issues.all(), [])

    # G3
    def test_a_failing_store_does_not_stop_the_sweep(self):
        shorts = sorted(self.task(tid, Status.ESCALATED, "consult").short for tid in ("a", "b"))
        err = io.StringIO()
        with mock.patch.object(manager.issues, "file", side_effect=OSError("disk full")), redirect_stderr(err):
            out = self.sweep()
        self.assertEqual(sorted(a["task"] for a in out), shorts)
        self.assertTrue(all("issue" not in a for a in out))
        self.assertEqual(sorted(d["task"] for d in manager.inbox()), shorts)
        lines = err.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("OSError: disk full", lines[0])

    # G5
    def test_a_task_waiting_for_the_person_is_never_filed(self):
        shorts = sorted([self.task("h", Status.NEEDS_HUMAN).short,
                         self.task("g", Status.NEEDS_HUMAN, "gate_failure", "verify failed").short])
        out = self.sweep()
        self.assertEqual(sorted((a["task"], a["action"]) for a in out), [(s, "report") for s in shorts])
        self.assertTrue(all("issue" not in a for a in out))
        self.assertEqual(sorted(d["task"] for d in manager.inbox()), shorts)
        self.assertEqual(issues.all(), [])


if __name__ == "__main__":
    unittest.main()
