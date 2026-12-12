"""Approval candidates, superseded tasks, missing worktrees, and consistent waiting views (G1-G4, G8-G12, G14-G15)."""

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rich.console import Console  # noqa: E402
from test_ageha import AgehaFixture  # noqa: E402
from test_task import fail_review  # noqa: E402

from ageha import approval, cli, fleet, tui, views  # noqa: E402
from agentkit import events, gitutil, human, rexui, store, task, tracing, worktrees  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402


def _make_task(task_id: str, *, status: Status = Status.NEEDS_HUMAN, title: str = "Task title",
               worktree: str = "", resumed_from: str | None = None, created: float = 100.0,
               updated: float = 100.0, stop_reason: str | None = None,
               human_reasons: list[str] | None = None) -> Task:
    t = Task(id=task_id, repo="/tmp/repo", base="main", base_sha="0" * 40, mode="local", title=title,
             status=status, branch=f"agent/{task_id}", worktree=worktree, resumed_from=resumed_from,
             created=created, updated=updated, stop_reason=stop_reason,
             human_reasons=list(human_reasons or []))
    return t


def _save_raw(root: Path, t: Task) -> Path:
    d = root / "tasks" / t.id
    d.mkdir(parents=True, exist_ok=True)
    t.save()
    return d / "task.json"


class SuccessorsAndWaitingUnitTest(unittest.TestCase):
    """Unit checks for task.successors and approval.waiting."""

    def test_successors_picks_most_recent_ignores_self_and_missing(self):
        t_old = _make_task("t-old", created=10.0)
        t_first = _make_task("t-new-1", resumed_from="t-old", created=20.0)
        t_second = _make_task("t-new-2", resumed_from="t-old", created=30.0)
        t_self = _make_task("t-self", resumed_from="t-self", created=40.0)
        t_plain = _make_task("t-plain", resumed_from=None, created=50.0)
        # Pass newer before older to verify ordering by `created`, not input position.
        got = task.successors([t_second, t_old, t_first, t_self, t_plain])
        self.assertEqual(got, {"t-old": "t-new-2"})

    def test_waiting_preserves_order_and_drops_superseded(self):
        a = _make_task("a", status=Status.NEEDS_HUMAN, created=1.0)
        b = _make_task("b", status=Status.NEEDS_HUMAN, created=2.0)
        c = _make_task("c", status=Status.MERGED, resumed_from="a", created=3.0)
        d = _make_task("d", status=Status.NEEDS_HUMAN, created=4.0)
        self.assertEqual([t.id for t in approval.waiting([d, a, b, c])], ["d", "b"])


class StoredRecordsApprovalTest(unittest.TestCase):
    """Tests using isolated stored records (G1, G3, G9, G10, G11, G12, G14, G15)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.state.mkdir()
        self.patches = [
            mock.patch.object(store, "ROOT", self.state),
            mock.patch.object(rexui, "_handoff", rexui.Handoff()),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _mk_wt(self, name: str) -> str:
        wt = self.base / "wt" / name
        wt.mkdir(parents=True, exist_ok=True)
        return str(wt)

    def test_g1_g12_superseded_needs_human_and_escalated_not_candidates_and_approve_refuses(self):
        old_nh = _make_task("old-nh", status=Status.NEEDS_HUMAN, worktree=self._mk_wt("old-nh"), created=10.0)
        new_nh = _make_task("new-nh", status=Status.RUNNING, resumed_from="old-nh", created=20.0)
        old_esc = _make_task("old-esc", status=Status.ESCALATED, worktree=self._mk_wt("old-esc"), created=11.0)
        new_esc = _make_task("new-esc", status=Status.RUNNING, resumed_from="old-esc", created=21.0)
        live_nh = _make_task("live-nh", status=Status.NEEDS_HUMAN, worktree=self._mk_wt("live-nh"), created=12.0)
        live_esc = _make_task("live-esc", status=Status.ESCALATED, worktree=self._mk_wt("live-esc"), created=13.0)
        for t in (old_nh, new_nh, old_esc, new_esc, live_nh, live_esc):
            _save_raw(self.state, t)

        cand_ids = [t.id for t in approval.candidates()]
        self.assertEqual(cand_ids, ["live-nh", "live-esc"])

        # Human check still runs before the superseded check.
        with mock.patch.object(human, "human_terminal", return_value=False):
            with self.assertRaises(human.NotHuman):
                task.approve("old-nh")

        # Superseded refusal names the newer task, mentions `ageha status NEW`, opens no trace, logs no event.
        with mock.patch.object(human, "human_terminal", return_value=True), \
                mock.patch.object(tracing, "begin", side_effect=AssertionError("tracing opened")), \
                mock.patch.object(gitutil, "git", side_effect=AssertionError("git ran")):
            with self.assertRaises(SystemExit) as ctx:
                task.approve("old-nh")
        msg = str(ctx.exception)
        self.assertNotIn("\n", msg)
        self.assertIn("new-nh", msg)
        self.assertIn("ageha status new-nh", msg)
        self.assertEqual(events.for_task("old-nh"), [])

    def test_g3_missing_or_empty_worktree_refuses_cleanly_without_events_or_git(self):
        missing_path = str(self.base / "wt" / "gone")
        t_missing = _make_task("t-missing", status=Status.NEEDS_HUMAN, worktree=missing_path, created=10.0)
        t_empty = _make_task("t-empty", status=Status.NEEDS_HUMAN, worktree="", created=11.0)
        _save_raw(self.state, t_missing)
        _save_raw(self.state, t_empty)

        for tid in ("t-missing", "t-empty"):
            with self.subTest(tid=tid):
                with mock.patch.object(human, "human_terminal", return_value=True), \
                        mock.patch.object(tracing, "begin", side_effect=AssertionError("tracing opened")), \
                        mock.patch.object(gitutil, "git", side_effect=AssertionError("git ran")):
                    with self.assertRaises(SystemExit) as ctx:
                        task.approve(tid)
                msg = str(ctx.exception)
                self.assertNotIn("\n", msg)
                self.assertIn(tid, msg)
                self.assertIn("discard", msg.lower())
                self.assertIn("resume", msg.lower())
                self.assertEqual(events.for_task(tid), [])

    def test_g9_g10_g14_superseded_beats_worktree_and_discarded_at_both_entry_points(self):
        # G14: discarded old task with no worktree, superseded by a later task.
        old_disc = _make_task("old-disc", status=Status.DISCARDED, worktree=str(self.base / "wt" / "gone1"), created=10.0)
        new_disc = _make_task("new-disc", status=Status.MERGED, resumed_from="old-disc", created=20.0)
        # G9: needs_human old task with no worktree, superseded by a later task.
        old_nh = _make_task("old-nh", status=Status.NEEDS_HUMAN, worktree=str(self.base / "wt" / "gone2"), created=12.0)
        new_nh = _make_task("new-nh", status=Status.ERROR, resumed_from="old-nh", created=22.0)
        # G10: live needs_human task whose worktree is missing (not superseded).
        lone_missing = _make_task("lone-missing", status=Status.NEEDS_HUMAN, worktree="", created=15.0)
        for t in (old_disc, new_disc, old_nh, new_nh, lone_missing):
            _save_raw(self.state, t)

        for old_id, new_id in (("old-disc", "new-disc"), ("old-nh", "new-nh")):
            with self.subTest(old_id=old_id):
                with mock.patch.object(human, "human_terminal", return_value=True), \
                        mock.patch.object(tracing, "begin", side_effect=AssertionError("tracing opened")), \
                        mock.patch.object(gitutil, "git", side_effect=AssertionError("git ran")):
                    with self.assertRaises(SystemExit) as ctx:
                        task.approve(old_id)
                msg = str(ctx.exception)
                self.assertIn(new_id, msg)
                self.assertNotIn("is discarded", msg)
                self.assertEqual(events.for_task(old_id), [])

                out, err = io.StringIO(), io.StringIO()
                asked: list[str] = []
                with mock.patch.object(human, "human_terminal", return_value=True):
                    rc = approval.review(old_id, via="terminal", ask=lambda p: asked.append(p) or "y",
                                         out=out, err=err)
                self.assertEqual(rc, 1)
                self.assertEqual(asked, [])
                self.assertEqual(out.getvalue(), "")
                err_lines = err.getvalue().splitlines()
                self.assertEqual(len(err_lines), 1, err.getvalue())
                self.assertTrue(err_lines[0].startswith(f"Cannot approve {old_id}: "), err_lines[0])
                self.assertIn(new_id, err_lines[0])
                self.assertEqual(events.for_task(old_id), [])

        # G10: explicit id with missing worktree -> one stderr line, ask never called, exit 1.
        out, err = io.StringIO(), io.StringIO()
        asked = []
        with mock.patch.object(human, "human_terminal", return_value=True):
            rc = approval.review("lone-missing", via="terminal", ask=lambda p: asked.append(p) or "y",
                                 out=out, err=err)
        self.assertEqual(rc, 1)
        self.assertEqual(asked, [])
        self.assertEqual(out.getvalue(), "")
        err_lines = err.getvalue().splitlines()
        self.assertEqual(len(err_lines), 1, err.getvalue())
        self.assertTrue(err_lines[0].startswith("Cannot approve lone-missing: "), err_lines[0])

    def test_g11_g15_dashboard_side_screen_status_and_recheck_exclude_superseded_and_preserve_disk(self):
        old_t = _make_task("old-task", status=Status.NEEDS_HUMAN, title="Superseded work",
                           worktree=self._mk_wt("old-task"), created=10.0, updated=10.0,
                           human_reasons=["policy"])
        new_t = _make_task("new-task", status=Status.MERGED, title="Resumed work",
                           resumed_from="old-task", created=20.0, updated=20.0)
        live_t = _make_task("live-task", status=Status.NEEDS_HUMAN, title="Live waiting work",
                            worktree=self._mk_wt("live-task"), created=30.0, updated=30.0,
                            human_reasons=["policy"])
        old_file = _save_raw(self.state, old_t)
        new_file = _save_raw(self.state, new_t)
        live_file = _save_raw(self.state, live_t)
        before_old = old_file.read_text()
        before_new = new_file.read_text()
        before_live = live_file.read_text()

        tasks = store.all_tasks()

        # TUI dashboard
        dash_buf = io.StringIO()
        Console(file=dash_buf, width=120, force_terminal=False).print(tui.dashboard(tasks, now=50.0))
        dash_out = dash_buf.getvalue()
        self.assertIn("waiting 1", dash_out)
        self.assertIn("Live waiting work", dash_out)
        self.assertNotIn("Superseded work", dash_out)
        self.assertNotIn("waiting for a decision", dash_out)

        # TUI side
        side_buf = io.StringIO()
        Console(file=side_buf, width=40, force_terminal=False).print(tui.side(tasks, now=50.0))
        side_out = side_buf.getvalue()
        self.assertIn("⏸ 1", side_out)
        self.assertIn("Live waiting work", side_out)
        self.assertNotIn("Superseded work", side_out)

        # TUI interactive screen
        scr_buf = io.StringIO()
        scr_console = Console(file=scr_buf, width=120, height=40, force_terminal=False)
        scr_console.print(tui.screen([], tasks, fleet.State(), scr_console, now=50.0))
        scr_out = scr_buf.getvalue()
        self.assertIn("Live waiting work", scr_out)
        self.assertNotIn("Superseded work", scr_out)

        # Also verify zero-waiting case when only old_t + new_t exist.
        only_superseded = [old_t, new_t]
        dash0 = io.StringIO()
        Console(file=dash0, width=120, force_terminal=False).print(tui.dashboard(only_superseded, now=50.0))
        self.assertIn("waiting 0", dash0.getvalue())
        self.assertNotIn("Superseded work", dash0.getvalue())

        # G15 + G11: ageha status (no id)
        status_buf = io.StringIO()
        with redirect_stdout(status_buf):
            rc = cli.cmd_status(None)
        self.assertEqual(rc, 0)
        status_out = status_buf.getvalue()
        lines = status_out.splitlines()
        old_rows = [ln for ln in lines if "old-task" in ln]
        self.assertEqual(len(old_rows), 1, status_out)
        expected_old_row = f"{views.pad('superseded by new-task', 32)}  old-task  Superseded work"
        self.assertEqual(old_rows[0], expected_old_row)
        self.assertNotIn("waiting for approval", old_rows[0])
        self.assertIn(views.one_line(store.load("new-task")), lines)
        self.assertIn(views.one_line(store.load("live-task")), lines)
        self.assertIn("Waiting for approval: 1.", status_out)

        # G11: default ids of `ageha recheck` exclude superseded task
        rechecked: list[str] = []
        with mock.patch.object(task, "recheck", side_effect=lambda tid: rechecked.append(tid) or 0), \
                redirect_stdout(io.StringIO()):
            rc = cli.main(["recheck"])
        self.assertEqual(rc, 0)
        self.assertEqual(rechecked, ["live-task"])

        # Stored records on disk were not rewritten.
        self.assertEqual(old_file.read_text(), before_old)
        self.assertEqual(new_file.read_text(), before_new)
        self.assertEqual(live_file.read_text(), before_live)

    def test_terminal_review_catches_systemexit_from_approve_and_preserves_nonzero_rc(self):
        t1 = _make_task("t1", status=Status.NEEDS_HUMAN, worktree=self._mk_wt("t1"), created=10.0)
        t2 = _make_task("t2", status=Status.NEEDS_HUMAN, worktree=self._mk_wt("t2"), created=20.0)
        _save_raw(self.state, t1)
        _save_raw(self.state, t2)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(human, "human_terminal", return_value=True), \
                mock.patch.object(approval, "approve", side_effect=[
                    SystemExit("agent-task: t1 is discarded"),
                    approval.Result("failed", 7, t2),
                ]):
            rc = approval.review(None, via="terminal", ask=lambda _: "y", out=out, err=err)
        self.assertEqual(rc, 7)
        self.assertEqual(err.getvalue().splitlines(), ["Cannot approve t1: agent-task: t1 is discarded"])


class LivePipelineApprovalTest(AgehaFixture):
    """End-to-end tests with temp git repos and fake agents (G2, G4, G8, G10)."""

    def setUp(self):
        super().setUp()
        self._handoff = mock.patch.object(rexui, "_handoff", rexui.Handoff())
        self._handoff.start()

    def tearDown(self):
        self._handoff.stop()
        super().tearDown()

    def test_g4_g10_missing_worktree_first_task_reports_once_and_approves_second(self):
        tid1 = self.waiting_task()
        n = self.calls("implement") + 1
        self.script(f"implement-{n}.sh", "echo 'y = 2' > other2.py\n")
        rc_run, r2 = self.run_task()
        self.assertEqual((rc_run, r2["status"]), (3, "needs_human"), r2)
        tid2 = r2["task"]

        # Remove the first waiting task's worktree directory to simulate a gone worktree.
        t1 = self.store.load(tid1)
        shutil.rmtree(t1.worktree)

        asked: list[str] = []
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(human, "human_terminal", return_value=True):
            rc = cli.cmd_approve(None, ask=lambda p: asked.append(p) or "y")

        self.assertEqual(rc, 1)
        self.assertEqual(len(asked), 1)
        self.assertNotIn("Traceback", out.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertNotIn(f"ID: {tid1}\n", out.getvalue())  # anchored: a task id can be a prefix of the next one's
        err_lines = err.getvalue().splitlines()
        self.assertEqual(len(err_lines), 1, err.getvalue())
        self.assertTrue(err_lines[0].startswith(f"Cannot approve {tid1}: "), err_lines[0])
        self.assertEqual(self.store.load(tid2).status.value, "merged")
        self.assertEqual([e for e in events.for_task(tid1) if e.type == "approved"], [])

    def test_g2_resume_discards_old_task_with_reason_and_keeps_branch(self):
        # Test both needs_human and escalated old tasks.
        tid_nh = self.waiting_task()
        old_nh = self.store.load(tid_nh)
        n = self.calls("implement") + 1
        self.script(f"implement-{n}.sh", "rm -f other.py; echo '# fixed' >> calc.py\n")
        with redirect_stdout(io.StringIO()):
            rc = task.resume(tid_nh, None)
        self.assertEqual(rc, 0)
        reloaded_nh = self.store.load(tid_nh)
        self.assertEqual(reloaded_nh.status, Status.DISCARDED)
        new_nh = task.successors(self.store.all_tasks())[tid_nh]
        disc_evs = [e for e in events.for_task(tid_nh) if e.type == "discarded"]
        self.assertEqual(len(disc_evs), 1)
        self.assertEqual(disc_evs[0].payload.get("superseded_by"), new_nh)
        self.assertEqual(disc_evs[0].payload.get("reason"), f"resumed as {new_nh}")
        self.assertNotEqual(self.git("rev-parse", "--verify", f"refs/heads/{old_nh.branch}"), "")

        # Escalated task resumed -> also discarded with reason naming new task and branch kept.
        base_impl = self.calls("implement")
        base_rev = self.calls("review")
        for i in (1, 2, 3):
            self.script(f"implement-{base_impl + i}.sh", f"echo '# esc {i}' >> calc.py\n")
            self.script(f"review-{base_rev + i}.json", json.dumps(fail_review(1)))
        rc_esc, r_esc = self.run_task()
        self.assertEqual(r_esc["status"], "escalated", r_esc)
        tid_esc = r_esc["task"]
        old_esc = self.store.load(tid_esc)
        next_impl = self.calls("implement") + 1
        self.script(f"implement-{next_impl}.sh", "echo '# esc fixed' >> calc.py\n")
        with redirect_stdout(io.StringIO()):
            rc2 = task.resume(tid_esc, None)
        self.assertEqual(rc2, 0)
        reloaded_esc = self.store.load(tid_esc)
        self.assertEqual(reloaded_esc.status, Status.DISCARDED)
        new_esc = task.successors(self.store.all_tasks())[tid_esc]
        disc_esc = [e for e in events.for_task(tid_esc) if e.type == "discarded"]
        self.assertEqual(len(disc_esc), 1)
        self.assertEqual(disc_esc[0].payload.get("superseded_by"), new_esc)
        self.assertEqual(disc_esc[0].payload.get("reason"), f"resumed as {new_esc}")
        self.assertNotEqual(self.git("rev-parse", "--verify", f"refs/heads/{old_esc.branch}"), "")

    def test_g8_resume_failing_before_carry_keeps_old_worktree_hides_and_refuses_approve_allows_discard(self):
        tid = self.waiting_task()
        old = self.store.load(tid)
        self.assertTrue(Path(old.worktree).is_dir())

        with mock.patch.object(worktrees, "create", side_effect=gitutil.GitError("worktree create failed")), \
                redirect_stdout(io.StringIO()):
            rc = task.resume(tid, None)
        self.assertEqual(rc, 1)

        reloaded = self.store.load(tid)
        self.assertEqual(reloaded.status, Status.NEEDS_HUMAN)
        self.assertTrue(Path(reloaded.worktree).is_dir())
        self.assertNotEqual(self.git("rev-parse", "--verify", f"refs/heads/{reloaded.branch}"), "")

        new_id = task.successors(self.store.all_tasks())[tid]
        self.assertNotIn(tid, [t.id for t in approval.candidates()])

        with mock.patch.object(human, "human_terminal", return_value=True):
            with self.assertRaises(SystemExit) as ctx:
                task.approve(tid)
        self.assertIn(new_id, str(ctx.exception))
        self.assertEqual([e for e in events.for_task(tid) if e.type == "approved"], [])

        with redirect_stdout(io.StringIO()):
            drc = task.discard(tid)
        self.assertEqual(drc, 0)
        self.assertEqual(self.store.load(tid).status, Status.DISCARDED)


if __name__ == "__main__":
    unittest.main()
