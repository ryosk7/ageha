"""Minimal chat screen over the chat log (ageha/chat.py) and in-chat /approve."""

import fcntl
import hashlib
import io
import json
import os
import pty
import select
import shutil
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
from test_chief import ChiefFixture, VALID_SPEC, _init_repo  # noqa: E402
from test_task import fail_review  # noqa: E402
from ageha import approval, chat, chatlog, chief, views  # noqa: E402
from agentkit import events, human, runtimes, settings, store  # noqa: E402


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
        self._env = mock.patch.dict(os.environ, {
            "AGEHA_STATE_DIR": self.tmp.name,
            "AGEHA_SETTINGS_DIR": str(Path(self.tmp.name) / "no-settings"),
            "AGEHA_MODELS_OVERLAY": str(Path(self.tmp.name) / "no-overlay.json"),
        })
        self._env.start()
        self._store_root, store.ROOT = store.ROOT, Path(self.tmp.name) / "agentkit"  # never the real task state
        self.log = chatlog.ChatLog()

    def tearDown(self):
        store.ROOT = self._store_root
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
        self.assertTrue(lines[0].startswith("chief is not available: "), lines[0])
        self.assertEqual(lines[1:], expected)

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
                    "AGEHA_MODELS_OVERLAY": str(Path(self.tmp.name) / "no-overlay.json"),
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

    def test_sigint_during_refresh_works_when_sigint_was_ignored_and_restores_handler(self):
        for i in (1, 2, 3):
            self.log.add_message("alpha", f"ign-{i}")
        writer = _SigintWriter("alpha: ign-1")
        prev = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            rc = chat.run(input_fn=_script("/quit"), out=writer)
            self.assertEqual(rc, 130)
            self.assertEqual(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGINT, prev)
        self.assertTrue(writer.fired)
        for i in (1, 2, 3):
            self.assertIn(f"alpha: ign-{i}", writer.buf.getvalue())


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


class ChatChiefAndRunTest(ChiefFixture):
    """In-chat chief replies, errors, cancellation, start banner, context setting, and /run hand-off."""

    def setUp(self):
        super().setUp()
        self._store_root, store.ROOT = store.ROOT, self.base / "agentkit"  # never the real task state
        self.repo_a = self.repo
        self.repo_b = _init_repo(self.base / "repo-b")

    def tearDown(self):
        store.ROOT = self._store_root
        super().tearDown()

    def _draft_turn(self, start_dir: Path, spec_text: str = VALID_SPEC) -> str:
        n = self._calls() + 1
        self._script_chief(n, {"reply": "Spec ready.", "spec": spec_text})
        mid = self.log.add_message("you", "draft it")
        tid = chief.answer(self.log, mid, start_dir)
        self.assertIsNotNone(tid)
        return tid

    def _run_cmd(self, line: str, start_dir: Path | None = None, popen_side_effect=None):
        out = io.StringIO()
        kwargs = {"side_effect": popen_side_effect} if popen_side_effect is not None else {}
        with mock.patch.object(chat, "_spawn_run", **kwargs) as spawn:
            rc = chat.run(input_fn=_script(line, "/quit"), out=out, start_dir=start_dir or self.repo_a)
        return rc, out.getvalue(), spawn

    def test_message_shows_thinking_and_reply_once_and_start_line_egress_wording(self):
        self._script_chief(1, {"reply": "Chief here.", "spec": None})
        out = io.StringIO()
        rc = chat.run(input_fn=_script("hello", "/help", "/quit"), out=out, start_dir=self.repo_a)
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("chief: local_chief (on this machine)", text)
        self.assertIn("chief is thinking...", text)
        self.assertEqual(text.count("chief: Chief here."), 1)
        self.assertIn("/run", text)

        self._write_overlay({"roles": {"chief": "cloud_chief"}})
        out2 = io.StringIO()
        chat.run(input_fn=_script("/quit"), out=out2, start_dir=self.repo_a)
        self.assertIn("chief: cloud_chief (off this machine", out2.getvalue())

    def test_failed_interrupted_and_cancelled_turns(self):
        # Pre-create a running turn owned by a dead process -> shown as interrupted once
        dead_mid = self.log.add_message("you", "old")
        dead_tid = self.log.claim_turn("chief", dead_mid)
        with mock.patch.object(chatlog, "_process_is_gone", return_value=True):
            out = io.StringIO()
            chat.run(input_fn=_script("", "/quit"), out=out, start_dir=self.repo_a)
        self.assertEqual(out.getvalue().count("chief's answer was interrupted."), 1)
        self.log.end_turn(dead_tid, "cancelled")

        # Failed turn shown once
        out_fail = io.StringIO()
        with mock.patch.object(runtimes, "call", side_effect=runtimes.AgentError("oops", "unavailable")):
            chat.run(input_fn=_script("hi", "", "/quit"), out=out_fail, start_dir=self.repo_a)
        self.assertEqual(out_fail.getvalue().count("chief could not answer: unavailable: oops"), 1)

        # Ctrl-C during answer cancels turn and returns to prompt
        out_cancel = io.StringIO()
        with mock.patch.object(runtimes, "call", side_effect=KeyboardInterrupt):
            rc = chat.run(input_fn=_script("wait", "/quit"), out=out_cancel, start_dir=self.repo_a)
        self.assertEqual(rc, 0)
        self.assertIn("chief's answer was cancelled.", out_cancel.getvalue())
        self.assertTrue(any(t["state"] == "cancelled" for t in self.log.view().turns.values()))

    def test_context_messages_setting_and_invalid_settings_fallback(self):
        for i in range(1, 36):
            self.log.add_message("you", f"old-{i}")
        settings.set_user({"chief_context_messages": 5})
        with mock.patch.object(runtimes, "RESUMES", frozenset()):
            out = io.StringIO()
            chat.run(input_fn=_script("now", "/quit"), out=out, start_dir=self.repo_a)
        p1 = (self.fake / "prompt-chief-1.txt").read_text()
        self.assertNotIn("old-31", p1)
        self.assertIn("old-32", p1)
        self.assertIn("you: now", p1)

        settings.user_file().write_text(json.dumps({"chief_context_messages": "abc"}))
        with mock.patch.object(runtimes, "RESUMES", frozenset()):
            out2 = io.StringIO()
            chat.run(input_fn=_script("again", "/quit"), out=out2, start_dir=self.repo_a)
        self.assertEqual(out2.getvalue().count("chief_context_messages is not valid"), 1)
        self.assertIn("using 30", out2.getvalue())
        p2 = (self.fake / "prompt-chief-2.txt").read_text()
        self.assertNotIn("old-8\n", p2)
        self.assertIn("old-9", p2)  # 30 messages ending at "again"

    def test_two_windows_do_not_resume_other_messages_session(self):
        msg_a = self.log.add_message("you", "message A")
        msg_b = self.log.add_message("you", "message B")
        chief.answer(self.log, msg_b, self.repo_a)
        chief.answer(self.log, msg_a, self.repo_a)
        argv_a = json.loads((self.fake / "argv-chief-2.json").read_text())
        self.assertNotIn("--resume", argv_a)
        self.assertIn("you: message A", (self.fake / "prompt-chief-2.txt").read_text())

    def test_run_valid_usage_unknown_and_repository_binding(self):
        # File alone without matching done turn is refused
        (self.state / "chief-specs").mkdir(parents=True, exist_ok=True)
        (self.state / "chief-specs" / "unknown.md").write_text(VALID_SPEC, encoding="utf-8")
        _, txt, popen = self._run_cmd("/run unknown")
        self.assertFalse(popen.called)
        self.assertIn("Unknown turn unknown", txt)

        _, txt_u, popen_u = self._run_cmd("/run")
        self.assertFalse(popen_u.called)
        self.assertIn("Usage: /run ID", txt_u)

        _, txt_n, popen_n = self._run_cmd("/run NOSUCH")
        self.assertFalse(popen_n.called)
        self.assertIn("NOSUCH", txt_n)
        self.assertEqual(self.log.view().messages, ())

        # Valid /run from same repo, then from different repo B
        tid = self._draft_turn(self.repo_a)
        _, txt_ok, popen_ok = self._run_cmd(f"/run {tid}", start_dir=self.repo_a)
        self.assertTrue(popen_ok.called)
        cmd = popen_ok.call_args.args[0]
        self.assertEqual(Path(cmd[0]).name, "ageha")
        self.assertEqual(cmd[1], "run")
        run_file = Path(cmd[2])
        self.assertEqual(run_file.parent, self.state / "chief-runs")
        self.assertNotEqual(run_file, self.state / "chief-specs" / f"{tid}.md")
        self.assertEqual(run_file.stat().st_mode & 0o777, 0o400)
        self.assertEqual(run_file.read_bytes(), (self.state / "chief-specs" / f"{tid}.md").read_bytes())
        self.assertEqual(cmd[3:], ["-C", str(self.repo_a)])
        self.assertEqual(popen_ok.call_args.args[1], self.state / "chief-specs" / f"{tid}.log")
        self.assertIn(f"Started: ageha run {run_file} -C {self.repo_a}", txt_ok)
        self.assertNotIn("Note: chief drafted this spec", txt_ok)

        _, txt_b, popen_b = self._run_cmd(f"/run {tid}", start_dir=self.repo_b)
        self.assertTrue(popen_b.called)
        self.assertEqual(popen_b.call_args.args[0][3:], ["-C", str(self.repo_a)])
        self.assertIn(f"Note: chief drafted this spec in {self.repo_a}, not in this window's repository.", txt_b)

        # Drafted outside any git repository
        outside = self.base / "outside"
        outside.mkdir()
        tid_out = self._draft_turn(outside)
        _, txt_out, popen_out = self._run_cmd(f"/run {tid_out}", start_dir=self.repo_a)
        self.assertFalse(popen_out.called)
        self.assertIn("this spec was drafted outside a git repository", txt_out)

    def test_run_rejects_tampered_spec_provenance_repo_and_handles_swap_after_check(self):
        alt_spec = "---\ntitle: Different\nallowed_paths:\n  - other.py\n---\n\n## Goal\nOther.\n"
        tid = self._draft_turn(self.repo_a)
        spec_path = self.state / "chief-specs" / f"{tid}.md"
        prov_path = self.state / "chief-turns" / f"{tid}.json"
        orig_bytes = spec_path.read_bytes()
        orig_prov = prov_path.read_text(encoding="utf-8")

        # 1. Swapped repository in provenance alone (to repo_b, then to null)
        for bad_repo in (str(self.repo_b), None):
            d = json.loads(orig_prov)
            d["repo"] = bad_repo
            chief.atomic_write_bytes(prov_path, json.dumps(d).encode("utf-8"))
            _, txt, popen = self._run_cmd(f"/run {tid}")
            self.assertFalse(popen.called)
            self.assertIn(f"the provenance of turn {tid} changed after chief saved it", txt)
        chief.atomic_write_bytes(prov_path, orig_prov.encode("utf-8"))

        # 2. Spec overwritten with no front matter, then with another valid spec
        for bad_content in ("plain text no front matter", alt_spec):
            spec_path.write_text(bad_content, encoding="utf-8")
            _, txt, popen = self._run_cmd(f"/run {tid}")
            self.assertFalse(popen.called)
            self.assertIn("the spec file changed after chief saved it", txt)

        # 3. Both spec AND provenance spec_sha256 rewritten to match new valid spec
        d = json.loads(orig_prov)
        d["spec_sha256"] = hashlib.sha256(alt_spec.encode("utf-8")).hexdigest()
        chief.atomic_write_bytes(prov_path, json.dumps(d).encode("utf-8"))
        _, txt, popen = self._run_cmd(f"/run {tid}")
        self.assertFalse(popen.called)
        self.assertIn("the spec file changed after chief saved it", txt)

        # 4. Provenance spec_sha256 alone changed (spec file restored)
        spec_path.write_bytes(orig_bytes)
        _, txt, popen = self._run_cmd(f"/run {tid}")
        self.assertFalse(popen.called)
        self.assertIn("the spec file changed after chief saved it", txt)
        chief.atomic_write_bytes(prov_path, orig_prov.encode("utf-8"))

        # 5. Swap after check: Popen overwrites chief-specs/ID.md first; RUNFILE still holds original bytes
        recorded: list[list[str]] = []

        def swap_and_record(cmd, log_path):
            spec_path.write_text(alt_spec, encoding="utf-8")
            recorded.append(list(cmd))
            return mock.MagicMock()

        _, _, popen = self._run_cmd(f"/run {tid}", popen_side_effect=swap_and_record)
        self.assertEqual(len(recorded), 1)
        run_file = Path(recorded[0][2])
        self.assertEqual(run_file.read_bytes(), orig_bytes)
        self.assertEqual(hashlib.sha256(run_file.read_bytes()).hexdigest(),
                         hashlib.sha256(orig_bytes).hexdigest())

    def test_run_rejects_turn_with_no_saved_spec_and_moved_repo_root(self):
        # Done turn whose spec was invalid, then forged spec file & matching provenance written
        tid_bad = self._draft_turn(self.repo_a, spec_text="no front matter")
        (self.state / "chief-specs").mkdir(parents=True, exist_ok=True)
        (self.state / "chief-specs" / f"{tid_bad}.md").write_text(VALID_SPEC, encoding="utf-8")
        prov_path = self.state / "chief-turns" / f"{tid_bad}.json"
        d = json.loads(prov_path.read_text(encoding="utf-8"))
        d["spec_sha256"] = hashlib.sha256(VALID_SPEC.encode("utf-8")).hexdigest()
        d["repo"] = str(self.repo_a)
        chief.atomic_write_bytes(prov_path, json.dumps(d).encode("utf-8"))
        _, txt, popen = self._run_cmd(f"/run {tid_bad}")
        self.assertFalse(popen.called)
        self.assertIn(f"turn {tid_bad} saved no spec", txt)

        # Moved repository root: nested repo A inside enclosing repo B, then A/.git moved away
        enclosing = _init_repo(self.base / "enclosing")
        nested = _init_repo(enclosing / "nested")
        tid_n = self._draft_turn(nested)
        (nested / ".git").rename(self.base / "moved-git")
        _, txt_m, popen_m = self._run_cmd(f"/run {tid_n}", start_dir=nested)
        self.assertFalse(popen_m.called)
        self.assertIn("is gone or is no longer the top level of a git repository", txt_m)

    def test_missing_chief_folder_leaves_messages_unanswered(self):
        shutil.rmtree(self.settings_dir / "bots")
        out = io.StringIO()
        rc = chat.run(input_fn=_script("hello", "/quit"), out=out, start_dir=self.repo_a)
        self.assertEqual(rc, 0)
        self.assertIn("chief is not available:", out.getvalue())
        self.assertEqual([(m["author"], m["text"]) for m in self.log.view().messages], [("you", "hello")])
        self.assertEqual(self.log.view().turns, {})


if __name__ == "__main__":
    unittest.main()
