"""The manager's mechanical sweep (agentkit/manager.py, `ageha manager`; roadmap team/S2)."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import cli  # noqa: E402
from agentkit import events, manager, rexui, store, task  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402

NOW = 2_000_000_000.0


class ManagerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_root = store.ROOT
        store.ROOT = self.root / "agent-task"
        self._env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(self.root / "facts")})
        self._env.start()
        self.popen = mock.patch.object(manager.subprocess, "Popen")
        self.started = self.popen.start()
        self.enterContext(mock.patch.object(manager, "_bots"))
        self.enterContext(mock.patch.object(manager, "_improve"))
        self.enterContext(mock.patch.object(manager, "_recruit"))
        self.resting: dict[str, float] = {}
        self._rest = mock.patch.object(task, "resting", side_effect=lambda now=None: dict(self.resting))
        self._rest.start()
        self.worktree = self.root / "wt"
        self.worktree.mkdir()
        # task records and events are stamped at NOW, so they lie inside the manager's window of recent tasks
        self._clock = mock.patch.object(store.time, "time", return_value=NOW)
        self._clock.start()

    def tearDown(self):
        self._clock.stop()
        self._rest.stop()
        self.popen.stop()
        self._env.stop()
        store.ROOT = self._old_root
        self.tmp.cleanup()

    def task(self, tid: str, status: Status, stop_reason=None, message="", **kw) -> Task:
        t = Task(id=tid, repo="/r", base="main", base_sha="0", mode="local", title=tid, status=status,
                 stop_reason=stop_reason, message=message, worktree=str(self.worktree), created=kw.pop("created", NOW),
                 **kw)
        t.save()
        return t

    def sweep(self, act=True):
        return manager.sweep(NOW, act)

    def actions(self, act=True):
        return [(a["task"], a["action"]) for a in self.sweep(act)]

    def managed(self, tid):
        return [e.payload["action"] for e in events.for_task(tid) if e.type == "managed"]

    # G1
    def test_base_branch_modified_is_rechecked_once_then_reported(self):
        t = self.task("a", Status.NEEDS_HUMAN, "gate_failure",
                      "gh pr merge failed: GraphQL: Base branch was modified")
        self.assertEqual(self.actions(), [(t.short, "recheck")])
        argv = self.started.call_args.args[0]
        self.assertEqual(argv, [rexui.AGEHA, "recheck", "a"])
        self.assertTrue(self.started.call_args.kwargs["start_new_session"])
        self.assertEqual(self.managed("a"), ["recheck"])
        # the recheck stopped it the same way again: reported, not rechecked
        t.message = "verification fails on the rebased code"
        t.save()
        self.assertEqual(self.actions(), [(t.short, "report")])
        self.assertEqual(self.started.call_count, 1)

    def test_policy_reasons_are_reported_never_rechecked(self):
        t = self.task("a", Status.NEEDS_HUMAN, None, "judge: touches the verify entrypoint",
                      human_reasons=["judge: touches the verify entrypoint"])
        self.assertEqual(self.actions(), [(t.short, "report")])
        self.started.assert_not_called()
        self.assertEqual(self.managed("a"), [])

    # G2
    def test_timeout_is_resumed_once_in_its_chain(self):
        with mock.patch.object(manager.tunables, "value", side_effect=_pinned(manager_resumes_max=1)):
            old = self.task("a", Status.ERROR, "timeout")
            self.assertEqual(self.actions(), [(old.short, "resume")])
            self.assertEqual(self.started.call_args.args[0], [rexui.AGEHA, "resume", "a"])
            self.assertEqual(self.managed("a"), ["resume"])
            # a second sweep before the new task exists starts nothing again
            self.assertEqual(self.actions(), [(old.short, "report")])
            new = self.task("b", Status.ERROR, "timeout", resumed_from="a", created=NOW + 1)
            self.assertEqual(self.actions(), [(new.short, "report")])
            self.assertEqual(self.started.call_count, 1)

    def test_interrupted_again_after_a_resume_on_itself_is_reported(self):
        with mock.patch.object(manager.tunables, "value", side_effect=_pinned(manager_resumes_max=1)):
            t = self.task("a", Status.ERROR, "interrupted")
            events.append("a", "managed", action="resume", why="earlier")
            self.assertEqual(self.actions(), [(t.short, "report")])
            self.started.assert_not_called()

    def test_a_recheck_does_not_count_toward_the_resume_cap(self):
        with mock.patch.object(manager.tunables, "value", side_effect=_pinned(manager_resumes_max=1)):
            t = self.task("a", Status.ERROR, "timeout")
            events.append("a", "managed", action="recheck", why="main moved")
            self.assertEqual(self.actions(), [(t.short, "resume")])

    def test_a_resume_on_the_same_task_does_not_block_its_recheck(self):
        t = self.task("a", Status.NEEDS_HUMAN, "gate_failure",
                      "gh pr merge failed: GraphQL: Base branch was modified")
        events.append("a", "managed", action="resume", why="interrupted")
        self.assertEqual(self.actions(), [(t.short, "recheck")])

    def test_resume_cap_above_one_counts_each_resume_once(self):
        with mock.patch.object(manager.tunables, "value", side_effect=_pinned(manager_resumes_max=2)):
            self.task("a", Status.ERROR, "timeout")
            events.append("a", "managed", action="resume", why="first")
            new = self.task("b", Status.ERROR, "timeout", resumed_from="a", created=NOW + 1)
            self.assertEqual(self.actions(), [(new.short, "resume")])  # 1 of 2 in the chain
            self.assertEqual([a for _, a in self.actions()], ["report"])  # 2 of 2: the cap is reached

    def test_a_learned_resume_cap_of_zero_reports_instead(self):
        facts = self.root / "facts"
        facts.mkdir()
        (facts / "tunables.json").write_text(json.dumps({"manager_resumes_max": 0}))
        self.assertEqual(manager.tunables.value("manager_resumes_max"), 0)  # 0 is inside the rail
        t = self.task("a", Status.ERROR, "timeout")
        self.assertEqual(self.actions(), [(t.short, "report")])
        self.started.assert_not_called()

    def test_resume_needs_the_worktree(self):
        t = self.task("a", Status.ERROR, "timeout")
        t.worktree = str(self.root / "gone")
        t.save()
        self.assertEqual(self.actions(), [(t.short, "report")])

    # G3, G6
    def test_rate_limited_task_waits_while_a_team_model_rests(self):
        t = self.task("a", Status.ERROR, "rate_limited", team={"implementer": "m1", "reviewer": "m2"})
        self.resting = {"m2": NOW + 600}
        for _ in range(2):
            self.assertEqual(self.sweep(), [])
        self.assertFalse(manager.inbox_path().exists())
        self.started.assert_not_called()
        self.resting = {}
        self.assertEqual(self.actions(), [(t.short, "resume")])

    # G4
    def test_dry_run_starts_and_writes_nothing(self):
        self.task("a", Status.NEEDS_HUMAN, "gate_failure", "Base branch was modified")
        self.task("b", Status.ERROR, "timeout")
        self.task("c", Status.ESCALATED, "design")
        before = sorted(p.relative_to(store.ROOT) for p in store.ROOT.rglob("*"))
        got = self.actions(act=False)
        self.assertEqual(sorted(a for _, a in got), ["recheck", "report", "resume"])
        self.started.assert_not_called()
        self.assertEqual(sorted(p.relative_to(store.ROOT) for p in store.ROOT.rglob("*")), before)
        self.assertEqual(self.managed("a") + self.managed("b"), [])

    def test_report_once_per_task_and_status(self):
        t = self.task("a", Status.ESCALATED, "design", "x" * 500)
        self.task("m", Status.MERGED)
        self.task("d", Status.DISCARDED)
        self.assertEqual(self.actions(), [(t.short, "report")])
        lines = manager.inbox()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0], {"task": t.short, "status": "escalated", "stop_reason": "design",
                                    "message": "x" * 300, "ts": NOW})
        self.assertEqual(self.sweep(), [])
        t.status = Status.CONTRACT_REJECTED
        t.save()
        self.assertEqual(self.actions(), [(t.short, "report")])
        self.assertEqual(len(manager.inbox()), 2)

    def test_running_task_is_reported_only_when_overdue(self):
        t = self.task("a", Status.RUNNING)
        with mock.patch.object(events.time, "time", return_value=NOW):
            events.append("a", "step", kind="implement")
        last = events.for_task("a")[-1].ts
        overdue = manager.tunables.value("manager_overdue_s")
        self.assertEqual(manager.sweep(last + 60, True), [])
        self.assertEqual(manager.sweep(last + overdue, True), [])  # exactly at the limit: not yet overdue
        got = manager.sweep(last + overdue + 1, True)
        self.assertEqual([(a["task"], a["action"]) for a in got], [(t.short, "report")])

    def test_only_recent_tasks_are_resumed_or_reported(self):
        window = manager.tunables.value("manager_window_s")
        a = self.task("a", Status.ERROR, "timeout")
        b = self.task("b", Status.ESCALATED, "design")
        self.assertEqual(manager.sweep(NOW + 2 * 86400, True), [])  # stopped two days ago: left alone
        self.assertEqual(manager.sweep(NOW + window + 1, True), [])
        self.started.assert_not_called()
        self.assertFalse(manager.inbox_path().exists())
        got = manager.sweep(NOW + window, False)  # exactly at the window: still recent
        self.assertEqual(sorted((d["task"], d["action"]) for d in got),
                         sorted([(a.short, "resume"), (b.short, "report")]))
        got = manager.sweep(NOW + 3600, True)  # stopped an hour ago: handled as today
        self.assertEqual(sorted((d["task"], d["action"]) for d in got),
                         sorted([(a.short, "resume"), (b.short, "report")]))
        self.assertEqual(self.managed("a"), ["resume"])
        self.assertEqual([d["task"] for d in manager.inbox()], [b.short])

    def test_a_later_event_keeps_a_task_recent(self):
        t = self.task("a", Status.ESCALATED, "design")
        with mock.patch.object(events.time, "time", return_value=NOW + 2 * 86400):
            events.append("a", "step", kind="note")
        got = manager.sweep(NOW + 2 * 86400 + 60, False)
        self.assertEqual([(d["task"], d["action"]) for d in got], [(t.short, "report")])

    def test_superseded_tasks_are_skipped(self):
        self.task("a", Status.ERROR, "timeout")
        new = self.task("b", Status.ESCALATED, "design", resumed_from="a", created=NOW + 1)
        self.assertEqual(self.actions(), [(new.short, "report")])

    def test_starts_per_sweep_are_capped(self):
        with mock.patch.object(manager.tunables, "value", side_effect=_pinned(manager_starts_max=1)):
            self.task("a", Status.ERROR, "timeout")
            self.task("b", Status.ERROR, "timeout")
            self.assertEqual([a for _, a in self.actions()], ["resume"])
            self.assertEqual(self.started.call_count, 1)
            self.assertEqual([a for _, a in self.actions()], ["report", "resume"])

    def test_cli_prints_actions_then_inbox_lines(self):
        t = self.task("a", Status.ESCALATED, "design", "why")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.cmd_manager(["--dry-run"]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], f"{t.short}  report: escalated (design)")
        self.assertEqual(json.loads(lines[1])["task"], t.short)
        self.assertFalse(manager.inbox_path().exists())
        out = io.StringIO()
        with redirect_stdout(out):
            cli.cmd_manager(["--json"])
        self.assertEqual(json.loads(out.getvalue())[0]["action"], "report")
        self.assertEqual(len(manager.inbox()), 1)


class RecruitHookTest(unittest.TestCase):
    """manager._recruit (team/S13): HR recruits only when due, and its failure never stops the sweep."""

    def setUp(self):
        for p in (mock.patch.object(manager.gitutil, "toplevel", return_value=Path("/repo")),
                  mock.patch.object(manager.hr, "recruit", return_value=["hire tidier"])):
            p.start()
            self.addCleanup(p.stop)

    def test_g3_recruits_only_when_due(self):
        err = io.StringIO()
        with mock.patch.object(manager.hr, "due", return_value=False), redirect_stderr(err):
            manager._recruit(NOW)
        manager.hr.recruit.assert_not_called()
        with mock.patch.object(manager.hr, "due", return_value=True), redirect_stderr(err):
            manager._recruit(NOW)
        manager.hr.recruit.assert_called_once_with(NOW, Path("/repo"), act=True)
        self.assertEqual(err.getvalue(), "hr: hire tidier\n")

    def test_g3_a_failure_is_one_line_and_the_sweep_goes_on(self):
        for exc in (RuntimeError("boom"), SystemExit("bad overlay")):
            err = io.StringIO()
            with mock.patch.object(manager.hr, "due", return_value=True), \
                    mock.patch.object(manager.hr, "recruit", side_effect=exc), redirect_stderr(err):
                manager._recruit(NOW)
            self.assertEqual(err.getvalue(), f"recruit failed: {type(exc).__name__}: {exc}\n")

    def test_the_sweep_calls_recruit_after_improve_only_when_acting(self):
        order = []
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(store, "ROOT", Path(tmp)), \
                mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(Path(tmp) / "facts")}), \
                mock.patch.object(manager, "_learn"), mock.patch.object(manager, "_bots"), \
                mock.patch.object(manager, "_improve", side_effect=lambda now: order.append("improve")), \
                mock.patch.object(manager, "_recruit", side_effect=lambda now: order.append("recruit")):
            manager.sweep(NOW, act=False)
            self.assertEqual(order, [])
            manager.sweep(NOW, act=True)
        self.assertEqual(order, ["improve", "recruit"])


def _pinned(**values):
    real = manager.tunables.REGISTRY

    def value(name):
        return values[name] if name in values else int(real[name].start)
    return value


if __name__ == "__main__":
    unittest.main()
