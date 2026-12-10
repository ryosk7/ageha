"""Live views and where tasks live: the step timeline, transcripts, the Rex tab per task, workmux worktrees."""

import base64
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import board, tui  # noqa: E402
from agentkit import rexui, worktrees  # noqa: E402
from agentkit.events import Event  # noqa: E402
from agentkit.store import Status, Task  # noqa: E402
from rich.console import Console  # noqa: E402


def ev(seq, type_, **payload):
    return Event("t", seq, float(seq), type_, payload)


def task(**kw):
    t = Task(id="t", repo="/r", base="main", base_sha="0" * 40, mode="local", title="Add div")
    for k, v in kw.items():
        setattr(t, k, v)
    return t


def recorder(bin_dir: Path, name: str, log: Path, stdout: str = "") -> None:
    """A stand-in command that appends its argv (one JSON list per line) and prints `stdout`."""
    (bin_dir / name).write_text(f"#!/bin/sh\n{sys.executable} -c 'import json,sys; "
                                f"open(\"{log}\",\"a\").write(json.dumps(sys.argv[1:])+\"\\n\")' \"$@\"\n"
                                f"printf '%s' '{stdout}'\n")
    (bin_dir / name).chmod(0o755)


class TimelineTest(unittest.TestCase):
    def test_steps_follow_the_events_and_show_how_each_ended(self):
        steps = board.timeline(task(), [
            ev(1, "step", kind="contract", who=["claude"]), ev(2, "contract_reviewed", agree=True),
            ev(3, "step", kind="implement", round=1, who=["impl"]), ev(4, "implemented", round=1),
            ev(5, "step", kind="verify", round=1), ev(6, "verified", round=1, ok=False, label="make verify",
                                                      summary="exit 2"),
            ev(7, "step", kind="implement", round=2, who=["impl"]), ev(8, "implemented", round=2),
            ev(9, "step", kind="verify", round=2), ev(10, "verified", round=2, ok=True, label="make verify"),
            ev(11, "step", kind="review", round=2, who=["claude", "gpt"]),
            ev(12, "reviewed", round=2, blocking=1, unavailable={"gpt": "timeout"})])
        self.assertEqual([(s.name, s.state) for s in steps],
                         [("spec review", "done"), ("implement 1", "done"), ("verify 1", "failed"), ("implement 2", "done"),
                          ("verify 2", "done"), ("review 2", "warn")])
        self.assertEqual(steps[2].detail, "make verify: exit 2")
        self.assertIn("blocking findings: 1", steps[-1].detail)
        self.assertIn("gpt", steps[-1].detail)
        self.assertEqual(steps[-1].end - steps[-1].start, 1.0)

    def test_records_without_step_events_still_show_every_step_timed_from_the_previous_event(self):
        steps = board.timeline(task(created=0.0, implementer="impl"), [
            ev(1, "task_started"), ev(3, "contract_reviewed", agree=True), ev(10, "implemented", round=1),
            ev(12, "verified", round=1, ok=True, label="make verify"),
            ev(20, "reviewed", round=1, blocking=0, reviewers=["claude"])])
        self.assertEqual([(s.name, s.end - s.start) for s in steps],
                         [("spec review", 2.0), ("implement 1", 7.0), ("verify 1", 2.0), ("review 1", 8.0)])
        self.assertEqual((steps[1].who, steps[3].who), (["impl"], ["claude"]))

    def test_a_running_step_is_active_and_the_rest_of_the_round_is_pending(self):
        t = task(status=Status.RUNNING)
        steps = board.timeline(t, [ev(1, "contract_pinned"), ev(2, "step", kind="implement", round=1, who=["impl"])])
        self.assertEqual(steps[-1].state, "active")
        self.assertEqual([s.name for s in board.upcoming(t, steps)], ["verify 1", "review 1", "merge"])

    def test_endings(self):
        merged = board.timeline(task(), [ev(1, "step", kind="merge"), ev(2, "merged", commit="abcdef123")])
        self.assertEqual([(s.name, s.state) for s in merged], [("merge", "done"), ("done", "done")])
        stopped = board.timeline(task(), [ev(1, "step", kind="review", round=3), ev(2, "stopped", reason="not_fixed")])
        self.assertEqual((stopped[-1].name, stopped[-1].detail), ("stopped", "findings not fixed"))

    def test_transcript_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "s.jsonl"
            f.write_text("\n".join(json.dumps(d) for d in [
                {"timestamp": "2026-12-09T03:00:00Z", "message": {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "x"},
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": "/w/calc.py"}}]}},
                {"message": {"role": "user", "content": "ignored"}}, "not json"]))
            acts = board.transcript_actions(f, "impl", "/w")
        self.assertEqual([a.text for a in acts], ["thinking…", "Edit calc.py"])
        self.assertEqual(acts[0].who, "impl")
        self.assertGreater(acts[0].ts, 0)


class RexTabTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.log = self.base / "rex.log"
        recorder(self.base, "rex", self.log, '{"window_id":"window:w1","block_ids":["block:b1"]}')
        self.env = mock.patch.dict(os.environ, {"REX_BLOCK": "block:me", "AGEHA_REX": "1", "AGEHA_IN_TAB": "",
                                                "PATH": f"{self.base}:{os.environ['PATH']}"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def calls(self):
        return [json.loads(ln) for ln in self.log.read_text().splitlines()]

    def test_a_task_gets_a_tab_with_its_progress_live_actions_and_a_shell_without_taking_focus(self):
        t = task(worktree="/w", status=Status.RUNNING)
        with mock.patch.object(Task, "save"):
            rexui.open_task(t)
        self.assertEqual(t.rex_window, "window:w1")
        calls = self.calls()
        news = [c for c in calls if c[:2] == ["window", "new"]]
        self.assertEqual([c[2] for c in news], ["● Add div"])
        dash = [c for c in calls if "ageha" in c and c[0] == "split"]  # the dashboard: a pane beside the caller
        self.assertEqual(dash[0][:4], ["split", "-b", "block:me", "--split=right"])
        self.assertEqual(dash[0][-1], "watch")
        self.assertTrue(all("--focus=false" in c for c in calls if c[0] in ("window", "split") and c[1:2] != ["ls"]))
        self.assertEqual(news[0][-2:], ["watch", "t"])
        splits = [c for c in calls if c[0] == "split" and "ageha" not in c]
        self.assertEqual(splits[0][-3:], ["watch", "t", "--feed"])
        self.assertIn("/w", splits[1])

    def test_in_its_own_tab_the_pipeline_lays_the_views_out_above_itself(self):
        t = task(worktree="/w", status=Status.RUNNING)
        with mock.patch.dict(os.environ, {"AGEHA_IN_TAB": "1"}), mock.patch.object(Task, "save"):
            rexui.open_task(t)
            rexui.finish(task(rex_window="window:w1", status=Status.MERGED))
        calls = self.calls()
        self.assertEqual(calls[0], ["block", "inspect", "block:me", "--json"])
        self.assertEqual(calls[1][:4], ["split", "-b", "block:me", "--split=above"])
        self.assertEqual(calls[1][-2:], ["watch", "t"])
        self.assertEqual(calls[2][-3:], ["watch", "t", "--feed"])
        self.assertNotIn(["window", "new"], [c[:2] for c in calls])
        self.assertEqual(calls[-1][:2], ["window", "rename"])  # the waiting caller closes it, after the pipeline exits

    def test_the_tab_shows_the_outcome_and_closes_when_nothing_is_left_to_see(self):
        rexui.finish(task(rex_window="window:w1", status=Status.NEEDS_HUMAN))
        rexui.finish(task(rex_window="window:w2", status=Status.MERGED))
        self.assertEqual(self.calls(), [["window", "rename", "window:w1", "⏸ Add div"], ["window", "close", "window:w2"]])

    def test_off_outside_rex(self):
        with mock.patch.dict(os.environ, {"REX_BLOCK": ""}):
            rexui.open_task(task(worktree="/w"))
        self.assertFalse(self.log.exists())


class Tty(io.StringIO):
    def isatty(self):
        return True


STATUS = re.compile(r"\x1b\]7501;([^\x1b]*)\x1b\\")


class RexStatusTest(unittest.TestCase):
    """The pipeline reports the task's state to Rex (OSC 7501) on its own terminal."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        recorder(base, "rex", base / "rex.log", '{"window_id":"window:w1","block_ids":["block:b1"]}')
        self.env = mock.patch.dict(os.environ, {"REX_BLOCK": "block:me", "AGEHA_REX": "1", "AGEHA_IN_TAB": "1",
                                                "PATH": f"{base}:{os.environ['PATH']}"})
        self.env.start()
        self.out = Tty()
        self.patches = [mock.patch.object(sys, "stdout", self.out),
                        mock.patch.object(rexui, "_laid_out", []), mock.patch.object(rexui, "_anchor", [])]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.tmp.cleanup()

    def reports(self):
        out = []
        for body in STATUS.findall(self.out.getvalue()):
            pairs = dict(p.split("=", 1) for p in body.split(":"))
            for k in ("title", "msg"):
                if k in pairs:
                    pairs[k] = base64.b64decode(pairs[k]).decode()
            out.append(pairs)
        return out

    def test_working_while_it_runs_then_the_outcome_with_the_next_step(self):
        t = task(worktree="/w", status=Status.RUNNING, pid=os.getpid())
        with mock.patch.object(Task, "save"):
            rexui.open_task(t)
            rexui.status(t, "working", "round 1/3: implementing")
            t.status = Status.NEEDS_HUMAN
            rexui.finish(t)
        r = self.reports()
        self.assertEqual([x["state"] for x in r], ["working", "working", "done"])
        self.assertTrue(all(x["app"] == "ageha" and x["id"] == "task" and x["title"] == "Add div" for x in r))
        self.assertEqual(r[1]["msg"], "round 1/3: implementing")
        self.assertIn("ageha approve", r[2]["msg"])  # waiting for a person: `done` survives the pipeline's exit

    def test_a_stopped_task_is_an_error_and_a_discarded_one_is_cleared(self):
        rexui.finish(task(status=Status.ESCALATED, stop_reason="not_fixed", pid=os.getpid()))
        rexui.finish(task(status=Status.ERROR, stop_reason="no_such_reason", message="boom", pid=os.getpid()))
        rexui.finish(task(status=Status.DISCARDED, pid=os.getpid()))
        r = self.reports()
        self.assertEqual([x["state"] for x in r], ["error", "error", "clear"])
        self.assertIn("previous round", r[0]["msg"])
        self.assertEqual(r[1]["msg"], "Read the log to find the cause")
        self.assertEqual(r[2], {"state": "clear", "app": "ageha", "id": "task"})

    def test_only_the_pipeline_running_the_task_reports_and_only_to_a_terminal(self):
        rexui.finish(task(status=Status.MERGED, pid=os.getpid() + 1))  # `ageha approve` in another terminal
        with mock.patch.object(Tty, "isatty", return_value=False):
            rexui.status(task(pid=os.getpid()), "working", "x")
        with mock.patch.dict(os.environ, {"AGEHA_REX": "0"}):
            rexui.status(task(pid=os.getpid()), "working", "x")
        self.assertEqual(self.out.getvalue(), "")

    def test_text_is_cut_to_rex_limits_without_control_characters(self):
        t = task(title="é" * 200, pid=os.getpid())
        rexui.status(t, "working", "line\x1b]0;x\x07one\nline two")
        (r,) = self.reports()
        self.assertEqual(r["title"], "é" * 96)  # 192 bytes, never half a character
        self.assertEqual(r["msg"], "line ]0;x one line two")
        self.assertNotIn("\x07", self.out.getvalue())


FAKE_REX = """#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
open(os.environ["FAKE_REX_LOG"], "a").write(json.dumps(args) + "\\n")
if args[:2] == ["window", "new"] and "--" in args:
    env = dict(os.environ)
    for a in args[:args.index("--")]:
        if a.startswith("--env="):
            k, _, v = a[6:].partition("=")
            if v:
                env[k] = v
    env["REX_BLOCK"] = "block:tab"
    subprocess.run(args[args.index("--") + 1:], env=env)
if "--json" in args:
    print(json.dumps({"window_id": "window:tab", "block_ids": ["block:tab"], "windows": [],
                      "block": {"window_id": "window:tab"}}))
"""


class SideViewTest(unittest.TestCase):
    def test_a_slim_pane_gets_one_line_per_task(self):
        from rich.console import Console
        from ageha import tui
        done = task(status=Status.MERGED, pr_url="https://github.com/o/r/pull/4", created=0.0, updated=60.0)
        waiting = task(status=Status.NEEDS_HUMAN, title="Needs a person", created=0.0, updated=60.0)
        console = Console(width=40, record=True)
        console.print(tui.side([done, waiting], now=120.0))
        out = console.export_text()
        self.assertIn("⏸ Needs a person", out)
        self.assertIn("Add div", out)
        self.assertTrue(all(len(line) <= 40 for line in out.splitlines()))


class RunInTabTest(unittest.TestCase):
    """The pipeline runs in its own tab; the caller waits and gets the same result it would get in-process."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        (base / "rex").write_text(FAKE_REX)
        (base / "rex").chmod(0o755)
        self.log = base / "rex.log"
        self.pipeline = base / "agent-task"
        self.env = mock.patch.dict(os.environ, {"REX_BLOCK": "block:me", "AGEHA_REX": "1", "FAKE_REX_LOG": str(self.log),
                                                "AGENTKIT_STATE_DIR": str(base / "state"), "AGENTKIT_X": "kept",
                                                "PATH": f"{base}:{os.environ['PATH']}"})
        self.env.start()
        self.patches = [mock.patch.object(rexui, "AGENT_TASK", str(self.pipeline)),
                        mock.patch.object(rexui.store, "ROOT", base / "state")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.tmp.cleanup()

    def pipeline_reports(self, status, code):
        self.pipeline.write_text(f"#!{sys.executable}\nimport os, sys\nsys.path.insert(0, {str(HERE.parent)!r})\n"
                                 "from agentkit import rexui\n"
                                 "assert os.environ['AGEHA_IN_TAB'] == '1' and os.environ['AGENTKIT_X'] == 'kept'\n"
                                 f"rexui.write_report({status!r}, {code}, 'report of ' + ' '.join(sys.argv[1:]))\n")
        self.pipeline.chmod(0o755)

    def calls(self):
        return [json.loads(ln) for ln in self.log.read_text().splitlines()]

    def test_merged_run_returns_its_result_and_its_tab_closes(self):
        self.pipeline_reports("merged", 0)
        with mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            rc = rexui.run_in_tab(["-C", "/r", "spec.md"], Path("/tmp"))
        self.assertEqual(rc, 0)
        self.assertIn("report of run -C /r spec.md", out.getvalue())
        calls = self.calls()
        new = calls[0]
        self.assertEqual(new[:3], ["window", "new", "● preparing"])
        self.assertIn("--focus=false", new)
        self.assertIn("--keep-open", new)
        self.assertIn(["wait", "block:tab"], calls)
        self.assertEqual(calls[-1], ["window", "close", "window:tab"])

    def test_a_run_waiting_for_a_person_keeps_its_tab(self):
        self.pipeline_reports("needs_human", 3)
        with mock.patch("sys.stdout", new_callable=__import__("io").StringIO):
            self.assertEqual(rexui.run_in_tab(["spec.md"], Path("/tmp")), 3)
        self.assertNotIn("close", [c[1] for c in self.calls() if len(c) > 1])

    def test_a_finished_run_whose_caller_is_gone_closes_its_own_tab(self):
        log = self.log
        report = Path(self.tmp.name) / "r.json"
        report.write_text("{}")
        with mock.patch.dict(os.environ, {"AGEHA_IN_TAB": "1", "REX_BLOCK": "block:tab", "AGEHA_CALLER_PID": "999999999",
                                          "AGEHA_REPORT": str(report)}):
            rexui.close_if_orphaned(3)  # not merged: kept for reading
            self.assertFalse(log.exists())
            self.assertFalse(report.exists())  # nobody is left to read it
            rexui.close_if_orphaned(0)
        self.assertEqual(self.calls()[-1], ["window", "close", "window:tab"])
        with mock.patch.dict(os.environ, {"AGEHA_IN_TAB": "1", "AGEHA_CALLER_PID": str(os.getpid())}):
            n = len(self.calls())
            rexui.close_if_orphaned(0)  # the caller is alive and closes it itself
            self.assertEqual(len(self.calls()), n)

    def test_no_report_means_failure_and_the_tab_stays(self):
        self.pipeline.write_text("#!/bin/sh\nexit 0\n")
        self.pipeline.chmod(0o755)
        with mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            self.assertEqual(rexui.run_in_tab(["spec.md"], Path("/tmp")), 1)
        self.assertIn("without a result", out.getvalue())


class WorkmuxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        git = lambda *a, cwd=base: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)  # noqa: E731
        src = base / "src"
        src.mkdir()
        git("init", "-q", "-b", "main", cwd=src)
        (src / "a").write_text("a")
        git("add", "a", cwd=src)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=src)
        self.bare = base / "repo"
        self.bare.mkdir()
        git("clone", "-q", "--bare", str(src), str(self.bare / ".bare"))
        (self.bare / ".git").write_text("gitdir: ./.bare\n")
        git("worktree", "add", "-q", "main", "main", cwd=self.bare)
        self.main = self.bare / "main"
        self.plain = src
        self.log = base / "workmux.log"
        receipt = json.dumps({"handle": "t1", "worktree_path": str(self.bare / "t1")})
        recorder(base, "workmux", self.log, receipt)
        self.env = mock.patch.dict(os.environ, {"PATH": f"{base}:{os.environ['PATH']}", "AGEHA_WORKMUX": "1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_bare_layout_repositories_get_their_worktrees_from_workmux(self):
        self.assertTrue(worktrees.bare_layout(self.main))
        wt = worktrees.create(self.main, "agent/t1", "t1", "main", self.bare / "unused")
        self.assertEqual(wt, worktrees.Worktree(str(self.bare / "t1"), "t1"))
        [call] = [json.loads(ln) for ln in self.log.read_text().splitlines()]
        self.assertEqual(call, ["add", "agent/t1", "--name", "t1", "--base", "main", "--headless", "--json"])

    def test_other_repositories_and_workmux_off_use_plain_git(self):
        self.assertFalse(worktrees.bare_layout(self.plain))
        fallback = Path(self.tmp.name) / "wt"
        wt = worktrees.create(self.plain, "agent/x", "x", "main", fallback)
        self.assertEqual(wt, worktrees.Worktree(str(fallback), None))
        self.assertTrue((fallback / "a").exists())
        with mock.patch.dict(os.environ, {"AGEHA_WORKMUX": "0"}):
            self.assertFalse(worktrees.use_workmux(self.main))
        self.assertFalse(self.log.exists())

    def test_removal_goes_through_workmux_and_keeps_the_branch_when_asked(self):
        (self.bare / "t1").mkdir()
        worktrees.remove(self.main, str(self.bare / "t1"), "t1", "agent/t1", delete_branch=False)
        worktrees.remove(self.main, str(self.bare / "t1"), "t1", "agent/t1", delete_branch=True)
        self.assertEqual([json.loads(ln) for ln in self.log.read_text().splitlines()],
                         [["remove", "-f", "-k", "t1"], ["remove", "-f", "t1"]])



class PrNumberTest(unittest.TestCase):
    def test_a_pull_url_becomes_the_hashed_number(self):
        self.assertEqual(tui.pr_number("https://github.com/owner/repo/pull/4"), "#4")

    def test_none_and_empty_url_are_blank(self):
        self.assertEqual(tui.pr_number(None), "")
        self.assertEqual(tui.pr_number(""), "")

    def test_a_url_without_a_trailing_pull_number_is_blank(self):
        self.assertEqual(tui.pr_number("https://github.com/owner/repo/issues/4"), "")
        self.assertEqual(tui.pr_number("https://github.com/owner/repo/pull/"), "")

    def test_a_trailing_slash_after_the_number_is_no_match(self):
        self.assertEqual(tui.pr_number("https://github.com/owner/repo/pull/4/"), "")

    def test_the_dashboard_shows_the_pr_number_of_a_merged_task(self):
        t = task(status=Status.MERGED, pr_url="https://github.com/owner/repo/pull/4")
        console = Console(record=True, width=160)
        console.print(tui.dashboard([t], now=t.updated))
        self.assertIn("#4", console.export_text())


class ModeNameTest(unittest.TestCase):
    def test_records_from_before_the_rename_read_as_remote(self):
        from agentkit import store
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(store, "ROOT", Path(tmp)):
            d = Path(tmp) / "tasks" / "old"
            d.mkdir(parents=True)
            (d / "task.json").write_text(json.dumps({"id": "old", "repo": "/r", "base": "main", "base_sha": "0",
                                                     "mode": "github", "title": "x", "status": "merged"}))
            self.assertEqual(store.load("old").mode, "remote")


if __name__ == "__main__":
    unittest.main()
