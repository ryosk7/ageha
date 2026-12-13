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


class ImplementerPaneTest(unittest.TestCase):
    """D-0046: no tab per task; the implementer of one task at a time works in the pane under the dashboard."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.log = self.base / "rex.log"
        recorder(self.base, "rex", self.log, '{"window_id":"window:w1","block_ids":["block:impl"]}')
        self.env = mock.patch.dict(os.environ, {"REX_BLOCK": "block:me", "AGEHA_REX": "1",
                                                "AGEHA_DASHBOARD_BLOCK": "block:dash",
                                                "PATH": f"{self.base}:{os.environ['PATH']}"})
        self.env.start()
        self.root = mock.patch.object(rexui.store, "ROOT", self.base / "state")
        self.root.start()
        (self.base / "state").mkdir()

    def tearDown(self):
        self.root.stop()
        self.env.stop()
        self.tmp.cleanup()

    def calls(self):
        return [json.loads(ln) for ln in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_starting_a_task_opens_no_tab_or_pane(self):
        rexui.open_task(task(worktree="/w", status=Status.RUNNING))
        self.assertEqual(self.calls(), [])

    def test_the_implementer_opens_under_the_dashboard_and_the_pane_closes_when_the_task_ends(self):
        t = task(worktree="/w", status=Status.RUNNING, pid=os.getpid())
        with mock.patch.object(Task, "save"):
            host = rexui.agent_host(t)
            self.assertIsNotNone(host)
            self.assertEqual(host.open(["impl"], Path("/w")), "block:impl")
            host.open(["impl"], Path("/w"))  # the next round: the previous pane closes first
            t.status = Status.ESCALATED
            rexui.finish(t)
        runs = [c for c in self.calls() if c[0] == "run"]
        self.assertEqual(runs[0][:3], ["run", "-b", "block:dash"])
        self.assertIn("--split=below", runs[0])
        self.assertIn("--focus=false", runs[0])
        self.assertIn(["block", "close", "block:impl"], self.calls())
        self.assertEqual(self.calls()[-1], ["block", "close", "block:impl"])  # whatever the outcome
        self.assertNotIn("window", [c[0] for c in self.calls()])
        self.assertFalse((self.base / "state" / rexui.PANE_LOCK).exists())  # given back

    def test_while_a_running_task_holds_the_pane_another_runs_headless(self):
        holder = task(id="holder", status=Status.RUNNING, pid=os.getpid())
        other = task(id="other", status=Status.RUNNING, pid=os.getpid())
        with mock.patch.object(rexui.store, "load", return_value=holder):
            self.assertIsNotNone(rexui.agent_host(holder))
            self.assertIsNone(rexui.agent_host(other))
            holder.status = Status.MERGED  # it ended without giving the pane back (a crash): the pane is free
            self.assertIsNotNone(rexui.agent_host(other))

    def test_the_pane_of_a_holder_that_died_is_closed_when_another_takes_it(self):
        dead = task(id="dead", status=Status.RUNNING, pid=999999999, agent_block="block:old")
        other = task(id="other", status=Status.RUNNING, pid=os.getpid())
        with mock.patch.object(rexui.store, "load", return_value=dead):
            self.assertIsNotNone(rexui.agent_host(dead.__class__(**{**dead.__dict__, "pid": os.getpid()})))
            self.assertIsNotNone(rexui.agent_host(other))
        self.assertIn(["block", "close", "block:old"], self.calls())

    def test_claims_are_serialized_by_a_lock(self):
        import fcntl, threading
        other = task(id="other", status=Status.RUNNING, pid=os.getpid())
        got = []
        with open(self.base / "state" / (rexui.PANE_LOCK + ".lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)  # someone is deciding who holds the pane
            th = threading.Thread(target=lambda: got.append(rexui._claim(other)))
            th.start()
            th.join(0.5)
            self.assertEqual(got, [])  # waits for that decision
        th.join(5)
        self.assertEqual(got, [True])

    def test_a_killed_run_gives_its_pane_back_when_it_is_reconciled(self):
        t = task(id="killed", status=Status.RUNNING, pid=os.getpid())
        with mock.patch.object(Task, "save"):
            rexui.agent_host(t).open(["impl"], Path("/w"))
        t.pid, t.status = 999999999, Status.ERROR  # what reconcile_stale records, in another process
        rexui.finish(t)
        self.assertEqual(self.calls()[-1], ["block", "close", "block:impl"])
        self.assertFalse((self.base / "state" / rexui.PANE_LOCK).exists())

    def test_a_pane_left_by_a_task_reconciled_outside_rex_is_reaped_later(self):
        t = task(id="killed", status=Status.RUNNING, pid=os.getpid())
        with mock.patch.object(Task, "save"):
            rexui.agent_host(t).open(["impl"], Path("/w"))
        t.pid, t.status = 999999999, Status.ERROR
        with mock.patch.dict(os.environ, {"REX_BLOCK": ""}):
            rexui.finish(t)  # reconciled where Rex cannot be reached: nothing closed
        self.assertNotEqual(self.calls()[-1], ["block", "close", "block:impl"])
        with mock.patch.object(rexui.store, "load", return_value=t):
            rexui.reap()  # later, in Rex (ageha status, or the next run)
        self.assertEqual(self.calls()[-1], ["block", "close", "block:impl"])
        self.assertFalse((self.base / "state" / rexui.PANE_LOCK).exists())

    def test_a_failed_close_keeps_the_holder_so_no_second_pane_opens(self):
        t = task(id="killed", status=Status.RUNNING, pid=os.getpid())
        with mock.patch.object(Task, "save"):
            rexui.agent_host(t).open(["impl"], Path("/w"))
        t.pid, t.status = 999999999, Status.ERROR
        other = task(id="other", status=Status.RUNNING, pid=os.getpid())
        with mock.patch.object(rexui.store, "load", return_value=t), \
                mock.patch.object(rexui, "_rex", side_effect=lambda *a: None if a[:2] == ("block", "close")
                                  else {"blocks": [{"block_id": "block:impl"}]}):
            # the close fails while the pane is still there
            rexui.reap()
            self.assertIsNone(rexui.agent_host(other))  # still held: no second pane
        self.assertTrue((self.base / "state" / rexui.PANE_LOCK).exists())
        with mock.patch.object(rexui.store, "load", return_value=t), \
                mock.patch.object(rexui, "_rex", return_value=None):  # Rex does not answer at all: unknown
            rexui.reap()
        self.assertTrue((self.base / "state" / rexui.PANE_LOCK).exists())
        with mock.patch.object(rexui.store, "load", return_value=t), \
                mock.patch.object(rexui, "_rex", side_effect=lambda *a: None if a[:2] == ("block", "close")
                                  else {"blocks": [{"block_id": "block:impl"}]} if "--all" in a else {"blocks": []}):
            rexui.reap()  # the pane is in another Rex session (this one does not list it): still there
        self.assertTrue((self.base / "state" / rexui.PANE_LOCK).exists())
        with mock.patch.object(rexui.store, "load", return_value=t), \
                mock.patch.object(rexui, "_rex", side_effect=lambda *a: None if a[:2] == ("block", "close")
                                  else {"blocks": [{"block_id": "block:other"}]} if "--all" in a else {"blocks": []}):
            rexui.reap()  # the close failed but Rex lists the pane in no session: it is gone
        self.assertFalse((self.base / "state" / rexui.PANE_LOCK).exists())

    def test_a_task_that_never_had_the_pane_touches_nothing(self):
        rexui.finish(task(status=Status.MERGED, pid=os.getpid()))
        self.assertEqual(list((self.base / "state").iterdir()), [])

    def test_without_a_dashboard_the_implementer_runs_headless(self):
        with mock.patch.dict(os.environ, {"AGEHA_DASHBOARD_BLOCK": ""}):
            self.assertIsNone(rexui.agent_host(task(status=Status.RUNNING, pid=os.getpid())))

    def test_off_outside_rex(self):
        with mock.patch.dict(os.environ, {"REX_BLOCK": ""}):
            rexui.open_task(task(worktree="/w"))
            self.assertIsNone(rexui.agent_host(task()))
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
        self.env = mock.patch.dict(os.environ, {"REX_BLOCK": "block:me", "AGEHA_REX": "1", "AGEHA_DETACHED": "1",
                                                "PATH": f"{base}:{os.environ['PATH']}"})
        self.env.start()
        self.out = Tty()
        self.patches = [mock.patch.object(sys, "stdout", self.out), mock.patch.object(rexui.store, "ROOT", base / "state")]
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
        self.assertEqual([x["state"] for x in r], ["working", "working", "done"])  # (on a terminal: in the foreground)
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
import json, os, sys
args = sys.argv[1:]
open(os.environ["FAKE_REX_LOG"], "a").write(json.dumps(args) + "\\n")
if "--json" in args:
    print(json.dumps({"block_ids": ["block:dash"], "windows": [], "block": {"window_id": "window:me"}}))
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


class RunInBackgroundTest(unittest.TestCase):
    """The pipeline runs as a background process (no tab, D-0046); the caller follows its output and gets the
    same exit code it would get in-process."""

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
                                 "assert os.environ['AGEHA_DETACHED'] == '1' and os.environ['AGENTKIT_X'] == 'kept'\n"
                                 "assert os.environ['AGEHA_DASHBOARD_BLOCK'] == 'block:dash'\n"
                                 "assert os.getsid(0) == os.getpid()  # its own session: it outlives the caller\n"
                                 "print('[agent-task] progress line', flush=True)\n"
                                 f"print('report of ' + ' '.join(sys.argv[1:]))\n"
                                 f"rexui.write_report({status!r}, {code}, 'report')\n")
        self.pipeline.chmod(0o755)

    def calls(self):
        return [json.loads(ln) for ln in self.log.read_text().splitlines()]

    def run_it(self, argv):
        with mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            rc = rexui.run_in_background(argv, Path("/tmp"))
        return rc, out.getvalue()

    def test_the_run_is_followed_and_returns_its_exit_code_without_opening_a_tab(self):
        self.pipeline_reports("merged", 0)
        rc, out = self.run_it(["run", "-C", "/r", "spec.md"])
        self.assertEqual(rc, 0)
        self.assertIn("[agent-task] progress line", out)
        self.assertIn("report of run -C /r spec.md", out)
        self.assertNotIn(["window", "new"], [c[:2] for c in self.calls()])
        self.assertEqual([c for c in self.calls() if c[0] == "split"][0][-1], "watch")  # the dashboard
        self.assertEqual(list((Path(self.tmp.name) / "state" / "reports").iterdir()), [])  # nothing left behind

    def test_a_stopped_run_returns_its_code_too(self):
        self.pipeline_reports("escalated", 4)
        self.assertEqual(self.run_it(["run", "spec.md"])[0], 4)

    def test_a_run_without_a_report_keeps_its_own_exit_code(self):
        self.pipeline.write_text("#!/bin/sh\nexit 2\n")
        self.pipeline.chmod(0o755)
        self.assertEqual(self.run_it(["run", "spec.md"])[0], 2)

    def test_a_run_killed_by_a_signal_reports_it_as_the_shell_would(self):
        self.pipeline.write_text("#!/bin/sh\nkill -KILL $$\n")
        self.pipeline.chmod(0o755)
        self.assertEqual(self.run_it(["run", "spec.md"])[0], 137)

    def test_a_character_split_across_reads_comes_out_whole(self):
        self.pipeline.write_text(f"#!{sys.executable}\nimport sys, time\nb = '日'.encode()\n"
                                 "sys.stdout.buffer.write(b[:1]); sys.stdout.flush(); time.sleep(1.2)\n"
                                 "sys.stdout.buffer.write(b[1:]); sys.stdout.flush()\n")
        self.pipeline.chmod(0o755)
        out = self.run_it(["run", "spec.md"])[1]
        self.assertIn("日", out)
        self.assertNotIn("\ufffd", out)

    def test_no_report_means_failure_and_the_output_is_kept(self):
        self.pipeline.write_text("#!/bin/sh\necho boom\nexit 0\n")
        self.pipeline.chmod(0o755)
        rc, out = self.run_it(["run", "spec.md"])
        self.assertEqual(rc, 1)
        self.assertIn("without a result", out)
        (kept,) = (Path(self.tmp.name) / "state" / "reports").glob("*.log")
        self.assertIn("boom", kept.read_text())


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


class HandoffTest(unittest.TestCase):
    """Background hand-off adoption, child isolation, and 0600 atomic report writes (G5, G6, G13)."""

    def test_g13_handoff_adopts_strips_remembers_and_import_leaves_environ_unchanged(self):
        with mock.patch.object(rexui, "_handoff", rexui.Handoff()), \
                mock.patch.dict(os.environ, {"AGEHA_DETACHED": "1", "AGEHA_REPORT": "/tmp/r.json",
                                             "AGEHA_CALLER_PID": "4242"}):
            h1 = rexui.handoff()
            self.assertEqual(h1, rexui.Handoff(detached=True, report="/tmp/r.json", caller="4242"))
            for key in (rexui.DETACHED, rexui.REPORT, rexui.CALLER):
                self.assertNotIn(key, os.environ)
            # Second call with none present returns the same adopted state.
            self.assertEqual(rexui.handoff(), h1)
            # Present-but-empty replaces state and strips the variable.
            os.environ[rexui.DETACHED] = ""
            h2 = rexui.handoff()
            self.assertEqual(h2, rexui.Handoff(detached=False, report="", caller=""))
            self.assertNotIn(rexui.DETACHED, os.environ)

        # Importing agentkit.rexui leaves os.environ unchanged.
        env = {**os.environ, "AGEHA_DETACHED": "1", "AGEHA_REPORT": "/tmp/imp.json", "AGEHA_CALLER_PID": "99"}
        code = (f"import json, os, sys; sys.path.insert(0, {str(HERE.parent)!r}); "
                "import agentkit.rexui; "
                "print(json.dumps({k: os.environ.get(k) for k in ('AGEHA_DETACHED','AGEHA_REPORT','AGEHA_CALLER_PID')}))")
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
        self.assertEqual(json.loads(p.stdout),
                         {"AGEHA_DETACHED": "1", "AGEHA_REPORT": "/tmp/imp.json", "AGEHA_CALLER_PID": "99"})

    def test_g6_write_report_creates_0600_under_umask_000_with_expected_json(self):
        import stat
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "sub" / "report.json"
            old_umask = os.umask(0o000)
            try:
                with mock.patch.object(rexui, "_handoff", rexui.Handoff()), \
                        mock.patch.dict(os.environ, {"AGEHA_DETACHED": "1", "AGEHA_REPORT": str(report),
                                                     "AGEHA_CALLER_PID": "7"}):
                    rexui.write_report("needs_human", 3, "payload-text")
            finally:
                os.umask(old_umask)
            self.assertTrue(report.is_file())
            self.assertEqual(list(report.parent.iterdir()), [report])
            self.assertEqual(stat.S_IMODE(report.stat().st_mode), 0o600)
            self.assertEqual(json.loads(report.read_text()),
                             {"status": "needs_human", "exit": 3, "text": "payload-text"})

    def test_g5_background_cli_strips_handoff_before_children_and_still_writes_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            report = base / "report.json"
            spec = base / "spec.md"
            spec.write_text("---\ntitle: Demo\nallowed_paths:\n  - a.py\n---\n\n## Goal\nDemo\n\n"
                            "## Input domain\nNone\n\n## Out of scope\nNone\n")
            child_seen = base / "child_seen.json"
            runner = (
                f"import json, os, subprocess, sys; sys.path.insert(0, {str(HERE.parent)!r})\n"
                "from unittest import mock\n"
                "from agentkit import cli, rexui, task\n"
                "def fake_run(*_a, **_kw):\n"
                "    for k in ('AGEHA_DETACHED', 'AGEHA_REPORT', 'AGEHA_CALLER_PID'):\n"
                "        assert k not in os.environ, f'leaked in parent: {k}'\n"
                "    out = subprocess.run([sys.executable, '-c',\n"
                "        'import json, os; print(json.dumps([k for k in (\"AGEHA_DETACHED\",\"AGEHA_REPORT\",\"AGEHA_CALLER_PID\") if k in os.environ]))'],\n"
                "        capture_output=True, text=True, check=True).stdout\n"
                f"    open({str(child_seen)!r}, 'w').write(out)\n"
                "    rexui.write_report('merged', 0, 'ok')\n"
                "    return 0\n"
                "with mock.patch.object(rexui, 'available', return_value=True), \\\n"
                "        mock.patch.object(rexui, 'run_in_background', side_effect=AssertionError('recursed')), \\\n"
                "        mock.patch.object(task, 'run', side_effect=fake_run):\n"
                f"    rc = cli.main(['run', {str(spec)!r}])\n"
                "sys.exit(rc)\n"
            )
            env = {**os.environ, "AGEHA_DETACHED": "1", "AGEHA_REPORT": str(report), "AGEHA_CALLER_PID": "1234"}
            p = subprocess.run([sys.executable, "-c", runner], capture_output=True, text=True, env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(child_seen.read_text()), [])
            self.assertTrue(report.is_file())
            self.assertEqual(json.loads(report.read_text()), {"status": "merged", "exit": 0, "text": "ok"})


class StreamFeedTest(unittest.TestCase):
    """The dashboard reads every model's work live from the task's runtime stream files (chat/S7, part 3a)."""

    def setUp(self):
        from ageha import fleet
        from agentkit import store
        self.fleet = fleet
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = self.root / "cfg"
        for p in (mock.patch.object(store, "ROOT", self.root / "state"),
                  mock.patch.object(fleet, "_config_dirs", return_value=[("fam", self.cfg)])):
            p.start()
            self.addCleanup(p.stop)
        self.t = task(id="t", created=100.0, status=Status.RUNNING, pid=os.getpid())

    def stream(self, name, who, lines, mtime=None):
        logs = self.t.dir / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        body = f"#who\t{who}\n" + "".join(f"{ts}\t{seq}\t{json.dumps(d)}\n" for ts, seq, d in lines)
        f = logs / name
        f.write_text(body)
        if mtime is not None:
            os.utime(f, (mtime, mtime))
        return f

    @staticmethod
    def tool(name, path):
        return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name,
                                                             "input": {"file_path": path}}]}}

    @staticmethod
    def command(cmd):
        return {"type": "item.started", "item": {"type": "command_execution", "command": cmd}}

    @staticmethod
    def agy_tool(path):
        return {"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "View",
                                                         "tool_info": {"parameters": {"Path": path}}}}

    def feed(self):
        console = Console(width=100, record=True, file=io.StringIO())
        console.print(tui.feed_view(self.t, now=500.0))
        return console.export_text()

    def test_the_feed_shows_every_role_from_its_stream_file_without_a_worktree(self):
        self.stream("implement-1.stream", "impl-m", [(200.0, 1, self.command("make test"))])
        self.stream("review-1-a.stream", "rev-m", [(201.0, 1, self.tool("Read", "a.py"))])
        self.stream("architect.stream", "arch-m", [(202.0, 1, self.agy_tool("b.py"))])
        out = self.feed()
        self.assertIn("$ make test", out)
        self.assertIn("Read a.py", out)
        self.assertIn("View b.py", out)
        self.assertNotIn("No activity yet", out)
        self.assertEqual([a.who for a in tui.activity(self.t)], ["impl-m", "rev-m", "arch-m"])

    def test_a_stream_without_actions_shows_no_activity_yet(self):
        self.stream("implement-1.stream", "impl-m", [])
        self.stream("review-1-a.stream", "rev-m", [(200.0, 1, {"type": "thread.started"})])
        (self.t.dir / "logs" / "partial.stream").write_text('#who\tx\n200.0\t1\t{"type": "assis')
        self.assertEqual(tui.activity(self.t), [])
        self.assertIn("No activity yet", self.feed())

    def test_transcripts_and_streams_merge_by_time_then_seq_stably(self):
        self.t.worktree = "/w/t"
        proj = board.project_dir(self.cfg, self.t.worktree)
        proj.mkdir(parents=True)
        (proj / "s.jsonl").write_text(json.dumps({"timestamp": "1970-01-01T00:05:00Z", "message": {
            "role": "assistant", "content": [{"type": "tool_use", "name": "Edit",
                                              "input": {"file_path": "/w/t/x.py"}}]}}) + "\n")
        self.stream("review-1-a.stream", "rev-m", [(301.0, 2, self.tool("Read", "/w/t/late.py")),
                                                   (250.0, 5, self.tool("Read", "/w/t/b.py")),
                                                   (250.0, 5, self.tool("Read", "/w/t/c.py"))])
        self.stream("review-1-b.stream", "rev-n", [(250.0, 3, self.tool("Grep", "/w/t/a.py"))])
        acts = self.fleet.task_actions(self.t)
        self.assertEqual([a.text for a in acts],
                         ["Grep a.py", "Read b.py", "Read c.py", "Edit x.py", "Read late.py"])
        self.assertEqual(acts[3].who, "fam")
        self.assertEqual(tui.activity(self.t), acts)

    def test_files_last_modified_before_since_are_not_read(self):
        self.stream("old.stream", "old-m", [(150.0, 1, self.command("old"))], mtime=150.0)
        self.stream("new.stream", "new-m", [(400.0, 1, self.command("new"))], mtime=400.0)
        self.assertEqual([a.text for a in self.fleet.task_actions(self.t, since=300.0)], ["$ new"])
        self.assertEqual([a.text for a in self.fleet.task_actions(self.t)], ["$ old", "$ new"])

    def test_a_stream_file_that_vanishes_before_its_check_is_skipped(self):
        kept = self.stream("a.stream", "m", [(200.0, 1, self.command("kept"))])
        gone = self.t.dir / "logs" / "b.stream"
        with mock.patch.object(Path, "glob", return_value=iter([kept, gone])):
            acts = self.fleet.task_actions(self.t)
        self.assertEqual([a.text for a in acts], ["$ kept"])

    def test_only_stream_files_are_read_never_the_prompt(self):
        logs = self.t.dir / "logs"
        logs.mkdir(parents=True)
        secret = "#who\tm\n200.0\t1\t" + json.dumps(self.command("PROMPT-TEXT")) + "\n"
        (logs / "implement-1.prompt").write_text(secret)
        (logs / "prompt.txt").write_text(secret)
        self.stream("implement-1.stream", "m", [(200.0, 1, self.command("ok"))])
        self.assertEqual([a.text for a in self.fleet.task_actions(self.t)], ["$ ok"])
        self.assertNotIn("PROMPT-TEXT", self.feed())

    def test_parallel_reviewers_all_show_and_the_row_shows_the_latest_with_its_model(self):
        self.stream("review-1-a.stream", "rev-a", [(200.0, 1, self.tool("Read", "a.py")),
                                                   (220.0, 4, self.tool("Read", "a2.py"))])
        self.stream("review-1-b.stream", "rev-b", [(210.0, 2, self.tool("Grep", "b.py")),
                                                   (230.0, 6, self.tool("Grep", "b2.py"))])
        e = self.fleet.Entry("t", "task", self.t.title, "impl", since=205.0, task=self.t)
        self.assertEqual([(a.who, a.text) for a in self.fleet.detail(e)],
                         [("rev-b", "Grep b.py"), ("rev-a", "Read a2.py"), ("rev-b", "Grep b2.py")])
        step = board.Step("review", board.ACTIVE, 205.0)
        with mock.patch.object(tui, "_steps", return_value=([step], [])):
            rows = tui._entry_rows(e, False, now=240.0)
            side = Console(width=120, record=True, file=io.StringIO())
            side.print(tui.side([self.t], now=240.0))
            card = Console(width=120, record=True, file=io.StringIO())
            card.print(tui._running_card(self.t, now=240.0))
        self.assertTrue(rows[1].plain.endswith("rev-b: Grep b2.py"), rows[1].plain)
        self.assertIn("rev-b: Grep b2.py", side.export_text())
        self.assertIn("rev-b: Grep b2.py", card.export_text())
        self.assertNotIn("rev-a: Read a2.py", side.export_text())

    def test_a_task_transcript_is_labelled_by_its_config_dir_not_by_the_planned_implementer(self):
        self.t.worktree = "/w/t"
        proj = board.project_dir(self.cfg, self.t.worktree)
        proj.mkdir(parents=True)
        (proj / "s.jsonl").write_text(json.dumps({"timestamp": "1970-01-01T00:05:00Z", "message": {
            "role": "assistant", "content": [{"type": "tool_use", "name": "Edit",
                                              "input": {"file_path": "/w/t/x.py"}}]}}) + "\n")
        e = self.fleet.Entry("t", "task", self.t.title, "planned-impl", transcripts=(proj / "s.jsonl",),
                             worktree=self.t.worktree, since=200.0, task=self.t)
        self.assertEqual([(a.who, a.text) for a in self.fleet.detail(e)], [("fam", "Edit x.py")])
        with mock.patch.object(tui, "_steps", return_value=([board.Step("review", board.ACTIVE, 200.0)], [])):
            row = tui._entry_rows(e, False, now=400.0)[1].plain
        self.assertTrue(row.endswith("fam: Edit x.py"), row)
        self.assertNotIn("planned-impl", row)

    def test_a_step_that_just_started_still_shows_the_tasks_latest_action_on_its_row(self):
        self.stream("implement-1.stream", "impl-m", [(200.0, 1, self.command("make test"))], mtime=200.0)
        e = self.fleet.Entry("t", "task", self.t.title, "impl", since=300.0, task=self.t)
        self.assertEqual(self.fleet.detail(e), [])  # the detail starts at the current step
        step = board.Step("review", board.ACTIVE, 300.0)
        with mock.patch.object(tui, "_steps", return_value=([step], [])):
            row = tui._entry_rows(e, False, now=305.0)[1].plain
            side = Console(width=120, record=True, file=io.StringIO())
            side.print(tui.side([self.t], now=305.0))
            card = Console(width=120, record=True, file=io.StringIO())
            card.print(tui._running_card(self.t, now=305.0))
        self.assertTrue(row.endswith("impl-m: $ make test"), row)
        self.assertIn("impl-m: $ make test", side.export_text())
        self.assertIn("impl-m: $ make test", card.export_text())


if __name__ == "__main__":
    unittest.main()
