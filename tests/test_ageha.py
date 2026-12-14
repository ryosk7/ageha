"""The ageha command: approval flow, status, history, progress view, dispatch."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from test_task import RepoFixture  # noqa: E402
from agentkit import human  # noqa: E402

AGEHA = HERE.parent / "bin" / "ageha"


class AgehaFixture(RepoFixture):
    """Runs tasks through the real pipeline with fakes, then drives ageha in-process against the same state."""

    def setUp(self):
        super().setUp()
        from agentkit import store
        from agenttrace import otlp
        self.store, self._root = store, store.ROOT
        store.ROOT = self.state
        # in-process runs must not reach the real Langfuse or the caller's Rex report/tab state: scrub any
        # ambient LANGFUSE_* and Rex report/tab vars from os.environ, and stub the config seam an import-time
        # otlp.ENV_FILE would otherwise feed the exporter
        patched = {k: v for k, v in os.environ.items()
                   if k not in ("AGEHA_REPORT", "AGEHA_IN_TAB", "AGEHA_CALLER_PID", "TRACEPARENT",
                                "AGENTKIT_EXTRA_REVIEW_WHEN")
                   and not k.startswith("LANGFUSE_")}
        self.env["AGEHA_FACTS_DIR"] = str(self.state / "facts")
        patched.update({k: v for k, v in self.env.items()
                        if k.startswith(("AGENTKIT_", "AGEHA_", "GIT_", "FAKE_", "AGENTTRACE_"))})
        patched.update({k: "" for k in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")})
        self._env = mock.patch.dict(os.environ, patched, clear=True)
        self._env.start()
        self._no_trace = mock.patch.object(otlp, "load_config", return_value=None)
        self._no_trace.start()
        from ageha import approval
        self._foreground = mock.patch.object(approval, "BACKGROUND_MERGE", False)
        self._foreground.start()

    def tearDown(self):
        self._foreground.stop()
        self._no_trace.stop()
        self._env.stop()
        self.store.ROOT = self._root
        super().tearDown()

    def waiting_task(self):
        n = self.calls("implement") + 1  # fake scripts are numbered per call
        self.script(f"implement-{n}.sh", "echo '# x' >> calc.py; echo 'x = 1' > other.py\n")  # other.py: not allowed
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (3, "needs_human"), r)
        return r["task"]

    def ageha(self, *args, ask=None, tty=True):
        from agentkit import human
        from ageha import cli
        out = io.StringIO()
        # rich sizes its output to COLUMNS: pin a wide terminal so the views do not depend on where tests run
        # (a narrow caller got the slim side view and cut step names; 2026-12-10, the Stop hook's verify)
        # one patch point for the human check: both cmd_approve and task.approve look it up on the module
        with redirect_stdout(out), mock.patch.object(human, "human_terminal", return_value=tty), \
                mock.patch.dict(os.environ, {"COLUMNS": "120", "LINES": "50"}):
            if args[0] == "approve":
                rc = cli.cmd_approve(args[1] if len(args) > 1 else None, ask=ask or (lambda _: "n"))
            else:
                rc = cli.main(list(args))
        return rc, out.getvalue()


class HumanTerminalTest(unittest.TestCase):
    """G2: the one predicate every screen asks before approval — both streams TTYs, and not inside Claude Code."""

    def _env(self, claude_code=None):
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        if claude_code is not None:
            env["CLAUDECODE"] = claude_code
        return mock.patch.dict(os.environ, env, clear=True)  # an ambient CLAUDECODE must not leak in

    def test_a_person_at_a_terminal(self):
        with mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                self._env():
            self.assertTrue(human.human_terminal())

    def test_claude_code_present_but_empty_is_an_agent(self):
        # present-but-empty counts as an agent: deliberately stricter than the old `not os.environ.get(...)`
        # check, which treated an empty value as a human
        with mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                self._env(claude_code=""):
            self.assertFalse(human.human_terminal())

    def test_a_missing_tty_is_not_a_person(self):
        with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                self._env():
            self.assertFalse(human.human_terminal())


class BareAgehaTest(unittest.TestCase):
    """Bare `ageha` (no arguments) opens the chat iff `human.human_terminal()` is true; else prints help and exits 0."""

    def _env(self, claude_code=None):
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        if claude_code is not None:
            env["CLAUDECODE"] = claude_code
        return mock.patch.dict(os.environ, env, clear=True)

    def test_non_terminal_prints_help_and_exits_0(self):
        from ageha import chat, cli
        for stdin_tty, stdout_tty in ((False, False), (False, True), (True, False)):
            with self.subTest(stdin_tty=stdin_tty, stdout_tty=stdout_tty):
                out = io.StringIO()
                with redirect_stdout(out), self._env(), \
                        mock.patch.object(sys.stdin, "isatty", return_value=stdin_tty), \
                        mock.patch.object(sys.stdout, "isatty", return_value=stdout_tty), \
                        mock.patch.object(chat, "run", side_effect=AssertionError("chat.run should not be called")):
                    rc = cli.main([])
                self.assertEqual(rc, 0)
                self.assertIn("open the chat", out.getvalue())
                self.assertIn("ageha run", out.getvalue())

    def test_terminals_with_claudecode_set_prints_help_and_exits_0(self):
        from ageha import chat, cli
        for value in ("1", ""):  # even empty CLAUDECODE counts as an agent
            with self.subTest(claudecode=value):
                out = io.StringIO()
                with redirect_stdout(out), self._env(claude_code=value), \
                        mock.patch.object(sys.stdin, "isatty", return_value=True), \
                        mock.patch.object(sys.stdout, "isatty", return_value=True), \
                        mock.patch.object(chat, "run", side_effect=AssertionError("chat.run should not be called")):
                    rc = cli.main([])
                self.assertEqual(rc, 0)
                self.assertIn("open the chat", out.getvalue())

    def test_terminals_without_claudecode_calls_chat_run(self):
        from ageha import chat, cli
        with self._env(), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(chat, "run", return_value=0) as run_mock:
            rc = cli.main([])
        self.assertEqual(rc, 0)
        run_mock.assert_called_once_with()

    def test_help_flags_still_print_help_in_a_human_terminal(self):
        from ageha import chat, cli
        for flag in ("-h", "--help", "help"):
            with self.subTest(flag=flag):
                out = io.StringIO()
                with redirect_stdout(out), self._env(), \
                        mock.patch.object(sys.stdin, "isatty", return_value=True), \
                        mock.patch.object(sys.stdout, "isatty", return_value=True), \
                        mock.patch.object(chat, "run", side_effect=AssertionError("chat.run should not be called")):
                    rc = cli.main([flag])
                self.assertEqual(rc, 0)
                self.assertIn("open the chat", out.getvalue())


class ApproveTest(AgehaFixture):
    def test_escalated_task_is_offered_with_a_warning_and_can_be_merged(self):
        from test_task import fail_review
        for n in (1, 2, 3):
            self.script(f"implement-{n}.sh", f"echo '# try {n}' >> calc.py\n")
            self.script(f"review-{n}.json", json.dumps(fail_review(1)))
        rc, r = self.run_task()
        self.assertEqual(r["status"], "escalated", r)
        prompts = []
        rc, out = self.ageha("approve", ask=lambda p: prompts.append(p) or "y")
        self.assertIn("stopped without passing review", prompts[0])
        self.assertIn(f"ageha resume {r['task']}", prompts[0])
        self.assertIn("Open blocking findings", out)
        self.assertEqual(rc, 0, out)
        self.assertIn("# try", self.git("show", "main:calc.py"))

    def test_nothing_waiting(self):
        rc, out = self.ageha("approve")
        self.assertEqual(rc, 0)
        self.assertIn("No changes are waiting for approval.", out)

    def test_summary_then_yes_merges(self):
        tid = self.waiting_task()
        prompts = []
        rc, out = self.ageha("approve", ask=lambda p: prompts.append(p) or "y")
        self.assertEqual(rc, 0, out)
        self.assertIn("Why a person must approve", out)
        self.assertIn("other.py", out)
        self.assertEqual(len(prompts), 1)
        self.assertIn("[y/N/q]", prompts[0])
        self.assertEqual(self.store.load(tid).status.value, "merged")
        self.assertEqual(self.git("rev-list", "--count", "main"), "2")

    def test_conflicting_approval_says_how_to_hand_the_work_back_and_moves_on(self):
        # the base moved with a conflicting change after both tasks were waiting: the first approval comes
        # back at once with a pointer to `ageha resume` (not counted as a failure), and the loop goes on to
        # the next candidate, which merges
        tid = self.waiting_task()
        n = self.calls("implement") + 1
        self.script(f"implement-{n}.sh", "echo 'x = 1' > other2.py\n")  # other2.py: not allowed, and main's move does not touch it
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"]), (3, "needs_human"), r)
        tid2 = r["task"]
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n# main\n")
        self.git("commit", "-qam", "main moved")
        prompts = []
        rc, out = self.ageha("approve", ask=lambda p: prompts.append(p) or "y")
        self.assertEqual(rc, 0, out)
        self.assertIn("Approved, but main moved and conflicts with this change", out)
        self.assertIn(f"`ageha resume {tid}`", out)
        self.assertNotIn("merge failed", out)
        t = self.store.load(tid)
        self.assertEqual((t.status.value, t.stop_reason), ("needs_human", "rebase_conflict"))
        self.assertEqual(self.store.load(tid2).status.value, "merged")
        self.assertEqual(len(prompts), 2)  # went on to the next candidate

    def test_default_answer_keeps_the_task_waiting(self):
        tid = self.waiting_task()
        rc, out = self.ageha("approve", ask=lambda _: "")
        self.assertEqual(rc, 0)
        self.assertIn("Not approved", out)
        self.assertEqual(self.store.load(tid).status.value, "needs_human")

    def test_quit_stops_asking(self):
        self.waiting_task()
        self.waiting_task()
        asked = []
        rc, out = self.ageha("approve", ask=lambda p: asked.append(p) or "q")
        self.assertEqual(len(asked), 1)
        self.assertIn("Quitting", out)

    def test_refused_without_a_person_at_a_terminal(self):
        self.waiting_task()
        rc, _ = self.ageha("approve", tty=False)
        self.assertEqual(rc, 2)

    def test_refused_at_the_merge_entry_point_after_the_screen_check(self):
        # G1: the screen's early check passed (a human terminal), but by the merge entry point the
        # predicate no longer says human: the late NotHuman maps to the same refusal and exit 2, and
        # nothing is recorded or merged
        tid = self.waiting_task()
        from agentkit import events
        from ageha import cli
        err, out = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(human, "human_terminal", side_effect=[True, False]):
            rc = cli.cmd_approve(tid, ask=lambda _: "y")
        self.assertEqual(rc, 2)
        self.assertIn("Agents cannot approve", err.getvalue())
        self.assertEqual([e for e in events.for_task(tid) if e.type == "approved"], [])
        self.assertEqual(self.store.load(tid).status.value, "needs_human")
        self.assertEqual(self.git("rev-list", "--count", "main"), "1")  # nothing merged

    def test_the_exit_code_keeps_the_first_failed_merge_and_a_conflict_counts_for_nothing(self):
        # G3: a conflict is not a failure of the approval and contributes nothing to the exit code;
        # the first non-zero merge code wins, and the loop goes on to the end
        from ageha import approval, cli
        t = self.store.load(self.waiting_task())
        results = [approval.Result("conflict", 3, t), approval.Result("failed", 7, t),
                   approval.Result("failed", 9, t), approval.Result("merged", 0, t)]
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(human, "human_terminal", return_value=True), \
                mock.patch.object(approval, "candidates", return_value=[t] * 4), \
                mock.patch.object(approval, "approve", side_effect=results):
            rc = cli.cmd_approve(None, ask=lambda _: "y")
        o = out.getvalue()
        self.assertEqual(rc, 7, o)
        self.assertIn("Approved, but main moved and conflicts with this change", o)
        self.assertEqual(o.count("Approved, but the merge failed"), 2, o)
        self.assertIn("Merged.", o)

    def test_launcher_refuses_inside_an_agent(self):
        p = subprocess.run([str(AGEHA), "approve"], capture_output=True, text=True,
                           env={**self.env, "CLAUDECODE": "1"})
        self.assertEqual(p.returncode, 2)
        self.assertIn("Agents cannot approve", p.stderr)

    def test_an_explicit_id_offers_only_that_task(self):
        # with an explicit id, only that task is offered; the other waiting task is not even shown
        tid1 = self.waiting_task()
        tid2 = self.waiting_task()
        prompts = []
        rc, out = self.ageha("approve", tid2, ask=lambda p: prompts.append(p) or "y")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(prompts), 1)
        self.assertIn(f"ID: {tid2}\n", out)
        self.assertNotIn(f"ID: {tid1}\n", out)  # anchored: a task id is a prefix of the other's
        self.assertEqual(self.store.load(tid2).status.value, "merged")
        self.assertEqual(self.store.load(tid1).status.value, "needs_human")

    def test_approval_approve_classifies_a_conflict(self):
        # the one module classifies what an approval came out as: a conflict is kind "conflict"
        # (not a failure of the approval), the task waits again as needs_human / rebase_conflict,
        # and nothing was merged
        from ageha import approval
        tid = self.waiting_task()
        (self.repo / "calc.py").write_text("def add(a, b):\n    return b + a  # main\n")
        self.git("commit", "-qam", "main moved")
        with mock.patch.object(human, "human_terminal", return_value=True), redirect_stdout(io.StringIO()):
            result = approval.approve(tid, "terminal")
        self.assertEqual(result.kind, "conflict")
        self.assertEqual(result.code, 3)
        self.assertEqual((result.task.status.value, result.task.stop_reason), ("needs_human", "rebase_conflict"))
        self.assertEqual(self.git("rev-list", "--count", "main"), "2")  # nothing was merged


class RecheckTest(AgehaFixture):
    def test_still_needing_a_human_keeps_waiting_and_nothing_merges(self):
        tid = self.waiting_task()
        rc, out = self.ageha("recheck")
        self.assertEqual(self.store.load(tid).status.value, "needs_human")
        self.assertIn("other.py", " ".join(self.store.load(tid).human_reasons))
        self.assertEqual(self.git("rev-list", "--count", "main"), "1")

    def test_a_reason_the_current_policy_dropped_lets_it_merge_without_approval(self):
        (self.repo / ".agent-policy.json").write_text('{"human_review": ["calc.py"]}')
        self.git("add", "-A")
        self.git("commit", "-qm", "policy: calc.py needs a human")
        self.script("implement-1.sh", "echo '# x' >> calc.py\n")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "needs_human", r)
        self.git("rm", "-q", ".agent-policy.json")
        self.git("commit", "-qm", "policy relaxed")
        rc, out = self.ageha("recheck", r["task"])
        t = self.store.load(r["task"])
        self.assertEqual((rc, t.status.value), (0, "merged"), out)
        self.assertNotIn("human-approved", t.message)
        self.assertIn("# x", self.git("show", "main:calc.py"))


class DiscardTest(AgehaFixture):
    """`ageha discard`: one Japanese line instead of the pipeline's JSON, saying where the work was kept."""

    def test_discard_says_where_the_work_went(self):
        tid = self.waiting_task()
        rc, out = self.ageha("discard", tid)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.strip().startswith(f"Discarded: {tid}"), out)
        self.assertNotIn("{", out)  # the JSON report is not shown
        t = self.store.load(tid)
        self.assertEqual(t.status.value, "discarded")
        self.assertTrue(t.final_patch and t.final_patch.endswith("final.patch"), out)
        self.assertTrue(Path(t.final_patch).is_file())
        self.assertIn(t.final_patch, out)  # stdout says where the work was saved
        self.assertEqual(len(out.strip().splitlines()), 1)  # one line, not the JSON report

    def test_discard_without_changes_says_there_was_nothing_to_save(self):
        tid = self.waiting_task()
        t = self.store.load(tid)
        self.git("reset", "-q", "--hard", t.base_sha, cwd=Path(t.worktree))  # worktree matches the base
        rc, out = self.ageha("discard", tid)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"Discarded: {tid}", out)
        self.assertIn("there were no changes to save", out)
        self.assertNotIn("{", out)
        self.assertEqual(self.store.load(tid).status.value, "discarded")

    def test_discarding_twice_fails(self):
        tid = self.waiting_task()
        rc, _ = self.ageha("discard", tid)
        self.assertEqual(rc, 0)
        err = io.StringIO()
        with redirect_stderr(err):
            rc, out = self.ageha("discard", tid)
        self.assertEqual(rc, 2, out)
        self.assertIn("Cannot discard:", err.getvalue())
        self.assertEqual(self.store.load(tid).status.value, "discarded")

    def test_discarding_an_unknown_task_fails(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc, _ = self.ageha("discard", "no-such-task")
        self.assertEqual(rc, 2)
        self.assertIn("Cannot discard:", err.getvalue())

    def test_argument_errors_and_help_via_argparse(self):
        tid = self.waiting_task()
        p = subprocess.run([str(AGEHA), "discard", tid, "extra"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2, p.stderr)
        p = subprocess.run([str(AGEHA), "discard"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(self.store.load(tid).status.value, "needs_human")  # the task is unchanged
        p = subprocess.run([str(AGEHA), "discard", "--help"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("usage: ageha discard", p.stdout)


class StatusHistoryWatchTest(AgehaFixture):
    def test_status_lists_tasks_and_points_to_approve(self):
        tid = self.waiting_task()
        rc, out = self.ageha("status")
        self.assertIn(tid, out)
        self.assertIn("waiting for approval", out)
        self.assertIn("ageha approve", out)
        rc, out = self.ageha("status", tid)
        self.assertIn("Next step", out)

    def test_status_repairs_a_stale_running_task(self):
        rc, r = self.run_task()
        f = self.state / "tasks" / r["task"] / "task.json"
        d = json.loads(f.read_text())
        d.update(status="running", pid=2 ** 22 + 4321)
        f.write_text(json.dumps(d))
        rc, out = self.ageha("status")
        self.assertIn("Fixed the record", out)
        self.assertEqual(self.store.load(r["task"]).stop_reason, "interrupted")

    def test_history_shows_the_recorded_steps(self):
        tid = self.waiting_task()
        rc, out = self.ageha("history", tid)
        for word in ("started", "spec reviewed", "implemented", "verified", "reviewed", "waiting for approval"):
            self.assertIn(word, out)

    def test_watch_once(self):
        self.waiting_task()
        rc, out = self.ageha("watch", "--once")
        self.assertIn("No tasks are running", out)
        self.assertIn("Waiting for a decision", out)

    def test_watch_one_task_shows_each_step_and_the_outcome(self):
        tid = self.waiting_task()
        rc, out = self.ageha("watch", tid, "--once")
        self.assertEqual(rc, 0)
        for word in ("spec review", "implement 1", "verify 1", "review 1", "merge", "waiting for a decision", "needs a person"):
            self.assertIn(word, out)

    def test_feed_without_transcripts(self):
        tid = self.waiting_task()
        rc, out = self.ageha("watch", tid, "--feed", "--once")
        self.assertIn("No activity yet", out)

    def test_import_and_unknown_command(self):
        rc, out = self.ageha("import")
        self.assertIn("Imported", out)
        p = subprocess.run([str(AGEHA), "bogus"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2)


class ColumnAlignTest(unittest.TestCase):
    """`one_line` pads the status label by terminal display width, so ids line up under Japanese labels."""

    def _task(self, status, stop_reason=None, pid=None):
        from agentkit.store import Task
        return Task(id="task-1", repo="/r", base="main", base_sha="s", mode="local", title="t",
                    status=status, stop_reason=stop_reason, pid=pid)

    def test_display_width_counts_full_width_chars_as_two(self):
        from ageha import views
        self.assertEqual(views.display_width("abc"), 3)
        self.assertEqual(views.display_width("エラー"), 6)
        self.assertEqual(views.display_width("merge 済み"), 10)
        self.assertEqual(views.display_width("（）"), 4)

    def test_pad_fills_to_display_width(self):
        from ageha import views
        self.assertEqual(views.display_width(views.pad("エラー", 10)), 10)
        self.assertEqual(views.pad("abcdef", 3), "abcdef")

    def test_one_line_puts_the_id_at_the_same_display_column(self):
        from ageha import views
        from agentkit.store import Status
        labels = [("error", Status.ERROR, None, None),
                  ("merged", Status.MERGED, None, None),
                  ("running (no process)", Status.RUNNING, None, 2 ** 22 + 4321),
                  ("escalated (no progress)", Status.ESCALATED, "no_progress", None)]
        columns = []
        for label, status, stop_reason, pid in labels:
            t = self._task(status, stop_reason, pid)
            self.assertEqual(views.status_label(t), label)
            line = views.one_line(t)
            columns.append(views.display_width(line[:line.index(t.id)]))
        self.assertEqual(len(set(columns)), 1, columns)
        self.assertEqual(columns[0], 34)  # 32 display columns of padded label + 2 spaces


class ModelsSeenTest(AgehaFixture):
    def test_models_shows_no_observations_when_facts_dir_is_empty(self):
        with tempfile.TemporaryDirectory() as facts:
            with mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": facts}):
                rc, out = self.ageha("models")
        self.assertEqual(rc, 0)
        self.assertIn("Seen per endpoint", out)
        self.assertIn("No calls observed yet.", out)

    def test_models_shows_per_scope_observations(self):
        from agentkit import modelfacts as mf
        with tempfile.TemporaryDirectory() as facts:
            with mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": facts}):
                mf.record(mf.Observation(
                    scope="claude-code:example.test:8081", at=1.0, ok=True, input_tokens=100, output_tokens=50,
                    elapsed_s=2.0, stated_context_window=100000, stated_max_output_tokens=32000,
                    overflow=False, error_n_ctx=None, error_prompt_tokens=None, rate_limited=False, concurrent=0))
                mf.record(mf.Observation(
                    scope="claude-code:example.test:8081", at=2.0, ok=False, input_tokens=None, output_tokens=None,
                    elapsed_s=4.0, stated_context_window=None, stated_max_output_tokens=None,
                    overflow=True, error_n_ctx=65536, error_prompt_tokens=70000, rate_limited=True, concurrent=0))
                mf.record(mf.Observation(
                    scope="codex-cli:m", at=3.0, ok=True, input_tokens=10, output_tokens=5,
                    elapsed_s=0.5, stated_context_window=None, stated_max_output_tokens=None,
                    overflow=False, error_n_ctx=None, error_prompt_tokens=None, rate_limited=False, concurrent=0))
                rc, out = self.ageha("models")
        self.assertEqual(rc, 0)
        self.assertIn("Seen per endpoint", out)
        self.assertNotIn("No calls observed yet.", out)
        lines = [ln for ln in out.splitlines() if "claude-code:example.test:8081" in ln]
        self.assertEqual(len(lines), 1, out)
        line = lines[0]
        for expected in ("2 calls", "last 200", "1 failures", "1 overflows", "1 rate-limited",
                         "context 100000", "max output 32000", "median 3.00s"):
            self.assertIn(expected, line)
        codex_lines = [ln for ln in out.splitlines() if "codex-cli:m" in ln]
        self.assertEqual(len(codex_lines), 1, out)
        self.assertIn("1 calls", codex_lines[0])
        self.assertIn("median 0.50s", codex_lines[0])
        self.assertNotIn("context ", codex_lines[0])


if __name__ == "__main__":
    unittest.main()
