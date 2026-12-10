"""The agents at work, for the interactive dashboard (`ageha watch`): what is listed, what the detail view shows,
and what each key does. No drawing and no terminal here (ageha/tui.py), so all of it is testable as data.

Listed: the running ageha tasks (their implementer may work interactively in a Rex pane: agentkit/panes.py) and
the Claude Code subagents working right now in any Claude Code config dir (the Agent tool's; they run inside
their parent session, so they have no tab or pane of their own and take no instructions from here).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from agentkit import registry, store
from agentkit.store import Task
from agentkit.text import say

from . import board

SUBAGENT_IDLE_S = 600  # a subagent whose transcript has not moved for this long is not listed (its session died)


@dataclass(frozen=True)
class Entry:
    key: str                         # task id, or the subagent's transcript path
    kind: str                        # "task" | "subagent"
    title: str
    who: str                         # the implementer model, or the subagent type
    window: str | None = None        # Rex tab
    block: str | None = None         # Rex pane of the agent itself (an interactive implementer)
    transcripts: tuple[Path, ...] = ()
    worktree: str = ""
    since: float = 0.0               # what the detail shows starts here
    implementing: bool = False       # the implementer is at work now (so its pane takes instructions)
    task: Task | None = field(default=None, compare=False)


def task_entry(t: Task) -> Entry:
    steps = board.timeline(t, _events(t.id))
    cur = steps[-1] if steps else None
    since = cur.start if cur and cur.state == board.ACTIVE else t.created
    implementing = bool(cur and cur.state == board.ACTIVE and cur.kind == "implement")
    return Entry(t.id, "task", t.title, (t.team or {}).get("implementer") or t.implementer or "", t.rex_window,
                 t.agent_block, tuple(_task_transcripts(t, since)), t.worktree, since, implementing, t)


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


def entries() -> list[Entry]:
    running = [t for t in sorted(store.all_tasks(), key=lambda t: t.created)
               if t.status.value == "running" and store.pid_alive(t.pid)]
    return [task_entry(t) for t in running] + subagents([cfg for _, cfg in _config_dirs()])


def detail(e: Entry, rows: int = 60) -> list[board.Action]:
    """What the agent did, thought and said lately, oldest first."""
    acts: list[board.Action] = []
    for f in e.transcripts:
        acts += [a for a in board.transcript_actions(f, e.who, e.worktree) if a.ts >= e.since]
    return sorted(acts, key=lambda a: a.ts)[-rows:]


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
    return e.kind == "task" and e.implementing and bool(e.block)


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
                state.note = say("Sent to {who}.", who=e.who or e.title)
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
        state.note = say("A subagent has no tab; it works inside its parent session.")
    elif key == "p" and e:
        if e.block and pane_alive(e.block):  # between rounds the last pane stays for reading
            return [Effect("focus", e.block)]
        if e.window:
            state.note = say("The implementer is not working in a pane now; opened the task's tab.")
            return [Effect("focus", e.window)]
        state.note = say("A subagent has no pane; it works inside its parent session.")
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
