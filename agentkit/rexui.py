"""A Rex tab per task: the pipeline runs in it, so the work is visible, controllable and outlives its caller.

`ageha run` inside Rex (REX_BLOCK set) starts the pipeline itself in a new tab of that session without taking
focus (`run_in_tab`) and waits for it with `rex wait`; the result comes back through a report file. So the run is
a process the user can see and stop in Rex (closing the tab interrupts it; the work is saved), and it keeps going
when whoever started it (an agent's session) ends. In the tab the pipeline lays itself out:

  ┌───────────────────────────────┬────────────────────┐
  │ ageha watch ID                │ ageha watch ID     │
  │ steps, rounds, findings       │   --feed           │
  ├───────────────────────────────┤ live agent actions │
  │ implementer (one per round):  │                    │
  │ an interactive Claude Code    ├────────────────────┤
  │ session (agentkit/panes.py)   │ shell in the       │
  │                               │ task's worktree    │
  ├───────────────────────────────┴────────────────────┤
  │ the pipeline itself (its log; Ctrl-C stops the task) │
  └──────────────────────────────────────────────────────┘

The tab's name carries the state (● running, ✓ merged, ⏸ waiting for a person, ✗ stopped). A merged or discarded
task's tab closes; the others stay for reading. Tabs are units of work to switch to; what is looked at together is
panes. So the dashboard of every task is not a tab but a slim pane right of the pane that started the work (the
orchestrator's), always in view while talking to it. Everything here is best effort: Rex being absent or failing never affects a task. AGEHA_REX=0 turns it off.

The pipeline also reports the task's state to Rex itself (Rex's program status, OSC 7501, `status`), so Rex shows
it without anyone looking: a spinner on the tab while the task works, and a mark in the session picker and a
notification (as the person's Rex settings say) once it is done or stopped. Rex keeps `done` and `error` after the
pipeline exits but drops `working` and `blocked` (checked 2026-12-10 in a tab opened with --keep-open, as
run_in_tab opens it), so a task waiting for approval is reported `done` with the next step, not `blocked`.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from . import decide, panes, store
from .store import Status, Task
from .text import say

AGEHA = str(Path(__file__).resolve().parent.parent / "bin" / "ageha")
AGENT_TASK = str(Path(__file__).resolve().parent.parent / "bin" / "agent-task")
IN_TAB = "AGEHA_IN_TAB"      # set in the tab's pipeline process
REPORT = "AGEHA_REPORT"      # where that process writes its result for the waiting caller
CALLER = "AGEHA_CALLER_PID"  # the waiting caller; when it is gone, the pipeline closes its own finished tab
PASSED_ENV = ("AGENTKIT_", "AGEHA_", "AGENTTRACE_", "AGENT_TO_AGENT")  # settings the pipeline must see too
_laid_out: list[str] = []    # panes this process added around itself (a resumed task in the same tab replaces them)
_anchor: list[str] = []      # the task's progress pane; the implementer's pane opens below it
DASHBOARD = "ageha"
GLYPH = {Status.RUNNING: "●", Status.MERGED: "✓", Status.NEEDS_HUMAN: "⏸", Status.DISCARDED: "·"}
TITLE_COLUMNS = 28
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


def label(t: Task) -> str:
    title = t.title if len(t.title) <= TITLE_COLUMNS else t.title[:TITLE_COLUMNS - 1] + "…"
    return f"{GLYPH.get(t.status, '✗')} {title}"


def ensure_dashboard() -> None:
    """The dashboard as a slim pane right of the pane that starts the work (the orchestrator's), so it is in view
    while talking to it; once per tab."""
    me = os.environ.get("REX_BLOCK", "")
    window = ((_rex("block", "inspect", me, "--json") or {}).get("block") or {}).get("window_id")
    for w in (_rex("window", "ls", "--json") or {}).get("windows", []):
        if w.get("window_id") == window and any(b.get("label") == DASHBOARD for layer in w.get("layers", [])
                                                for b in layer.get("blocks", [])):
            return
    _rex("split", "-b", me, "--split=right", "--ratio", "28", "--focus=false", "--label", DASHBOARD, "--json",
         "--", AGEHA, "watch")


def run_in_tab(argv: list[str], cwd: Path) -> int | None:
    """Run `agent-task run ARGV` in a new tab and wait for it. None when Rex cannot start it (run in-process)."""
    report = store.ROOT / "reports" / f"{uuid.uuid4().hex}.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    env = [f"--env={k}" for k in sorted(os.environ) if k.startswith(PASSED_ENV)]
    w = _rex("window", "new", "● " + say("preparing"), "--focus=false", "--keep-open", "-c", str(cwd), *env,
             f"--env={IN_TAB}=1", f"--env={REPORT}={report}", f"--env={CALLER}={os.getpid()}", "--json", "--", AGENT_TASK, "run", *argv)
    if not w or not w.get("block_ids"):
        return None
    ensure_dashboard()
    print(f"[agent-task] running in the Rex tab {w.get('window_id')} (closing the tab stops the task)", flush=True)
    subprocess.run(["rex", "wait", w["block_ids"][0]], capture_output=True)
    if not report.is_file():
        print("[agent-task] the run in Rex ended without a result; its tab is kept open for reading", flush=True)
        return 1
    result = json.loads(report.read_text())
    report.unlink()
    print(result["text"], flush=True)
    if result.get("status") in (Status.MERGED.value, Status.DISCARDED.value):
        _rex("window", "close", w["window_id"])
    return int(result["exit"])


def write_report(status: str, exit_code: int, text: str) -> None:
    """In the tab: hand the result to the waiting caller (run_in_tab)."""
    path = os.environ.get(REPORT)
    if path:
        Path(path).write_text(json.dumps({"status": status, "exit": exit_code, "text": text}, ensure_ascii=False))


def close_if_orphaned(exit_code: int) -> None:
    """In the tab, after the pipeline is done: a merged run (exit 0) whose caller is gone closes its own tab
    (nobody is left to do it). This ends this process, so it is the very last thing it does."""
    if not os.environ.get(IN_TAB) or store.pid_alive(int(os.environ.get(CALLER) or 0)):
        return
    if os.environ.get(REPORT):  # nobody will read it
        Path(os.environ[REPORT]).unlink(missing_ok=True)
    if exit_code != 0:
        return
    info = _rex("block", "inspect", os.environ.get("REX_BLOCK", ""), "--json") or {}
    window = (info.get("block") or {}).get("window_id")
    if window:
        _rex("window", "close", window)


def _beside(progress: str, t: Task) -> list[str]:
    """Live actions over a shell in the worktree, right of the progress pane. Returns the panes made."""
    made = []
    feed = _rex("split", "-b", progress, "--split=right", "--ratio", "38", "--focus=false", "--label", "activity",
                "--json", "--", AGEHA, "watch", t.id, "--feed")
    if feed and feed.get("block_ids"):
        made.append(feed["block_ids"][0])
        shell = _rex("split", "-b", made[0], "--split=below", "--ratio", "35", "--focus=false",
                     "--label", "worktree", "-c", t.worktree, "--json")
        if shell and shell.get("block_ids"):
            made.append(shell["block_ids"][0])
    return made


def open_task(t: Task) -> None:
    if not available():
        return
    status(t, "working", say("preparing"))
    if os.environ.get(IN_TAB):  # the pipeline runs in this tab: lay the views out around it
        me = os.environ["REX_BLOCK"]
        info = _rex("block", "inspect", me, "--json") or {}
        t.rex_window = (info.get("block") or {}).get("window_id")
        t.save()
        for b in _laid_out:
            _rex("block", "close", b)
        _laid_out.clear()
        progress = _rex("split", "-b", me, "--split=above", "--ratio", "72", "--focus=false", "--label", "progress",
                        "--json", "--", AGEHA, "watch", t.id)
        if progress and progress.get("block_ids"):
            _laid_out.append(progress["block_ids"][0])
            _anchor[:] = [progress["block_ids"][0]]
            _laid_out.extend(_beside(progress["block_ids"][0], t))
        if t.rex_window:
            _rex("window", "rename", t.rex_window, label(t))
        return
    ensure_dashboard()
    w = _rex("window", "new", label(t), "--focus=false", "-c", t.worktree, "--json", "--", AGEHA, "watch", t.id)
    if not w or not w.get("block_ids"):
        return
    t.rex_window = w.get("window_id")
    t.save()
    _anchor[:] = [w["block_ids"][0]]
    _beside(w["block_ids"][0], t)


def agent_host(t: Task) -> panes.Host | None:
    """Where the implementer may work interactively: a pane below the task's progress, one per round (the
    previous round's pane closes). None without Rex or before the task's tab is laid out."""
    if not available() or not _anchor:
        return None
    anchor = _anchor[0]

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
    """Show the outcome in the tab's name; close it when nothing is left to look at (merged or discarded). A tab
    the pipeline itself runs in is closed by the waiting caller, after the pipeline has exited."""
    if t.status in OUTCOME:
        try:
            msg = decide.assess(t.status.value, t.stop_reason, t.rounds, True).next_step
        except KeyError:  # a stop reason without a written next step: the task's own message says enough
            msg = t.message or ""
        status(t, OUTCOME[t.status], msg)
    if not t.rex_window or not available():
        return
    if t.status in (Status.MERGED, Status.DISCARDED) and not os.environ.get(IN_TAB):
        _rex("window", "close", t.rex_window)
    else:
        _rex("window", "rename", t.rex_window, label(t))
