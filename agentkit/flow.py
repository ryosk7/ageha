"""The work's flow, measured from the event log (roadmap adaptive/S4): lead time per merged task, time per
phase (`step` kind), send-backs, and the phase that holds the most time. The wait for the person (from
`needs_human` to `approved`) is counted on its own as `waiting_human`, never as a phase's time. Read-only.
"""

from __future__ import annotations

import math
import statistics

from . import events

WAITING_HUMAN = "waiting_human"


def phases(evs: list[events.Event]) -> dict[str, float]:
    """Seconds per `step` kind, plus `waiting_human`. A phase runs from its `step` to the next `step`, `merged`,
    `stopped` or `needs_human` (the last open one ends at the task's last event); after `approved` no phase is
    open until the next `step`. A wait runs from `needs_human` to the next `approved`, `step`, `merged` or
    `stopped`, or to the task's last event."""
    out: dict[str, float] = {}
    kind: str | None = None
    since = 0.0
    wait: float | None = None

    def add(key: str, start: float, end: float) -> None:
        out[key] = out.get(key, 0.0) + max(0.0, end - start)

    for e in evs:
        if e.type not in ("step", "merged", "stopped", "needs_human", "approved"):
            continue
        if kind is not None:
            add(kind, since, e.ts)
            kind = None
        if e.type == "needs_human":
            if wait is None:
                wait = e.ts
            continue
        if wait is not None:
            add(WAITING_HUMAN, wait, e.ts)
            wait = None
        if e.type == "step":
            kind, since = str(e.payload.get("kind")), e.ts
    if evs:
        last = evs[-1].ts
        if kind is not None:
            add(kind, since, last)
        if wait is not None:
            add(WAITING_HUMAN, wait, last)
    return out


def _p90(xs: list[float]) -> float:
    s = sorted(xs)
    return s[max(0, math.ceil(0.9 * len(s)) - 1)] if s else 0


def _first(evs: list[events.Event], type_: str) -> events.Event | None:
    return next((e for e in evs if e.type == type_), None)


def summary(tasks: list, since: float) -> dict:
    """Flow numbers over the tasks (store.Task records) whose `task_started` is at or after `since`."""
    merged = 0
    stopped: dict[str, int] = {}
    leads: list[float] = []
    rounds: list[int] = []
    phase_s: dict[str, float] = {}
    waiting = 0.0
    send_backs = 0
    for t in tasks:
        evs = events.for_task(t.id)
        started = _first(evs, "task_started")
        if started is None or started.ts < since:
            continue
        for e in evs:
            if e.type == "stopped":
                reason = str(e.payload.get("reason"))
                stopped[reason] = stopped.get(reason, 0) + 1
            elif e.type == "contract_reviewed" and e.payload.get("agree") is False:
                send_backs += 1
            elif e.type == "reviewed" and (e.payload.get("blocking") or 0) > 0:
                send_backs += 1
        done = _first(evs, "merged")
        if done is not None:
            merged += 1
            leads.append(done.ts - (_first(evs, "queued") or started).ts)
            rounds.append(len(t.rounds))
        for k, s in phases(evs).items():
            if k == WAITING_HUMAN:
                waiting += s
            else:
                phase_s[k] = phase_s.get(k, 0.0) + s
    total = sum(phase_s.values())
    return {
        "merged": merged,
        "stopped": stopped,
        "lead_time_s": {"median": statistics.median(leads) if leads else 0, "p90": _p90(leads)},
        "phase_s": phase_s,
        "phase_share": {k: (s / total if total else 0) for k, s in phase_s.items()},
        "waiting_human_s": waiting,
        "bottleneck": max(phase_s, key=lambda k: phase_s[k]) if phase_s else None,
        "send_backs": send_backs,
        "rounds_per_merged": statistics.median(rounds) if rounds else 0,
    }


def _dur(s: float) -> str:
    if s >= 3600:
        return f"{s / 3600:.1f}h"
    if s >= 60:
        return f"{s / 60:.0f}m"
    return f"{s:.0f}s"


def lines(sm: dict, days: float) -> list[str]:
    stops = ", ".join(f"{r} {n}" for r, n in sorted(sm["stopped"].items())) or "none"
    out = [f"last {days:g} days: merged {sm['merged']}, stopped {sum(sm['stopped'].values())} ({stops})",
           f"lead time: median {_dur(sm['lead_time_s']['median'])}, p90 {_dur(sm['lead_time_s']['p90'])}; "
           f"rounds per merged task {sm['rounds_per_merged']:g}; send-backs {sm['send_backs']}"]
    for k in sorted(sm["phase_s"], key=lambda k: -sm["phase_s"][k]):
        out.append(f"  {k:<12} {sm['phase_share'][k]:6.1%}  {_dur(sm['phase_s'][k])}")
    out.append(f"bottleneck: {sm['bottleneck'] or 'none'}")
    out.append(f"waiting for the person: {_dur(sm['waiting_human_s'])}")
    return out
