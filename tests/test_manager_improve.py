"""The manager lets the improvement bot work one open issue per sweep (agentkit/manager.py `_improve`; team/S9)."""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import manager, queue, store, task  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

NOW = 2_000_000_000.0


class ManagerImproveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # resolved, so the stored spec paths and the check's resolved improve dir agree under a symlinked TMPDIR
        self.root = Path(self.tmp.name).resolve()
        self._old_root = store.ROOT
        store.ROOT = self.root / "agent-task"
        self.repo = self.root / "repo"
        patches = [
            mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.root / "facts")}),
            mock.patch.object(manager.subprocess, "Popen"),
            mock.patch.object(task, "resting", return_value={}),
            mock.patch.object(store.time, "time", return_value=NOW),
            mock.patch.object(manager.learners, "run", return_value=[]),
            mock.patch.object(manager.gitutil, "toplevel", return_value=self.repo),
            mock.patch.object(manager, "_recruit"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.run_ = mock.patch.object(manager.improve, "run", return_value="I-1: queued Q-1")
        self.improve_run = self.run_.start()
        self.addCleanup(self.run_.stop)

    def tearDown(self):
        store.ROOT = self._old_root
        self.tmp.cleanup()

    def entry(self, n: int, state: str, task_id: str | None = None, spec: Path | None = None) -> dict:
        e = {"id": f"Q-{n}", "spec": str(spec or store.ROOT / "improve" / f"I-{n}" / "spec.md"), "title": "t",
             "repo": str(self.repo), "base": "main", "after": [], "added": NOW, "state": state}
        if task_id:
            e["task"] = task_id
        return e

    def queue(self, *entries: dict) -> None:
        queue._save({"seq": len(entries), "entries": list(entries)})

    def task(self, tid: str, status: Status) -> Task:
        t = Task(id=tid, repo=str(self.repo), base="main", base_sha="0", mode="local", title=tid, status=status,
                 created=NOW)
        t.save()
        return t

    def sweep(self, act=True):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actions = manager.sweep(NOW, act)
        return actions, out.getvalue(), err.getvalue()

    # G1, G5
    def test_a_sweep_calls_improve_once_and_prints_its_line_on_stderr(self):
        actions, out, err = self.sweep()
        self.improve_run.assert_called_once_with(self.repo, NOW)
        self.assertEqual(actions, [])
        self.assertEqual(out, "")
        self.assertEqual(err.splitlines(), ["I-1: queued Q-1"])

    def test_no_open_issue_prints_nothing(self):
        self.improve_run.return_value = "no open issue"
        _, out, err = self.sweep()
        self.improve_run.assert_called_once()
        self.assertEqual((out, err), ("", ""))

    # G2
    def test_a_running_improvement_task_blocks_the_call(self):
        t = self.task("20261215-000000-improve", Status.RUNNING)
        self.queue(self.entry(1, "started", t.id))
        self.sweep()
        self.improve_run.assert_not_called()

    # G5
    def test_a_queued_or_starting_improvement_blocks_the_call(self):
        for state in ("queued", "starting"):
            with self.subTest(state=state):
                self.queue(self.entry(1, state))
                self.sweep()
                self.improve_run.assert_not_called()

    def test_failed_dropped_or_finished_improvements_do_not_block(self):
        t = self.task("20261215-000000-improve", Status.MERGED)
        self.queue(self.entry(1, "failed"), self.entry(2, "dropped"), self.entry(3, "started", t.id))
        self.sweep()
        self.improve_run.assert_called_once_with(self.repo, NOW)

    def test_a_running_task_from_a_spec_outside_the_improve_dir_does_not_block(self):
        t = self.task("20261215-000000-other", Status.RUNNING)
        self.queue(self.entry(1, "started", t.id, spec=self.root / "specs" / "other.md"),
                   self.entry(2, "queued", spec=self.root / "specs" / "next.md"))
        self.sweep()
        self.improve_run.assert_called_once()

    # G3
    def test_a_dry_run_never_calls_improve(self):
        self.sweep(act=False)
        self.improve_run.assert_not_called()

    def test_an_exception_from_improve_does_not_stop_the_sweep(self):
        self.improve_run.side_effect = RuntimeError("architect down")
        report = self.task("20261215-000000-esc", Status.ESCALATED)
        actions, out, err = self.sweep()
        self.assertEqual([a["task"] for a in actions], [report.short])
        self.assertEqual(out, "")
        self.assertEqual(err.splitlines(), ["improve failed: RuntimeError: architect down"])

    def test_a_system_exit_from_improve_does_not_stop_the_sweep(self):
        self.improve_run.side_effect = SystemExit("roles must be an object")
        report = self.task("20261215-000000-esc", Status.ESCALATED)
        actions, out, err = self.sweep()
        self.assertEqual([a["task"] for a in actions], [report.short])
        self.assertEqual(out, "")
        self.assertEqual(err.splitlines(), ["improve failed: SystemExit: roles must be an object"])

    def test_an_exception_from_the_check_does_not_stop_the_sweep(self):
        with mock.patch.object(manager.queue, "entries", side_effect=OSError("bad queue")):
            actions, _, err = self.sweep()
        self.improve_run.assert_not_called()
        self.assertEqual(actions, [])
        self.assertEqual(err.splitlines(), ["improve failed: OSError: bad queue"])

    # G6
    def test_the_repository_is_found_from_the_code_directory_whatever_the_cwd(self):
        cwd = tempfile.TemporaryDirectory()
        self.addCleanup(cwd.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(cwd.name)
        self.sweep()
        manager.gitutil.toplevel.assert_called_once_with(Path(manager.__file__).resolve().parent)
        self.improve_run.assert_called_once_with(self.repo, NOW)

    def test_a_repository_that_cannot_be_found_is_one_stderr_line(self):
        report = self.task("20261215-000000-esc", Status.ESCALATED)
        with mock.patch.object(manager.gitutil, "toplevel", side_effect=manager.gitutil.GitError("not a repo")):
            actions, out, err = self.sweep()
        self.improve_run.assert_not_called()
        self.assertEqual([a["task"] for a in actions], [report.short])
        self.assertEqual(out, "")
        self.assertEqual(err.splitlines(), ["improve failed: GitError: not a repo"])

if __name__ == "__main__":
    unittest.main()
