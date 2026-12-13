"""The agents at work, for the interactive dashboard (`ageha watch`): what is listed, what the detail view shows,
and what each key does. No drawing and no terminal here (ageha/tui.py), so all of it is testable as data.

Listed: the running ageha tasks (their implementer may work interactively in a Rex pane: agentkit/panes.py), the
interactive Claude Code sessions running in Rex panes (an orchestrator, a session someone started by hand; each
takes instructions in its pane), and the Claude Code subagents working right now in any Claude Code config dir
(the Agent tool's; they run inside their parent session, so they have no tab or pane of their own and take no
instructions from here).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from agentkit import panes, registry, rexui, store
from agentkit.store import Task
from agentkit.text import say

from . import board

SUBAGENT_IDLE_S = 600  # a subagent whose transcript has not moved for this long is not listed (its session died)


@dataclass(frozen=True)
class Entry:
    key: str                         # task id, or the subagent's transcript path
    kind: str                        # "task" | "session" | "subagent"
    title: str
    who: str                         # the implementer model, or the subagent type
    window: str | None = None        # Rex tab
    block: str | None = None         # Rex pane of the agent itself (an interactive implementer)
    transcripts: tuple[Path, ...] = ()
    worktree: str = ""
    since: float = 0.0               # what the detail shows starts here
    implementing: bool = False       # the implementer is at work now (so its pane takes instructions)
    state: str = ""                  # a session's own status: busy or idle
    task: Task | None = field(default=None, compare=False)


def task_entry(t: Task) -> Entry:
    steps = board.timeline(t, _events(t.id))
    cur = steps[-1] if steps else None
    since = cur.start if cur and cur.state == board.ACTIVE else t.created
    implementing = bool(cur and cur.state == board.ACTIVE and cur.kind == "implement")
    return Entry(t.id, "task", t.title, (t.team or {}).get("implementer") or t.implementer or "", window=None,
                 block=t.agent_block, transcripts=tuple(_task_transcripts(t, since)), worktree=t.worktree, since=since,
                 implementing=implementing, task=t)


def _events(task_id: str):
    from agentkit import events
    return events.for_task(task_id)


def _config_dirs() -> list[tuple[str, Path]]:
    out, seen = [], set()
    for m in registry.load().values():
        cfg = m.config_dir()
        if cfg and cfg not in seen:
            seen.add(cfg)
            out.append((m.family or m.name, cfg))
    return out


def _task_transcripts(t: Task, since: float) -> list[Path]:
    if not t.worktree:
        return []
    out = []
    for _, cfg in _config_dirs():
        proj = board.project_dir(cfg, t.worktree)
        out += [f for f in sorted(proj.glob("*.jsonl")) if f.stat().st_mtime >= since] if proj.is_dir() else []
    return out


def _stream_actions(t: Task, since: float) -> list[board.Action]:
    """The actions in every runtime stream file of the task (logs/*.stream) modified at or after `since`. A file
    that vanishes between listing and reading (a retry recreates it) is skipped for this read."""
    logs = t.dir / "logs"
    out: list[board.Action] = []
    for f in sorted(logs.glob("*.stream")) if logs.is_dir() else []:
        try:
            moved = f.stat().st_mtime
        except OSError:
            continue
        if moved >= since:
            out += board.stream_actions(f, t.worktree)
    return out


def task_actions(t: Task, since: float | None = None) -> list[board.Action]:
    """Live actions of every model working on the task, oldest first: its Claude Code transcripts (when it has a
    worktree) and its runtime stream files, ordered by (ts, seq), stably."""
    since = since or t.created
    out: list[board.Action] = []
    if t.worktree:
        for who, cfg in _config_dirs():
            proj = board.project_dir(cfg, t.worktree)
            for f in sorted(proj.glob("*.jsonl")) if proj.is_dir() else []:
                if f.stat().st_mtime >= since:
                    out += board.transcript_actions(f, who, t.worktree)
    out += _stream_actions(t, since)
    return sorted(out, key=lambda a: (a.ts, a.seq))


def subagents(config_dirs: list[Path], now: float | None = None) -> list[Entry]:
    """Claude Code subagents still working: a meta file not marked finished, a transcript that moved lately."""
    now = now or time.time()
    out = []
    for cfg in config_dirs:
        for meta in sorted((cfg / "projects").glob("*/*/subagents/agent-*.meta.json")):
            log = meta.with_name(meta.name.removesuffix(".meta.json") + ".jsonl")
            try:
                m = json.loads(meta.read_text())
                moved = log.stat().st_mtime
            except (OSError, ValueError):
                continue
            if m.get("finished") or now - moved > SUBAGENT_IDLE_S:
                continue
            out.append(Entry(str(log), "subagent", m.get("description") or log.stem, m.get("agentType") or "agent",
                             transcripts=(log,), since=0.0))
    return out


def sessions(config_dirs: list[tuple[str, Path]], skip_blocks: set[str], windows: dict[str, str]) -> list[Entry]:
    """Interactive Claude Code sessions in Rex panes: Claude Code records each running one in
    <config>/sessions/<pid>.json; its pane is the REX_BLOCK in its environment. Sessions in `skip_blocks` (a
    task's implementer, listed with its task) are left out."""
    out = []
    for who, cfg in config_dirs:
        for f in sorted((cfg / "sessions").glob("*.json")):
            try:
                s = json.loads(f.read_text())
                pid = int(s["pid"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if s.get("kind") != "interactive" or not store.pid_alive(pid):
                continue
            block = _rex_block(pid)
            if not block or block in skip_blocks:
                continue
            cwd = str(s.get("cwd") or "")
            log = panes.project_dir(cfg, cwd) / f"{s.get('sessionId')}.jsonl"
            title = str(s.get("name") or Path(cwd).name or f"session {pid}")
            out.append(Entry(f"session:{pid}", "session", title, who, window=windows.get(block), block=block,
                             transcripts=(log,), worktree=cwd, state=str(s.get("status") or "")))
    return out


def _rex_block(pid: int) -> str | None:
    """The Rex pane a process runs in (its REX_BLOCK), None outside Rex or when it cannot be read."""
    try:
        env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return None
    for item in env:
        if item.startswith(b"REX_BLOCK="):
            return item[len(b"REX_BLOCK="):].decode(errors="replace") or None
    return None


def entries() -> list[Entry]:
    running = [t for t in sorted(store.all_tasks(), key=lambda t: t.created)
               if t.status.value == "running" and store.pid_alive(t.pid)]
    cfgs = _config_dirs()
    implementers = {t.agent_block for t in running if t.agent_block}
    worktrees = {t.worktree for t in running if t.worktree}
    return ([task_entry(t) for t in running]
            + [s for s in sessions(cfgs, implementers, rexui.block_windows()) if s.worktree not in worktrees]
            + subagents([cfg for _, cfg in cfgs]))


def detail(e: Entry, rows: int = 60) -> list[board.Action]:
    """What the agent did, thought and said lately, oldest first. For a task: every model working on it (its
    transcripts labelled by their config dir, its stream files by their header), from `e.since` on."""
    if e.kind == "task" and e.task is not None:
        return [a for a in task_actions(e.task, e.since) if a.ts >= e.since][-rows:]
    acts: list[board.Action] = []
    for f in e.transcripts:
        acts += [a for a in board.transcript_actions(f, e.who, e.worktree) if a.ts >= e.since]
    return sorted(acts, key=lambda a: (a.ts, a.seq))[-rows:]


def latest(e: Entry) -> board.Action | None:
    """The one action a dashboard row shows: for a task, its most recent action across all its models (from the
    task's start, so a step that has just begun still shows what was done last); otherwise the detail's last."""
    acts = task_actions(e.task) if e.kind == "task" and e.task is not None else detail(e, rows=1)
    return acts[-1] if acts else None


# ---------------------------------------------------------------- keys

@dataclass
class State:
    selected: str | None = None  # the key of the selected entry
    open: bool = False           # the detail view is open
    typing: bool = False         # an instruction is being typed
    buffer: str = ""
    note: str = ""               # one line of feedback after an action


@dataclass(frozen=True)
class Effect:
    action: str   # "focus" (target: a window or block) | "send" (target: a block, text) | "quit"
    target: str = ""
    text: str = ""


def current(state: State, items: list[Entry]) -> Entry | None:
    for e in items:
        if e.key == state.selected:
            return e
    return items[0] if items else None


def can_instruct(e: Entry) -> bool:
    """A session takes a line any time (Claude Code queues it while busy); a task only while its implementer works."""
    return bool(e.block) and (e.kind == "session" or (e.kind == "task" and e.implementing))


def press(state: State, key: str, items: list[Entry], pane_alive=lambda block: True) -> list[Effect]:
    """Apply one key (see decode) to the state; returns what to do outside."""
    e = current(state, items)
    state.selected = e.key if e else None
    if state.typing:
        if key == "esc":
            state.typing, state.buffer = False, ""
        elif key == "enter":
            text, state.typing, state.buffer = state.buffer.strip(), False, ""
            if text and e and can_instruct(e) and e.block:
                state.note = say("Sent to {who}.", who=e.title if e.kind == "session" else e.who or e.title)
                return [Effect("send", e.block, text)]
        elif key == "backspace":
            state.buffer = state.buffer[:-1]
        elif len(key) == 1 and key.isprintable():
            state.buffer += key
        return []
    state.note = ""
    if key in ("up", "k", "down", "j") and items:
        i = items.index(e) if e in items else 0
        i = max(0, i - 1) if key in ("up", "k") else min(len(items) - 1, i + 1)
        state.selected = items[i].key
    elif key == "enter" and e:
        state.open = not state.open
    elif key == "esc":
        state.open = False
    elif key == "q":
        return [Effect("quit")]
    elif key == "t" and e:
        if e.window:
            return [Effect("focus", e.window)]
        state.note = (say("A subagent has no tab; it works inside its parent session.") if e.kind == "subagent"
                      else say("A task has no tab; press p for its implementer's pane.") if e.kind == "task"
                      else say("Rex did not say which tab this pane is in."))
    elif key == "p" and e:
        if e.block and pane_alive(e.block):  # between rounds the last pane stays for reading
            return [Effect("focus", e.block)]
        if e.window:
            state.note = say("The implementer is not working in a pane now; opened the task's tab.")
            return [Effect("focus", e.window)]
        state.note = (say("A subagent has no pane; it works inside its parent session.") if e.kind == "subagent"
                      else say("The implementer is not working in a pane now (headless, or between rounds)."))
    elif key == "i" and e:
        if can_instruct(e) and pane_alive(e.block or ""):
            state.typing, state.open = True, True
        elif e.kind == "subagent":
            state.note = say("A subagent takes instructions only from its parent session.")
        else:
            state.note = say("The implementer is not working in a pane now (headless, or between rounds).")
    return []


def decode(data: str) -> list[str]:
    """Keys from what the terminal sent: arrows, enter, esc, backspace, or one character each."""
    keys, i = [], 0
    while i < len(data):
        c = data[i]
        if c == "\x1b":
            seq = data[i:i + 3]
            if seq in ("\x1b[A", "\x1bOA"):
                keys.append("up")
            elif seq in ("\x1b[B", "\x1bOB"):
                keys.append("down")
            elif len(seq) == 3 and seq[1] in "[O":
                keys.append("other")
            else:
                keys.append("esc")
                i += 1
                continue
            i += 3
            continue
        keys.append({"\r": "enter", "\n": "enter", "\x7f": "backspace", "\x08": "backspace"}.get(c, c))
        i += 1
    return keys
