"""Rex as the place where tasks are seen, without a tab per task (D-0046).

`ageha run` inside Rex (REX_BLOCK set) starts the pipeline as a background process (`run_in_background`): it
keeps going when whoever started it (an agent's session) ends, its output goes to a log the caller follows, and
the result comes back through a report file. The dashboard of every task is a slim pane right of the pane that
started the work (the orchestrator's), always in view while talking to it:

  ┌──────────────────────────────┬───────────────────────┐
  │ the orchestrator             │ ageha watch           │
  │                              │ (every task)          │
  │                              ├───────────────────────┤
  │                              │ implementer: one pane │
  │                              │ (interactive)         │
  └──────────────────────────────┴───────────────────────┘

Under the dashboard there is at most one implementer pane: the task holding it shows its implementer there (a
new pane each round), and the pane closes when that task ends; other tasks run their implementer headless
meanwhile. Everything here is best effort: Rex being absent or failing never affects a task. AGEHA_REX=0 turns
it off.

The pipeline also reports the task's state to Rex itself (Rex's program status, OSC 7501, `status`) when it runs
on a terminal (in the foreground); in the background there is no terminal to report to.
"""

from __future__ import annotations

import base64
import codecs
import contextlib
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import decide, panes, store
from .store import Status, Task
from .text import say

AGEHA = str(Path(__file__).resolve().parent.parent / "bin" / "ageha")
AGENT_TASK = str(Path(__file__).resolve().parent.parent / "bin" / "agent-task")
DETACHED = "AGEHA_DETACHED"  # set in the background pipeline process
REPORT = "AGEHA_REPORT"      # where that process writes its result for the waiting caller
CALLER = "AGEHA_CALLER_PID"  # the waiting caller
DASH_BLOCK = "AGEHA_DASHBOARD_BLOCK"  # the dashboard pane; the implementer's pane opens below it
_HANDOFF_VARS = (DETACHED, REPORT, CALLER)


@dataclass(frozen=True)
class Handoff:
    detached: bool = False
    report: str = ""
    caller: str = ""


_handoff = Handoff()


def handoff() -> Handoff:
    """Adopt the background hand-off from the environment (stripping the vars so children never inherit them),
    or return the already-adopted state."""
    global _handoff
    if any(k in os.environ for k in _HANDOFF_VARS):
        detached = bool(os.environ.pop(DETACHED, ""))
        report = os.environ.pop(REPORT, "")
        caller = os.environ.pop(CALLER, "")
        _handoff = Handoff(detached=detached, report=report, caller=caller)
    return _handoff
DASHBOARD = "ageha"
STATUS_APP = "ageha"
STATUS_ID = "task"           # one record per pipeline pane: a task resumed in the same pane replaces it
STATUS_TITLE_BYTES, STATUS_MSG_BYTES = 192, 2048  # Rex's limits on the decoded title and msg
OUTCOME = {Status.MERGED: "done", Status.NEEDS_HUMAN: "done", Status.ESCALATED: "error",
           Status.CONTRACT_REJECTED: "error", Status.ERROR: "error", Status.DISCARDED: "clear"}


def available() -> bool:
    return bool(os.environ.get("REX_BLOCK")) and os.environ.get("AGEHA_REX", "1") != "0" and bool(shutil.which("rex"))


def _b64(text: str, limit: int) -> str:
    """Rex's free-text encoding: base64 of UTF-8 without control characters, cut to `limit` bytes on a
    character boundary."""
    clean = "".join(ch if ch.isprintable() else " " for ch in text)
    return base64.b64encode(clean.encode()[:limit].decode(errors="ignore").encode()).decode()


def status(t: Task, state: str, msg: str = "") -> None:
    """Report the task's state to Rex (OSC 7501) on the pipeline's own terminal. Only the process that runs the
    task reports (`ageha discard` or `approve` in another terminal must not mark that one), and only to a terminal
    inside Rex, never to a pipe (tests, a waiting caller)."""
    if not available() or t.pid != os.getpid() or not sys.stdout.isatty():
        return
    pairs = [f"state={state}", f"app={STATUS_APP}", f"id={STATUS_ID}"]
    if state != "clear":
        pairs.append(f"title={_b64(t.title, STATUS_TITLE_BYTES)}")
        if msg:
            pairs.append(f"msg={_b64(msg, STATUS_MSG_BYTES)}")
    try:
        sys.stdout.write(f"\x1b]7501;{':'.join(pairs)}\x1b\\")
        sys.stdout.flush()
    except OSError:
        pass


def _rex(*args: str) -> dict | None:
    try:
        p = subprocess.run(["rex", *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0:
        return None
    try:
        return json.loads(p.stdout) if p.stdout.strip().startswith("{") else {}
    except ValueError:
        return {}


def ensure_dashboard() -> str | None:
    """The dashboard as a slim pane right of the pane that starts the work (the orchestrator's), so it is in view
    while talking to it; once per tab. Returns its pane."""
    me = os.environ.get("REX_BLOCK", "")
    window = ((_rex("block", "inspect", me, "--json") or {}).get("block") or {}).get("window_id")
    for w in (_rex("window", "ls", "--json") or {}).get("windows", []):
        if w.get("window_id") == window:
            for layer in w.get("layers", []):
                for b in layer.get("blocks", []):
                    if b.get("label") == DASHBOARD:
                        return b.get("block_id")
    made = _rex("split", "-b", me, "--split=right", "--ratio", "28", "--focus=false", "--label", DASHBOARD, "--json",
                "--", AGEHA, "watch")
    return ((made or {}).get("block_ids") or [None])[0]


def run_in_background(argv: list[str], cwd: Path) -> int:
    """Run `agent-task ARGV` (run or resume) as a background process and follow it: its output is shown here as it comes, and
    the run goes on if this caller ends (or is interrupted). Returns the run's exit code."""
    report = store.ROOT / "reports" / f"{uuid.uuid4().hex}.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    log = report.with_suffix(".log")
    reap()
    env = {**os.environ, DETACHED: "1", REPORT: str(report), CALLER: str(os.getpid())}
    dash = ensure_dashboard()
    if dash:
        env[DASH_BLOCK] = dash
    with log.open("wb") as out:
        proc = subprocess.Popen([AGENT_TASK, *argv], cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, start_new_session=True)
    print(f"[agent-task] running in the background (`ageha watch` shows it; its output: {log})", flush=True)
    text = codecs.getincrementaldecoder("utf-8")(errors="replace")  # a read may end inside a character
    try:
        with log.open("rb") as f:
            while True:
                done = proc.poll() is not None
                chunk = text.decode(f.read(), final=done)
                if chunk:
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
                if done:
                    break
                time.sleep(0.5)
    except KeyboardInterrupt:
        print(f"\n[agent-task] the task goes on in the background; its output: {log}", flush=True)
        return 130
    if not report.is_file():
        print(f"[agent-task] the run ended without a result; its output is in {log}", flush=True)
        code = proc.returncode
        return 128 - code if code < 0 else code or 1  # killed by a signal: the shell's 128 + N
    result = json.loads(report.read_text())
    report.unlink()
    log.unlink(missing_ok=True)  # the task keeps its own logs; this was only the stream shown above
    return int(result["exit"])


def write_report(status: str, exit_code: int, text: str) -> None:
    """In the background run: hand the result to the waiting caller (run_in_background)."""
    path = handoff().report
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"status": status, "exit": exit_code, "text": text}, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            f.write(payload)
        os.replace(tmp_name, target)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def open_task(t: Task) -> None:
    status(t, "working", say("preparing"))


PANE_LOCK = "implementer-pane"  # under store.ROOT: the id of the task holding the pane under the dashboard


@contextlib.contextmanager
def _pane_lock():
    """Who holds the pane is read and changed only under this lock (tasks run in parallel)."""
    store.ROOT.mkdir(parents=True, exist_ok=True)
    with open(store.ROOT / (PANE_LOCK + ".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield store.ROOT / PANE_LOCK


def _closed(block: str | None) -> bool:
    """Close a pane; True once it is gone (closed now, or already). A failed close keeps the holder on record, so
    the pane is retried instead of a second one opening beside it."""
    if not block or _rex("block", "close", block) is not None:
        return True
    # gone only when Rex answers and lists it in no session; no answer: unknown (the holder stays on record)
    listing = _rex("block", "ls", "--all", "--json")
    return listing is not None and block not in {b.get("block_id") for b in listing.get("blocks", [])}


def _holder_gone(holder: str) -> tuple[bool, Task | None]:
    try:
        h = store.load(holder)
    except (OSError, ValueError, KeyError):
        return True, None
    return not (h.status == Status.RUNNING and store.pid_alive(h.pid)), h


def reap() -> None:
    """Close the pane of a holder that is no longer running (it was reconciled where Rex could not be reached)."""
    if not available() or not (store.ROOT / PANE_LOCK).exists():
        return
    with _pane_lock() as holder_file:
        holder = holder_file.read_text().strip() if holder_file.exists() else ""
        if not holder:
            return
        gone, h = _holder_gone(holder)
        if gone and _closed(h.agent_block if h else None):
            holder_file.unlink()


def _claim(t: Task) -> bool:
    """Take the one implementer pane for `t`, unless a running task holds it. A holder that is no longer running
    (it ended without giving it back: a crash, a kill) loses it, and its pane is closed."""
    with _pane_lock() as holder_file:
        holder = holder_file.read_text().strip() if holder_file.exists() else ""
        if holder and holder != t.id:
            gone, h = _holder_gone(holder)
            if not gone or not _closed(h.agent_block if h else None):
                return False
        if holder != t.id:
            tmp = holder_file.with_suffix(".tmp")
            tmp.write_text(t.id)
            tmp.replace(holder_file)
        return True


def _release(t: Task) -> None:
    if not t.agent_block and not (store.ROOT / PANE_LOCK).exists():
        return  # it never had the pane
    with _pane_lock() as holder_file:
        mine = holder_file.exists() and holder_file.read_text().strip() == t.id
        if _closed(t.agent_block) and mine:
            holder_file.unlink()


def agent_host(t: Task) -> panes.Host | None:
    """Where the implementer may work interactively: the one pane under the dashboard, a new one per round (the
    previous round's closes). None without Rex or a dashboard, or while another running task holds the pane."""
    anchor = os.environ.get(DASH_BLOCK, "")
    if not available() or not anchor or not block_alive(anchor) or not _claim(t):
        return None

    def open_pane(argv: list[str], cwd: Path) -> str | None:
        if t.agent_block:
            _rex("block", "close", t.agent_block)
        made = _rex("run", "-b", anchor, "--split=below", "--ratio", "70", "--focus=false", "--keep-open",
                    "--shell=none", "--label", "implementer", "-c", str(cwd), "--json", "--", *argv)
        t.agent_block = (made or {}).get("block_ids", [None])[0]
        t.save()
        return t.agent_block

    return panes.Host(open=open_pane, alive=block_alive)


def block_windows() -> dict[str, str]:
    """Every pane of the session and the tab (window) it is in; empty when Rex cannot say."""
    out = {}
    for w in (_rex("window", "ls", "--json") or {}).get("windows", []):
        for layer in w.get("layers", []):
            for b in layer.get("blocks", []):
                out[b.get("block_id", "")] = w.get("window_id", "")
    return out


def block_alive(block: str) -> bool:
    return bool(block) and _rex("block", "inspect", block, "--json") is not None


def focus(target: str) -> bool:
    """Switch the Rex client to a tab (window id) or pane (block id)."""
    return _rex("focus", target) is not None


def send(block: str, text: str) -> bool:
    """Type one line into a pane and press Enter (an instruction to the agent working there)."""
    line = " ".join(text.splitlines())
    return _rex("send", "-b", block, "--", line) is not None and _rex("send-key", "-b", block, "enter") is not None


def finish(t: Task) -> None:
    """Report the outcome to Rex and give the implementer pane back: it is for work in progress."""
    if t.status in OUTCOME:
        try:
            msg = decide.assess(t.status.value, t.stop_reason, t.rounds, True).next_step
        except KeyError:  # a stop reason without a written next step: the task's own message says enough
            msg = t.message or ""
        status(t, OUTCOME[t.status], msg)
        # the pipeline that ran it, or anyone once that process is gone (a killed run, reconciled); never while it
        # still runs elsewhere (`ageha discard` from another terminal leaves that to the pipeline itself)
        if available() and (t.pid == os.getpid() or not store.pid_alive(t.pid)):
            _release(t)
