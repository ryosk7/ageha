"""Every agent's state in one place: running, waiting, owes, resting, or idle.

Pure reader built from what ageha already records: task records (`agentkit/store.py`), the event log
(`agentkit/events.py`), step timelines (`ageha/board.py`), stop owners (`agentkit/decide.py`), resting models
(`agentkit/task.py`), the model registry (`agentkit/registry.py`) and the chat log (`ageha/chatlog.py`).
Writes nothing and creates no files.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from agentkit import decide, events, registry, store, task
from agentkit.text import say

from . import board, chatlog

WORKING = "working"
WAITING = "waiting"
OWES = "owes"
RESTING = "resting"
IDLE = "idle"

_STATE_ORDER = {OWES: 0, WORKING: 1, WAITING: 2, RESTING: 3, IDLE: 4}
_STEP_ROLE = {"implement": "implementer", "contract": "contract", "review": "reviewer", "architect": "architect"}


@dataclass(frozen=True)
class Row:
    agent: str
    role: str
    state: str
    task: str = ""
    why: str = ""
    since: float = 0.0


def _load_tasks() -> list[store.Task]:
    """Load each task record separately so one corrupt file never hides the rest."""
    base = store.ROOT / "tasks"
    if not base.is_dir():
        return []
    loaded: list[store.Task] = []
    for p in sorted(base.iterdir()):
        try:
            if not (p / "task.json").is_file():
                continue
            loaded.append(store.load(p.name))
        except Exception:
            continue
    return loaded


def _team_items(t: store.Task) -> list[tuple[str, str]]:
    """(role, model) pairs from t.team where model is a non-empty str, in t.team order."""
    if not isinstance(t.team, dict):
        return []
    return [(role, model) for role, model in t.team.items() if isinstance(model, str) and model]


def _role_of(team_items: list[tuple[str, str]], model: str) -> str:
    """First role key in t.team whose value equals model, or '' if none."""
    for role, assigned in team_items:
        if assigned == model:
            return role
    return ""


def _role_model(t: store.Task, role: str) -> str | None:
    """Model assigned to role in t.team, or None when unassigned."""
    if not isinstance(t.team, dict):
        return None
    v = t.team.get(role)
    return v if isinstance(v, str) and v else None


def _recast_who(raw_who: list[str], step_start: float, evs: list[events.Event], t: store.Task) -> list[str]:
    """Apply successful model_unavailable recasts recorded at or after step_start."""
    who: list[str] = list(dict.fromkeys(raw_who))
    for e in evs:
        if e.type != "model_unavailable" or e.ts < step_start:
            continue
        p = e.payload if isinstance(e.payload, dict) else {}
        if not p.get("replaced"):
            continue
        old = p.get("model")
        if not isinstance(old, str) or old not in who:
            continue
        role = p.get("role")
        cast = p.get("cast") if isinstance(p.get("cast"), dict) else {}
        new = cast.get(role) if isinstance(role, str) else None
        if not new and isinstance(role, str) and isinstance(t.team, dict):
            new = t.team.get(role)
        idx = who.index(old)
        if isinstance(new, str) and new:
            if new in who:
                who.pop(idx)
            else:
                who[idx] = new
        else:
            who.pop(idx)
    return who


def _chief_chat_state() -> tuple[str, float]:
    """Return ('live', earliest_started), ('interrupted', latest_started), or ('none', 0.0)."""
    if not (chatlog.state_dir() / "chat.db").is_file():
        return "none", 0.0
    try:
        view = chatlog.ChatLog("main").view()
    except Exception:
        return "none", 0.0
    chief_turns = [turn for turn in view.turns.values() if turn.get("bot") == "chief"]
    if not chief_turns:
        return "none", 0.0
    live = [turn for turn in chief_turns
            if turn.get("state") == chatlog.RUNNING and turn.get("id") not in view.interrupted]
    if live:
        return "live", float(min(turn["started"] for turn in live))
    latest = max(chief_turns, key=lambda turn: turn["started"])
    if latest.get("id") in view.interrupted:
        return "interrupted", float(latest["started"])
    return "none", 0.0


def rows(now: float | None = None) -> list[Row]:
    """Build the current state rows for every agent (models, chief, person, and chat turns)."""
    now = time.time() if now is None else now
    tasks = _load_tasks()
    resumed = {t.resumed_from for t in tasks if t.resumed_from}
    result: list[Row] = []

    for t in tasks:
        try:
            evs = events.for_task(t.id)
        except Exception:
            continue
        pid_alive = store.pid_alive(t.pid)

        if t.status.value == "running" and pid_alive:
            steps = board.timeline(t, evs)
            active = next((s for s in reversed(steps) if s.state == board.ACTIVE), None)
            team_items = _team_items(t)
            team_models = list(dict.fromkeys(model for _, model in team_items))
            if active is None:
                for model in team_models:
                    result.append(Row(agent=model, role=_role_of(team_items, model), state=WAITING,
                                      task=t.id, why="", since=t.created))
                continue

            working_models: set[str] = set()
            raw_who = [m for m in active.who if isinstance(m, str) and m]
            if raw_who:
                for model in _recast_who(raw_who, active.start, evs, t):
                    working_models.add(model)
                    result.append(Row(agent=model, role=_role_of(team_items, model), state=WORKING,
                                      task=t.id, why=active.name, since=active.start))
            else:
                role = _STEP_ROLE.get(active.kind)
                model = _role_model(t, role) if role else None
                if role and model is not None:
                    working_models.add(model)
                    result.append(Row(agent=model, role=role, state=WORKING,
                                      task=t.id, why=active.name, since=active.start))

            for model in team_models:
                if model not in working_models:
                    result.append(Row(agent=model, role=_role_of(team_items, model), state=WAITING,
                                      task=t.id, why=active.name, since=active.start))
            continue

        if t.id in resumed:
            continue
        if t.status.value == "needs_human" and t.stop_reason == "held":
            continue
        assessment = decide.assess(t.status.value, t.stop_reason, t.rounds, pid_alive)
        owner = assessment.owner
        if owner == "architect":
            arch = _role_model(t, "architect")
            agent = arch if arch is not None else "chief"
            result.append(Row(agent=agent, role="architect", state=OWES,
                              task=t.id, why=assessment.state, since=t.updated))
        elif owner == "chief":
            result.append(Row(agent="chief", role="chief", state=OWES,
                              task=t.id, why=assessment.state, since=t.updated))
        elif owner == "person":
            result.append(Row(agent="person", role="person", state=OWES,
                              task=t.id, why=assessment.state, since=t.updated))

    for model, until in task.resting(now).items():
        iso = datetime.fromtimestamp(until, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        result.append(Row(agent=model, role="", state=RESTING, task="", why=f"until {iso}", since=now))

    seen_agents = {r.agent for r in result}
    for name in registry.load():
        if name not in seen_agents:
            result.append(Row(agent=name, role="", state=IDLE, task="", why="", since=0.0))

    chief_owes = any(r.agent == "chief" and r.state == OWES for r in result)
    person_owes = any(r.agent == "person" and r.state == OWES for r in result)
    chat_state, chat_ts = _chief_chat_state()
    if chief_owes:
        if chat_state == "live":
            result.append(Row(agent="chat", role="chief", state=WORKING, task="", why="chief turn", since=chat_ts))
        elif chat_state == "interrupted":
            result.append(Row(agent="chat-interrupted", role="chief", state=IDLE, task="",
                              why="chat interrupted", since=chat_ts))
    else:
        if chat_state == "live":
            result.append(Row(agent="chief", role="chief", state=WORKING, task="", why="chat", since=chat_ts))
        elif chat_state == "interrupted":
            result.append(Row(agent="chief", role="chief", state=IDLE, task="",
                              why="chat interrupted", since=chat_ts))
        else:
            result.append(Row(agent="chief", role="chief", state=IDLE, task="", why="", since=0.0))

    if not person_owes:
        result.append(Row(agent="person", role="person", state=IDLE, task="", why="", since=0.0))

    result.sort(key=lambda r: (_STATE_ORDER.get(r.state, 99), r.agent, r.task))
    return result


def _state_label(state: str) -> str:
    return {
        WORKING: say("working"),
        WAITING: say("waiting"),
        OWES: say("owes"),
        RESTING: say("resting"),
        IDLE: say("idle"),
    }.get(state, state)


def lines(rows: Sequence[Row]) -> list[str]:
    """Format rows as aligned columns with a header line."""
    headers = (say("State"), say("Agent"), say("Role"), say("Task"), say("Why"))
    table = [headers, *((_state_label(r.state), r.agent, r.role, r.task, r.why) for r in rows)]
    widths = [max(len(row[i]) for row in table) for i in range(4)]
    out: list[str] = []
    for row in table:
        cols = [row[i].ljust(widths[i]) for i in range(4)]
        out.append("  ".join((*cols, row[4])).rstrip())
    return out
