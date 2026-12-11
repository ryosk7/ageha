"""Minimal line-based chat screen over the shared chat log (roadmap chat/S2).

Reads and writes messages in `ageha/chatlog.py`, handles slash commands (`/help`, `/tasks`, `/approve`,
`/quit`) itself without ever storing them in the log, and shares the `/approve` loop with `ageha approve`.
"""

from __future__ import annotations

import io
import signal
import sys
import termios

from agentkit import store
from agentkit.text import say

from . import approval, chatlog, fleet, views

INITIAL_LIMIT = 20
PROMPT = "> "

HELP_TEXT = (
    "Commands:\n"
    "  /help          show this help\n"
    "  /tasks         list tasks waiting for approval\n"
    "  /doing         show what each running task's models are doing\n"
    "  /approve [ID]  review and approve waiting changes\n"
    "  /quit          exit the chat"
)


def _enable_noflsh(stream) -> tuple[int | None, list | None]:
    """Set termios NOFLSH on a tty output stream so Ctrl-C does not discard queued messages."""
    try:
        fd = stream.fileno()
        orig = termios.tcgetattr(fd)
    except (AttributeError, io.UnsupportedOperation, ValueError, OSError, termios.error):
        return None, None
    if orig[3] & termios.NOFLSH:
        return None, None
    updated = list(orig)
    updated[3] |= termios.NOFLSH
    try:
        termios.tcsetattr(fd, termios.TCSANOW, updated)
    except (OSError, termios.error):
        return None, None
    return fd, orig


def _restore_termios(fd: int | None, orig: list | None) -> None:
    if fd is None or orig is None:
        return
    try:
        termios.tcsetattr(fd, termios.TCSANOW, orig)
    except (OSError, termios.error):
        pass


def _flush_input(fd: int | None) -> None:
    """Clear unread input on Ctrl-C without flushing the output queue."""
    if fd is None:
        return
    try:
        termios.tcflush(fd, termios.TCIFLUSH)
    except (OSError, termios.error):
        pass


def _handle_command(cmd: str, args: list[str], *, input_fn, stream, tty_fd: int | None = None) -> None:
    if cmd == "/help":
        print(say(HELP_TEXT), file=stream, flush=True)
        return
    if cmd == "/tasks":
        if args:
            print(say("Usage: /tasks"), file=stream, flush=True)
            return
        try:
            items = approval.candidates()
        except KeyboardInterrupt:
            _flush_input(tty_fd)
            print(say("Cancelled."), file=stream, flush=True)
            return
        except Exception as exc:
            print(say("Could not list tasks: {error}", error=exc), file=stream, flush=True)
            return
        if not items:
            print(say("No changes are waiting for approval."), file=stream, flush=True)
            return
        for t in items:
            print(f"{t.id}  {views.status_label(t)}  {t.title}", file=stream, flush=True)
        return
    if cmd == "/doing":
        if args:
            print(say("Usage: /doing"), file=stream, flush=True)
            return
        try:
            running = [t for t in sorted(store.all_tasks(), key=lambda t: t.created)
                       if t.status.value == "running" and store.pid_alive(t.pid)]
            rows = [(t, fleet.task_actions(t)) for t in running]
        except KeyboardInterrupt:
            _flush_input(tty_fd)
            print(say("Cancelled."), file=stream, flush=True)
            return
        except Exception as exc:
            print(say("Could not read activity: {error}", error=exc), file=stream, flush=True)
            return
        if not rows:
            print(say("No tasks are running."), file=stream, flush=True)
            return
        for t, acts in rows:
            print(f"{t.id}  {t.title}", file=stream, flush=True)
            if not acts:
                print("  " + say("No activity yet."), file=stream, flush=True)
                continue
            latest = {}
            for a in acts:
                latest[a.who] = a
            for a in sorted(latest.values(), key=lambda a: (a.ts, a.seq)):
                print(f"  {a.who}: {a.text}", file=stream, flush=True)
        return
    if cmd == "/approve":
        if len(args) > 1:
            print(say("Usage: /approve [ID]"), file=stream, flush=True)
            return
        try:
            rc = approval.review(args[0] if args else None, via="chat", ask=input_fn, out=stream, err=stream,
                                 report=False, catch_errors=True)
        except KeyboardInterrupt:
            _flush_input(tty_fd)
            print(say("Approval cancelled."), file=stream, flush=True)
            return
        except Exception as exc:
            print(say("Approval error: {kind}: {message}", kind=type(exc).__name__, message=exc),
                  file=stream, flush=True)
            return
        if rc == 130:
            _flush_input(tty_fd)
        return
    print(say("Unknown command: {cmd}. Type /help for the list of commands.", cmd=cmd), file=stream, flush=True)


def run(conversation: str = "main", input_fn=input, out=None) -> int:
    """Run the line-based chat on `conversation`. Returns 0 on EOF or `/quit`, 130 on Ctrl-C."""
    stream = sys.stdout if out is None else out
    log = chatlog.ChatLog(conversation)
    seen = 0

    def refresh(*, initial: bool = False) -> bool:
        nonlocal seen
        # Hold SIGINT until messages have been printed and `seen` has advanced, so a message is never
        # skipped and never printed twice; any pending SIGINT fires as soon as the mask is restored.
        prev = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
        try:
            try:
                msgs = log.view().messages
            except chatlog.ChatLogError as exc:
                print(say("Could not read messages: {error}", error=exc), file=stream, flush=True)
                return False
            batch = msgs[-INITIAL_LIMIT:] if initial else msgs[seen:]
            for m in batch:
                print(f"{m['author']}: {m['text']}", file=stream, flush=True)
            seen = len(msgs)
            return True
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, prev)

    tty_fd, orig_termios = _enable_noflsh(stream)

    def ask(prompt: str) -> str:
        try:
            return input_fn(prompt)
        except KeyboardInterrupt:
            _flush_input(tty_fd)
            raise

    first = True
    try:
        while True:
            try:
                if refresh(initial=first):
                    first = False
                raw = ask(PROMPT)
            except EOFError:
                return 0
            except KeyboardInterrupt:
                _flush_input(tty_fd)
                return 130
            if not raw.strip():
                continue
            if raw.startswith("/"):
                parts = raw.split()
                cmd, args = parts[0], parts[1:]
                if cmd == "/quit":
                    return 0
                _handle_command(cmd, args, input_fn=ask, stream=stream, tty_fd=tty_fd)
                continue
            try:
                log.add_message("you", raw)
            except KeyboardInterrupt:
                _flush_input(tty_fd)
                return 130
            except chatlog.ChatLogError as exc:
                print(say("Could not send message: {error}", error=exc), file=stream, flush=True)
    finally:
        _restore_termios(tty_fd, orig_termios)
