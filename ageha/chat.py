"""Minimal line-based chat screen over the shared chat log (roadmap chat/S2).

Reads and writes messages in `ageha/chatlog.py`, handles slash commands (`/help`, `/tasks`, `/team`, `/doing`, `/approve`,
`/quit`) itself without ever storing them in the log, and shares the `/approve` loop with `ageha approve`.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import secrets
import signal
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

from agentkit import autorevert, spec, store
from agentkit.text import say

from . import approval, chatlog, chief, fleet, team, views

ROOT = Path(__file__).resolve().parent.parent
AGEHA_BIN = ROOT / "bin" / "ageha"

INITIAL_LIMIT = 20
PROMPT = "> "

HELP_TEXT = (
    "Commands:\n"
    "  /help          show this help\n"
    "  /tasks         list tasks waiting for approval\n"
    "  /team          every agent's state (working, waiting, owes, resting, idle)\n"
    "  /doing         show what each running task's models are doing\n"
    "  /approve [ID]  review and approve waiting changes\n"
    "  /run ID        start the pipeline on a spec chief saved\n"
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


def _spawn_run(cmd: list[str], log_path: Path) -> subprocess.Popen:
    """Start `ageha run ...` as a detached background process logging to `log_path`."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log_f:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )


def _handle_run(args: list[str], *, log: chatlog.ChatLog, start_dir: Path, stream) -> None:
    if len(args) != 1:
        print("Usage: /run ID", file=stream, flush=True)
        return
    turn_id = args[0]
    try:
        view = log.view()
    except chatlog.ChatLogError as exc:
        print(f"Could not read chat log: {exc}", file=stream, flush=True)
        return

    # 1. ID is a done chief turn of this conversation
    turn = view.turns.get(turn_id)
    if turn is None:
        print(f"Unknown turn {turn_id} (not a done chief turn).", file=stream, flush=True)
        return
    if turn["bot"] != "chief":
        print(f"Turn {turn_id} is not a chief turn.", file=stream, flush=True)
        return
    if turn["state"] != chatlog.DONE:
        print(f"Turn {turn_id} is not done (state: {turn['state']}).", file=stream, flush=True)
        return

    # 2. Saved hash from the last line of chief's reply in the same view
    msg = next((m for m in view.messages if m["id"] == turn_id), None)
    if msg is None:
        print(f"turn {turn_id} saved no spec", file=stream, flush=True)
        return
    lines = msg["text"].split("\n")
    m_saved = re.fullmatch(rf"Spec saved: /run {re.escape(turn_id)} \(sha256 ([0-9a-f]{{64}})\)", lines[-1])
    if not m_saved:
        print(f"turn {turn_id} saved no spec", file=stream, flush=True)
        return
    saved_hash = m_saved.group(1)

    # 3. Drafted repository from the line immediately before it in the same message
    if len(lines) < 2 or not lines[-2].startswith("Drafted in: "):
        print(f"turn {turn_id} saved no spec", file=stream, flush=True)
        return
    drafted = lines[-2][len("Drafted in: "):]
    if drafted == "no git repository":
        print("this spec was drafted outside a git repository", file=stream, flush=True)
        return
    if not drafted.startswith("/") or "\x00" in drafted:
        print(f"turn {turn_id} saved no spec", file=stream, flush=True)
        return
    repo_str = drafted

    # 4. Provenance file matches the chat log's saved hash and drafted repository
    state = chatlog.state_dir()
    prov_path = state / "chief-turns" / f"{turn_id}.json"
    if not prov_path.is_file():
        print(f"missing provenance file for turn {turn_id}: {prov_path}", file=stream, flush=True)
        return
    try:
        prov = json.loads(prov_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(f"the provenance of turn {turn_id} changed after chief saved it", file=stream, flush=True)
        return
    if not isinstance(prov, dict):
        print(f"the provenance of turn {turn_id} changed after chief saved it", file=stream, flush=True)
        return
    if prov.get("spec_sha256") != saved_hash:
        print("the spec file changed after chief saved it", file=stream, flush=True)
        return
    if prov.get("repo") != repo_str:
        print(f"the provenance of turn {turn_id} changed after chief saved it", file=stream, flush=True)
        return

    # 5. Recorded repository is still the top level of a git repository
    actual_top = chief.repo_toplevel(Path(repo_str))
    if actual_top is None or str(actual_top) != repo_str:
        print(f"the repository {repo_str} is gone or is no longer the top level of a git repository",
              file=stream, flush=True)
        return

    # 6. Spec file read once into memory, hashed against H, and validated without acceptance
    spec_path = state / "chief-specs" / f"{turn_id}.md"
    try:
        spec_bytes = spec_path.read_bytes()
    except FileNotFoundError:
        print(f"missing spec file: {spec_path}", file=stream, flush=True)
        return
    except OSError as exc:
        print(f"could not read spec file {spec_path}: {exc}", file=stream, flush=True)
        return
    if hashlib.sha256(spec_bytes).hexdigest() != saved_hash:
        print("the spec file changed after chief saved it", file=stream, flush=True)
        return
    try:
        chief.validate_spec(spec_bytes.decode("utf-8"))
    except (UnicodeDecodeError, spec.SpecError) as exc:
        print(f"invalid spec: {exc}", file=stream, flush=True)
        return

    # Hand off the verified in-memory bytes via a fresh read-only file
    runs_dir = state / "chief-runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    while True:
        run_file = runs_dir / f"{turn_id}-{secrets.token_hex(16)}.md"
        if not run_file.exists():
            break
    try:
        chief.atomic_write_bytes(run_file, spec_bytes, mode=0o400)
    except OSError as exc:
        print(f"Could not prepare spec hand-off file: {exc}", file=stream, flush=True)
        return

    ageha_cmd = str(AGEHA_BIN) if AGEHA_BIN.is_file() else "ageha"
    cmd = [ageha_cmd, "run", str(run_file), "-C", repo_str]
    run_log = state / "chief-specs" / f"{turn_id}.log"
    try:
        _spawn_run(cmd, run_log)
    except OSError as exc:
        print(f"Could not start pipeline: {exc}", file=stream, flush=True)
        return

    print(f"Started: ageha run {run_file} -C {repo_str} (watch with `ageha watch`)", file=stream, flush=True)
    here_repo = chief.repo_toplevel(start_dir)
    if here_repo is None or str(here_repo) != repo_str:
        print(f"Note: chief drafted this spec in {repo_str}, not in this window's repository.",
              file=stream, flush=True)


def _printable(value: object) -> str:
    """Text safe to print to a terminal: each non-printable character (controls such as ESC, format characters)
    becomes `?`; every other character, non-ASCII included, is kept."""
    return "".join(c if c.isprintable() else "?" for c in str(value))


def _doing_lines() -> list[str]:
    """What each running task's models are doing: per task (oldest first) its title, then each model's latest
    action, ordered by that action's (ts, seq). Raises what the readers raise."""
    running = [t for t in sorted(store.all_tasks(), key=lambda t: t.created)
               if t.status.value == "running" and store.pid_alive(t.pid)]
    if not running:
        return [say("No tasks are running.")]
    lines: list[str] = []
    for t in running:
        lines.append(f"{_printable(t.id)}  {_printable(t.title)}")
        latest = {a.who: a for a in fleet.task_actions(t)}
        acts = sorted(latest.values(), key=lambda a: (a.ts, a.seq))
        lines += [f"  {_printable(a.who)}: {_printable(a.text)}" for a in acts] or ["  " + say("No activity yet.")]
    return lines


def _handle_command(cmd: str, args: list[str], *, log: chatlog.ChatLog, start_dir: Path,
                    input_fn, stream, tty_fd: int | None = None) -> None:
    if cmd == "/help":
        print(say(HELP_TEXT), file=stream, flush=True)
        return
    if cmd == "/run":
        _handle_run(args, log=log, start_dir=start_dir, stream=stream)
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
    if cmd == "/team":
        if args:
            print(say("Usage: /team"), file=stream, flush=True)
            return
        try:
            rows = team.rows()
        except KeyboardInterrupt:
            _flush_input(tty_fd)
            print(say("Cancelled."), file=stream, flush=True)
            return
        except Exception as exc:
            print(say("Could not read the team: {error}", error=exc), file=stream, flush=True)
            return
        for line in team.lines(rows):
            print(line, file=stream, flush=True)
        return
    if cmd == "/doing":
        if args:
            print(say("Usage: /doing"), file=stream, flush=True)
            return
        try:
            lines = _doing_lines()
        except KeyboardInterrupt:
            _flush_input(tty_fd)
            print(say("Cancelled."), file=stream, flush=True)
            return
        except Exception as exc:
            print(say("Could not read activity: {error}", error=_printable(exc)), file=stream, flush=True)
            return
        for line in lines:
            print(line, file=stream, flush=True)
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


def _chief_banner(c: chief.Chief) -> str:
    m = c.model
    if m.egress:
        return (
            f"chief: {m.name} (off this machine: what you type here and chief's "
            "instructions are sent to it; it cannot read your repository; you chose it in roles.chief)"
        )
    return f"chief: {m.name} (on this machine)"


def merged_line() -> str | None:
    """The startup line saying how many changes merged without the person since they last looked (team/S6,
    D-0051); None when there are none or they cannot be read. Nothing is marked seen."""
    try:
        n = len(autorevert.unseen(time.time()))
    except Exception:  # a broken state dir must not stop the chat from starting
        return None
    if not n:
        return None
    return say("{n} changes merged without you since you last looked: `ageha merged` lists them, "
               "`ageha revert ID` undoes one.", n=n)


def run(conversation: str = "main", input_fn=input, out=None, start_dir: Path | None = None) -> int:
    """Run the line-based chat on `conversation`. Returns 0 on EOF or `/quit`, 130 on Ctrl-C."""
    stream = sys.stdout if out is None else out
    cwd = Path.cwd() if start_dir is None else Path(start_dir)
    log = chatlog.ChatLog(conversation)
    seen = 0
    shown_failed: set[str] = set()
    shown_interrupted: set[str] = set()

    startup_lines: list[str] = []
    last_unavail_reason: str | None = None
    try:
        announced = chief.resolve()
    except chief.Unavailable as exc:
        last_unavail_reason = str(exc)
        startup_lines.append(f"chief is not available: {last_unavail_reason}")
    else:
        startup_lines.append(_chief_banner(announced))

    _, ctx_warning = chief.context_messages()
    if ctx_warning is not None:
        startup_lines.append(ctx_warning)
    merged = merged_line()
    if merged is not None:
        startup_lines.append(merged)
    banner_printed = False

    def refresh(*, initial: bool = False) -> bool:
        nonlocal seen, banner_printed
        # Hold SIGINT until messages have been printed and `seen` has advanced, so a message is never
        # skipped and never printed twice; any pending SIGINT fires as soon as the mask is restored.
        prev = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
        try:
            if not banner_printed:
                for line in startup_lines:
                    print(line, file=stream, flush=True)
                banner_printed = True
            try:
                view = log.view()
            except chatlog.ChatLogError as exc:
                print(say("Could not read messages: {error}", error=exc), file=stream, flush=True)
                return False
            msgs = view.messages
            batch = msgs[-INITIAL_LIMIT:] if initial else msgs[seen:]
            for m in batch:
                print(f"{m['author']}: {m['text']}", file=stream, flush=True)
            seen = len(msgs)
            for t in sorted(view.turns.values(), key=lambda r: (r["started"], r["id"])):
                if t["bot"] != "chief":
                    continue
                tid = t["id"]
                if t["state"] == chatlog.FAILED and tid not in shown_failed:
                    print(f"chief could not answer: {t['error']}", file=stream, flush=True)
                    shown_failed.add(tid)
                elif tid in view.interrupted and tid not in shown_interrupted:
                    print("chief's answer was interrupted.", file=stream, flush=True)
                    shown_interrupted.add(tid)
            return True
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, prev)

    tty_fd, orig_termios = _enable_noflsh(stream)
    prev_sigint = None
    if threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
        prev_sigint = signal.signal(signal.SIGINT, signal.default_int_handler)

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
                _handle_command(cmd, args, log=log, start_dir=cwd, input_fn=ask, stream=stream, tty_fd=tty_fd)
                continue
            try:
                msg_id = log.add_message("you", raw)
            except KeyboardInterrupt:
                _flush_input(tty_fd)
                return 130
            except chatlog.ChatLogError as exc:
                print(say("Could not send message: {error}", error=exc), file=stream, flush=True)
                continue
            try:
                chief.resolve()
            except chief.Unavailable as exc:
                reason = str(exc)
                if reason != last_unavail_reason:
                    print(f"chief is not available: {reason}", file=stream, flush=True)
                    last_unavail_reason = reason
                continue
            last_unavail_reason = None
            print("chief is thinking... (Ctrl-C cancels)", file=stream, flush=True)
            try:
                chief.answer(log, msg_id, cwd)
            except KeyboardInterrupt:
                _flush_input(tty_fd)
                print("chief's answer was cancelled.", file=stream, flush=True)
            except Exception as exc:
                print(f"chief could not answer: {type(exc).__name__}: {exc}", file=stream, flush=True)
    finally:
        if prev_sigint is not None:
            signal.signal(signal.SIGINT, prev_sigint)
        _restore_termios(tty_fd, orig_termios)
