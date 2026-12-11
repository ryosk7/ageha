"""Minimal chat screen over the chat log (ageha/chat.py) and in-chat /approve."""

import fcntl
import io
import json
import os
import pty
import select
import signal
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from test_ageha import AGEHA, AgehaFixture  # noqa: E402
from test_task import fail_review  # noqa: E402
from test_stream import StateFixture  # noqa: E402
from ageha import approval, chat, chatlog, fleet, views  # noqa: E402
from agentkit import events, human  # noqa: E402


def _script(*items, prompts: list[str] | None = None):
    """Build an input_fn that records prompts (if given) and yields strings or raises exceptions in order."""
    it = iter(items)

    def _input(prompt=""):
        if prompts is not None:
            prompts.append(prompt)
        nxt = next(it)
        if isinstance(nxt, BaseException) or (isinstance(nxt, type) and issubclass(nxt, BaseException)):
            raise nxt
        return nxt

    return _input


class _SigintWriter:
    """StringIO wrapper that sends a real SIGINT to this process the first time `trigger` is written."""

    def __init__(self, trigger: str):
        self.buf = io.StringIO()
        self.trigger = trigger
        self.fired = False

    def write(self, s: str) -> int:
        self.buf.write(s)
        if not self.fired and self.trigger in self.buf.getvalue():
            self.fired = True
            os.kill(os.getpid(), signal.SIGINT)
        return len(s)

    def flush(self) -> None:
        self.buf.flush()


@contextmanager
def _spawn_in_pty(env: dict[str, str]):
    """Run bin/ageha attached to a fresh controlling pty; yield (proc, master_fd) and clean up."""
    master_fd, slave_fd = pty.openpty()
    proc = None

    def attach_ctty():
        signal.signal(signal.SIGINT, signal.SIG_DFL)  # Ctrl-C must reach the chat even if the run ignores SIGINT
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    try:
        proc = subprocess.Popen(
            [str(AGEHA)], stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
            close_fds=True, env=env, preexec_fn=attach_ctty,
        )
        os.close(slave_fd)
        slave_fd = -1
        yield proc, master_fd
    finally:
        if slave_fd >= 0:
            os.close(slave_fd)
        os.close(master_fd)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def _drain_pty(master_fd: int, buf: bytearray, proc: subprocess.Popen, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if select.select([master_fd], [], [], 0.1)[0]:
            try:
                chunk = os.read(master_fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
        elif proc.poll() is not None:
            break


class ChatLogScreenTest(unittest.TestCase):
    """Message display, refresh, slash commands, EOF, and Ctrl-C without task pipeline setup."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"AGEHA_STATE_DIR": self.tmp.name})
        self._env.start()
        self.log = chatlog.ChatLog()
        # These tests send SIGINT: give it Python's usual handler even when the test run inherited it ignored
        # (a background job), as a person's terminal session has it.
        self._sigint = signal.signal(signal.SIGINT, signal.default_int_handler)

    def tearDown(self):
        signal.signal(signal.SIGINT, self._sigint)
        self._env.stop()
        self.tmp.cleanup()

    def test_start_shows_only_the_last_20_messages_and_never_repeats_them(self):
        for i in range(1, 26):
            author = "you" if i % 2 else "alpha"
            self.log.add_message(author, f"msg-{i}")
        out = io.StringIO()
        rc = chat.run(input_fn=_script("", "/quit"), out=out)
        self.assertEqual(rc, 0)
        lines = out.getvalue().splitlines()
        expected = [f"{'you' if i % 2 else 'alpha'}: msg-{i}" for i in range(6, 26)]
        self.assertEqual(lines, expected)

    def test_typed_lines_are_stored_as_you_and_slash_commands_are_never_stored(self):
        out = io.StringIO()
        with mock.patch.object(approval, "candidates", return_value=[]), \
                mock.patch.object(human, "human_terminal", return_value=True):
            rc = chat.run(
                input_fn=_script(
                    "hello there",
                    "/help",
                    "/tasks",
                    "/tasks extra",
                    "/unknown",
                    "/approve a b",
                    "/approve",
                    "/quit",
                ),
                out=out,
            )
        self.assertEqual(rc, 0)
        msgs = self.log.view().messages
        self.assertEqual([(m["author"], m["text"]) for m in msgs], [("you", "hello there")])
        text = out.getvalue()
        self.assertIn("you: hello there", text)
        self.assertIn("/help", text)
        self.assertIn("Usage: /tasks", text)
        self.assertIn("Unknown command", text)
        self.assertIn("Usage: /approve [ID]", text)
        self.assertIn("No changes are waiting for approval.", text)

    def test_external_message_between_prompts_is_shown_before_the_next_prompt(self):
        other = chatlog.ChatLog()
        out = io.StringIO()
        step = 0

        def scripted(_prompt):
            nonlocal step
            step += 1
            if step == 1:
                other.add_message("alpha", "from another window")
                return ""
            self.assertIn("alpha: from another window", out.getvalue())
            return "/quit"

        rc = chat.run(input_fn=scripted, out=out)
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().count("alpha: from another window"), 1)

    def test_whitespace_is_preserved_and_indented_slash_is_stored_as_message(self):
        out = io.StringIO()
        rc = chat.run(input_fn=_script("  indented  ", "  /help", "   ", "/quit"), out=out)
        self.assertEqual(rc, 0)
        msgs = self.log.view().messages
        self.assertEqual([(m["author"], m["text"]) for m in msgs], [("you", "  indented  "), ("you", "  /help")])
        self.assertNotIn("Commands:", out.getvalue())

    def test_refresh_chatlog_error_is_reported_and_chat_recovers(self):
        self.log.add_message("alpha", "hello")
        real_view = chatlog.ChatLog.view
        calls = 0

        def flaky_view(self_log):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise chatlog.ChatLogError("database is locked")
            return real_view(self_log)

        out = io.StringIO()
        with mock.patch.object(chatlog.ChatLog, "view", autospec=True, side_effect=flaky_view):
            rc = chat.run(input_fn=_script("", "/quit"), out=out)
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("Could not read messages: database is locked", text)
        self.assertIn("alpha: hello", text)

    def test_ctrl_c_during_send_or_tasks_never_escapes_with_traceback(self):
        out = io.StringIO()
        with mock.patch.object(chatlog.ChatLog, "add_message", side_effect=KeyboardInterrupt):
            rc = chat.run(input_fn=_script("hello"), out=out)
        self.assertEqual(rc, 130)
        self.assertNotIn("Traceback", out.getvalue())

        out2 = io.StringIO()
        with mock.patch.object(approval, "candidates", side_effect=KeyboardInterrupt):
            rc2 = chat.run(input_fn=_script("/tasks", "/quit"), out=out2)
        self.assertEqual(rc2, 0)
        self.assertNotIn("Traceback", out2.getvalue())

    def test_pty_ctrl_c_during_large_refresh_preserves_all_messages_and_restores_termios(self):
        for i in range(1, 21):
            self.log.add_message("alpha", f"batch-{i} " + ("x" * 1000) + f" END-{i}")
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDECODE", "AGEHA_REPORT", "AGEHA_IN_TAB", "AGEHA_CALLER_PID")
               and not k.startswith("LANGFUSE_")}
        env.update({"AGEHA_STATE_DIR": self.tmp.name, "AGEHA_SETTINGS_DIR": str(Path(self.tmp.name) / "no-settings"),
                    "AGEHA_LANG": "en"})
        buf = bytearray()
        with _spawn_in_pty(env) as (proc, master_fd):
            # Read only a small prefix so the rest is still queued in the pty buffer, then send real Ctrl-C.
            self.assertTrue(select.select([master_fd], [], [], 10.0)[0], "timed out waiting for initial refresh")
            buf.extend(os.read(master_fd, 256))
            os.write(master_fd, b"\x03")
            _drain_pty(master_fd, buf, proc)
            rc = proc.wait(timeout=5)
            after_lflag = termios.tcgetattr(master_fd)[3]

        output = buf.decode("utf-8", "replace")
        self.assertEqual(rc, 130, output)
        self.assertNotIn("Traceback", output)
        self.assertEqual(after_lflag & termios.NOFLSH, 0)
        for i in range(1, 21):
            self.assertIn(f"END-{i}", output)

    def test_eof_ends_with_0(self):
        self.assertEqual(chat.run(input_fn=_script(EOFError), out=io.StringIO()), 0)

    def test_ctrl_c_at_prompt_ends_with_130_and_no_traceback(self):
        out = io.StringIO()
        self.assertEqual(chat.run(input_fn=_script(KeyboardInterrupt), out=out), 130)
        self.assertNotIn("Traceback", out.getvalue())

    def test_sigint_during_refresh_waits_until_messages_are_printed_then_exits_130(self):
        for i in (1, 2, 3):
            self.log.add_message("alpha", f"batch-{i}")
        writer = _SigintWriter("alpha: batch-1")
        prompt_called = False

        def fail_prompt(_prompt):
            nonlocal prompt_called
            prompt_called = True
            return "/quit"

        rc = chat.run(input_fn=fail_prompt, out=writer)
        self.assertEqual(rc, 130)
        self.assertTrue(writer.fired)
        self.assertFalse(prompt_called)
        text = writer.buf.getvalue()
        for i in (1, 2, 3):
            self.assertIn(f"alpha: batch-{i}", text)
        self.assertNotIn("Traceback", text)

    def test_sigint_during_later_refresh_prints_all_new_messages_then_exits_130(self):
        other = chatlog.ChatLog()
        writer = _SigintWriter("alpha: late-1")
        prompts = 0

        def scripted(_prompt):
            nonlocal prompts
            prompts += 1
            if prompts == 1:
                for i in (1, 2, 3):
                    other.add_message("alpha", f"late-{i}")
                return ""
            self.fail("prompt should not be called after SIGINT during refresh")

        rc = chat.run(input_fn=scripted, out=writer)
        self.assertEqual(rc, 130)
        self.assertTrue(writer.fired)
        self.assertEqual(prompts, 1)
        text = writer.buf.getvalue()
        for i in (1, 2, 3):
            self.assertEqual(text.count(f"alpha: late-{i}"), 1)


class ChatApproveTest(AgehaFixture):
    """In-chat /tasks and /approve against real pipeline state."""

    def setUp(self):
        super().setUp()
        self.chat_state = self.state / "chat-state"
        self.chat_state.mkdir(parents=True, exist_ok=True)
        self._chat_env = mock.patch.dict(os.environ, {"AGEHA_STATE_DIR": str(self.chat_state)})
        self._chat_env.start()

    def tearDown(self):
        self._chat_env.stop()
        super().tearDown()

    def test_tasks_lists_waiting_tasks_and_rejects_arguments(self):
        tid = self.waiting_task()
        out = io.StringIO()
        rc = chat.run(input_fn=_script("/tasks", "/tasks foo", "/quit"), out=out)
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn(tid, text)
        self.assertIn("waiting for approval", text)
        self.assertIn("Usage: /tasks", text)
        self.assertEqual(chatlog.ChatLog().view().messages, ())

    def test_approve_id_yes_records_via_chat_and_suppresses_json_report(self):
        tid = self.waiting_task()
        out = io.StringIO()
        with mock.patch.object(human, "human_terminal", return_value=True):
            rc = chat.run(input_fn=_script(f"/approve {tid}", "y", "/quit"), out=out)
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("Merged.", text)
        self.assertNotIn('"merge_commit"', text)
        self.assertNotIn('"final_patch"', text)
        self.assertEqual(self.store.load(tid).status.value, "merged")
        approved = [e for e in events.for_task(tid) if e.type == "approved"]
        self.assertEqual([e.payload.get("via") for e in approved], ["chat"])
        self.assertEqual(chatlog.ChatLog().view().messages, ())

    def test_approve_unknown_id_asks_nothing_even_when_other_tasks_wait(self):
        self.waiting_task()
        prompts = []

        def scripted(prompt):
            prompts.append(prompt)
            return "/approve NOSUCH" if len(prompts) == 1 else "/quit"

        out = io.StringIO()
        with mock.patch.object(human, "human_terminal", return_value=True):
            rc = chat.run(input_fn=scripted, out=out)
        self.assertEqual(rc, 0)
        self.assertEqual(prompts, [chat.PROMPT, chat.PROMPT])
        self.assertIn("No task NOSUCH", out.getvalue())

    def test_discarded_first_task_prints_one_error_line_and_continues_to_second(self):
        tid1 = self.waiting_task()
        n = self.calls("implement") + 1
        self.script(f"implement-{n}.sh", "echo 'y = 2' > other2.py\n")
        rc_run, r2 = self.run_task()
        self.assertEqual((rc_run, r2["status"]), (3, "needs_human"), r2)
        tid2 = r2["task"]

        from ageha import cli
        prompts = []

        def scripted(prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                return "/approve"
            if len(prompts) == 2:
                # another process discards the first task while its approval question is open
                with mock.patch("sys.stdout", io.StringIO()):
                    cli.cmd_discard(tid1)
                return "y"
            if len(prompts) == 3:
                return "y"
            return "/quit"

        out = io.StringIO()
        with mock.patch.object(human, "human_terminal", return_value=True):
            rc = chat.run(input_fn=scripted, out=out)
        self.assertEqual(rc, 0)
        self.assertEqual(len(prompts), 4)
        self.assertIn("[y/N/q]", prompts[1])
        self.assertIn("[y/N/q]", prompts[2])
        self.assertEqual(prompts[3], chat.PROMPT)
        text = out.getvalue()
        error_lines = [line for line in text.splitlines() if f"Cannot approve {tid1}:" in line]
        self.assertEqual(len(error_lines), 1, text)
        self.assertIn("discarded", error_lines[0])
        self.assertEqual(self.store.load(tid2).status.value, "merged")

    def test_ctrl_d_and_ctrl_c_at_question_cancel_without_approving_and_return_to_prompt(self):
        tid1 = self.waiting_task()
        tid2 = self.waiting_task()
        for exc in (EOFError, KeyboardInterrupt):
            with self.subTest(exc=exc.__name__):
                prompts: list[str] = []
                out = io.StringIO()
                with mock.patch.object(human, "human_terminal", return_value=True):
                    rc = chat.run(input_fn=_script("/approve", exc, "/quit", prompts=prompts), out=out)
                self.assertEqual(rc, 0)
                self.assertEqual(len(prompts), 3)  # chat prompt, task 1 question, back to chat prompt
                self.assertEqual(prompts[2], chat.PROMPT)
                self.assertIn("Approval cancelled.", out.getvalue())
                self.assertEqual([e for e in events.for_task(tid1) if e.type == "approved"], [])
                self.assertEqual([e for e in events.for_task(tid2) if e.type == "approved"], [])

    def test_q_at_question_ends_only_the_approve_command(self):
        self.waiting_task()
        self.waiting_task()
        prompts: list[str] = []
        out = io.StringIO()
        with mock.patch.object(human, "human_terminal", return_value=True):
            rc = chat.run(input_fn=_script("/approve", "q", "/quit", prompts=prompts), out=out)
        self.assertEqual(rc, 0)
        self.assertEqual(len(prompts), 3)
        self.assertEqual(prompts[2], chat.PROMPT)
        self.assertIn("Quitting.", out.getvalue())

    def test_unexpected_exception_prints_one_failure_line_and_continues_to_second_task(self):
        tid1 = self.waiting_task()
        tid2 = self.waiting_task()
        real_approve = approval.approve

        def flaky(task_id, via, report=True):
            if task_id == tid1:
                raise RuntimeError("fetch failed\nwith details")
            return real_approve(task_id, via, report=report)

        prompts: list[str] = []
        out = io.StringIO()
        with mock.patch.object(human, "human_terminal", return_value=True), \
                mock.patch.object(approval, "approve", side_effect=flaky):
            rc = chat.run(input_fn=_script("/approve", "y", "n", "/quit", prompts=prompts), out=out)
        self.assertEqual(rc, 0)
        self.assertEqual(len(prompts), 4)
        self.assertEqual(prompts[3], chat.PROMPT)
        expected = f"Approval of {tid1} failed: RuntimeError: fetch failed with details (see `ageha status {tid1}`)"
        self.assertIn(expected, out.getvalue().splitlines())
        self.assertIn("Not approved (left as is).", out.getvalue())
        self.assertEqual(self.store.load(tid2).status.value, "needs_human")

    def test_ctrl_c_during_approval_ends_command_and_returns_to_prompt(self):
        self.waiting_task()
        self.waiting_task()
        prompts: list[str] = []
        out = io.StringIO()
        with mock.patch.object(human, "human_terminal", return_value=True), \
                mock.patch.object(approval, "approve", side_effect=KeyboardInterrupt):
            rc = chat.run(input_fn=_script("/approve", "y", "/quit", prompts=prompts), out=out)
        self.assertEqual(rc, 0)
        self.assertEqual(len(prompts), 3)
        self.assertEqual(prompts[2], chat.PROMPT)
        self.assertIn("Approval interrupted.", out.getvalue())

    def test_ctrl_c_during_approve_candidates_or_summary_cancels_and_returns_to_prompt(self):
        self.waiting_task()
        for target, attr in ((approval, "candidates"), (views, "approval_summary")):
            with self.subTest(point=attr):
                prompts: list[str] = []
                out = io.StringIO()
                with mock.patch.object(human, "human_terminal", return_value=True), \
                        mock.patch.object(target, attr, side_effect=KeyboardInterrupt):
                    rc = chat.run(input_fn=_script("/approve", "/quit", prompts=prompts), out=out)
                self.assertEqual(rc, 0)
                self.assertEqual(prompts, [chat.PROMPT, chat.PROMPT])
                self.assertIn("Approval cancelled.", out.getvalue())
                self.assertNotIn("Traceback", out.getvalue())

    def test_late_not_human_from_merge_entry_point_refuses_and_ends_command(self):
        tid1 = self.waiting_task()
        self.waiting_task()
        prompts: list[str] = []
        out = io.StringIO()
        with mock.patch.object(human, "human_terminal", side_effect=[True, False]):
            rc = chat.run(input_fn=_script("/approve", "y", "/quit", prompts=prompts), out=out)
        self.assertEqual(rc, 0)
        self.assertEqual(len(prompts), 3)  # chat prompt, task 1 question, back to chat prompt
        self.assertEqual(prompts[2], chat.PROMPT)
        self.assertIn(approval.REFUSAL, out.getvalue())
        self.assertEqual([e for e in events.for_task(tid1) if e.type == "approved"], [])

    def test_not_human_refuses_immediately_without_summary_or_consuming_input(self):
        tid = self.waiting_task()
        prompts: list[str] = []
        out = io.StringIO()
        with mock.patch.object(human, "human_terminal", return_value=False):
            rc = chat.run(input_fn=_script("/approve", "/quit", prompts=prompts), out=out)
        self.assertEqual(rc, 0)
        self.assertEqual(prompts, [chat.PROMPT, chat.PROMPT])
        text = out.getvalue()
        self.assertIn(approval.REFUSAL, text)
        self.assertNotIn(f"ID: {tid}", text)
        self.assertNotIn("Why a person must approve", text)

    def test_escalated_task_uses_escalated_question_wording(self):
        for n in (1, 2, 3):
            self.script(f"implement-{n}.sh", f"echo '# try {n}' >> calc.py\n")
            self.script(f"review-{n}.json", json.dumps(fail_review(1)))
        _, r = self.run_task()
        self.assertEqual(r["status"], "escalated", r)
        prompts: list[str] = []
        out = io.StringIO()
        with mock.patch.object(human, "human_terminal", return_value=True):
            rc = chat.run(input_fn=_script("/approve", "n", "/quit", prompts=prompts), out=out)
        self.assertEqual(rc, 0)
        self.assertIn("stopped without passing review", prompts[1])
        self.assertIn(f"ageha resume {r['task']}", prompts[1])

    def test_messages_added_during_approve_appear_once_before_next_chat_prompt_not_before_questions(self):
        self.waiting_task()
        self.waiting_task()
        other = chatlog.ChatLog()
        out = io.StringIO()
        prompts = []

        def scripted(prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                return "/approve"
            if len(prompts) == 2:
                other.add_message("alpha", "arrived-before-q2")
                return "n"
            if len(prompts) == 3:
                # must NOT have been refreshed before the second approval question
                self.assertNotIn("alpha: arrived-before-q2", out.getvalue())
                other.add_message("alpha", "arrived-before-chat")
                return "n"
            # right before the next chat prompt: both must now be printed once
            self.assertEqual(out.getvalue().count("alpha: arrived-before-q2"), 1)
            self.assertEqual(out.getvalue().count("alpha: arrived-before-chat"), 1)
            return "/quit"

        with mock.patch.object(human, "human_terminal", return_value=True):
            rc = chat.run(input_fn=scripted, out=out)
        self.assertEqual(rc, 0)
        self.assertEqual(len(prompts), 4)
        self.assertEqual(out.getvalue().count("alpha: arrived-before-q2"), 1)
        self.assertEqual(out.getvalue().count("alpha: arrived-before-chat"), 1)

    def test_real_pty_approve_records_via_chat_without_patching_human_check_and_hides_json_report(self):
        tid = self.waiting_task()
        env = dict(self.env)
        env.pop("CLAUDECODE", None)
        env.update({"AGEHA_STATE_DIR": str(self.chat_state), "AGEHA_SETTINGS_DIR": str(self.state / "no-settings"),
                    "AGENTTRACE_ENV_FILE": str(self.state / "no-langfuse.env"),
                    "LANGFUSE_HOST": "", "LANGFUSE_PUBLIC_KEY": "", "LANGFUSE_SECRET_KEY": ""})
        buf = bytearray()

        def read_until(master_fd: int, needle: bytes, start: int = 0, timeout: float = 20.0) -> None:
            deadline = time.monotonic() + timeout
            while needle not in buf[start:]:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.fail(f"timed out waiting for {needle!r}; got:\n{buf.decode('utf-8', 'replace')}")
                if not select.select([master_fd], [], [], min(0.2, remaining))[0]:
                    continue
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)

        with _spawn_in_pty(env) as (proc, master_fd):
            read_until(master_fd, b"> ")
            os.write(master_fd, f"/approve {tid}\n".encode())
            read_until(master_fd, b"[y/N/q]")
            os.write(master_fd, b"y\n")
            read_until(master_fd, b"Merged.")
            read_until(master_fd, b"> ", start=buf.index(b"Merged."))
            os.write(master_fd, b"/quit\n")
            rc = proc.wait(timeout=15)
            _drain_pty(master_fd, buf, proc, timeout=1.0)

        output = buf.decode("utf-8", "replace")
        self.assertEqual(rc, 0, output)
        self.assertIn("Merged.", output)
        self.assertNotIn('"merge_commit"', output)
        self.assertNotIn('"final_patch"', output)
        self.assertNotIn('"record":', output)
        self.assertEqual(self.store.load(tid).status.value, "merged")
        approved = [e for e in events.for_task(tid) if e.type == "approved"]
        self.assertEqual([e.payload.get("via") for e in approved], ["chat"])


class ChatDoingTest(StateFixture):
    """/doing: each running task with each working model's latest action, read live; never stored (chat/S7)."""

    def _chat(self, *lines: str) -> str:
        out = io.StringIO()
        self.assertEqual(chat.run(input_fn=_script(*lines, "/quit"), out=out), 0)
        return out.getvalue()

    def _stream(self, t, name: str, who: str, *said: tuple[float, int, str]) -> None:
        def line(text):
            return json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
        (t.dir / "logs" / f"{name}.stream").write_text(
            f"#who\t{who}\n" + "".join(f"{ts:.3f}\t{seq}\t{line(text)}\n" for ts, seq, text in said))

    def test_help_usage_and_no_running_task(self):
        out = self._chat("/help", "/doing x", "/doing")
        self.assertIn("  /doing         show what each running task's models are doing", out)
        self.assertIn("Usage: /doing", out)
        self.assertIn("No tasks are running.", out)

    def test_each_running_task_lists_each_models_latest_action_and_nothing_is_stored(self):
        log = chatlog.ChatLog()
        log.add_message("you", "before")
        t = self.running_task("d1", title="First")
        now = time.time()
        self._stream(t, "implement", "impl", (now, 1, "editing"), (now + 3, 4, "impl latest"))
        self._stream(t, "review", "rev", (now + 1, 2, "reviewing"), (now + 2, 3, "rev latest"))
        idle = self.running_task("d2", title="Second")
        idle.created = t.created + 1
        idle.save()
        out = self._chat("/doing")
        self.assertIn("d1  First\n  rev: 💬 rev latest\n  impl: 💬 impl latest\nd2  Second\n  No activity yet.\n", out)
        self.assertNotIn("editing", out)
        self.assertEqual([m["text"] for m in log.view().messages], ["before"])

    def test_a_read_error_is_reported_and_the_chat_goes_on(self):
        self.running_task("d3")
        with mock.patch.object(fleet, "task_actions", side_effect=OSError("boom")):
            out = self._chat("/doing", "/help")
        self.assertIn("Could not read activity: boom", out)
        self.assertIn("/doing", out.split("Could not read activity")[1])


if __name__ == "__main__":
    unittest.main()
