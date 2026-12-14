"""Learners (roadmap adaptive/S2, D-0044): tunables that move with the event log, each change audited with its
evidence through `tunables.learn`.

A finished agent call runs from a `step` event of an agent kind to that kind's outcome event of the same task,
with no other `step` in between; a call that ended in `stopped`, another step or nothing is not a sample.
  agent_timeout_s  p95 * 1.5 of every finished agent call (the timeout of every role's calls)
  mentor_after_s   p75 of the finished implement calls (the mentor cuts implement calls)
A quantile is `sorted(d)[min(n - 1, int(q * n))]`. A value moves only when, clamped to its rail, it differs from
the current one by more than 10%.
"""

from __future__ import annotations

from . import events, store, tunables

OUTCOME = {"implement": "implemented", "contract": "contract_reviewed", "architect": "spec_amended",
           "intent": "intent_reviewed", "review": "reviewed"}
MOVED = ": moved "  # a line of `run` that names a change contains this


def durations(now: float) -> dict[str, list[float]]:
    """Kind -> wall times (s) of the finished agent calls that started within the last 14 days."""
    since = now - 14 * 86400
    out: dict[str, list[float]] = {}
    for t in store.all_tasks():
        open_kind, start = None, 0.0
        for e in events.for_task(t.id):
            if e.type == "step":
                kind = e.payload.get("kind")
                open_kind, start = (kind, e.ts) if kind in OUTCOME and e.ts >= since else (None, 0.0)
            elif e.type == "stopped":
                open_kind = None
            elif open_kind is not None and e.type == OUTCOME[open_kind]:
                out.setdefault(open_kind, []).append(e.ts - start)
                open_kind = None
    return out


def _quantile(d: list[float], q: float) -> float:
    s = sorted(d)
    return s[min(len(s) - 1, int(q * len(s)))]


def _clamped(name: str, v: float) -> float:
    t = tunables.REGISTRY[name]
    lo, hi = t.rail
    v = min(max(float(v), lo), hi)
    return float(round(v)) if t.integer else v


def _one(name: str, samples: list[float], q: float, factor: float, what: str, dry_run: bool, now: float) -> str:
    t = tunables.REGISTRY[name]
    n = len(samples)
    if n < t.min_samples:
        return f"{name}: unchanged ({n} {what} in 14 days, {t.min_samples} needed)"
    x = _quantile(samples, q)
    new, old = _clamped(name, x * factor), tunables.value(name)
    evidence = f"p{round(q * 100)} of {n} {what} in 14 days: {round(x)} s"
    if abs(new - old) <= 0.1 * old:
        return f"{name}: unchanged at {old} ({evidence}; {new:g} is within 10%)"
    if dry_run:
        return f"{name}: would move {old} -> {new:g} ({evidence})"
    try:
        v = tunables.learn(name, x * factor, evidence, n, now=now)
    except ValueError as e:
        return f"{name}: unchanged ({e})"
    return f"{name}{MOVED}{old} -> {v:g} ({evidence})"


def run(now: float, dry_run: bool = False) -> list[str]:
    """One line per tunable: moved, or why not. With `dry_run` nothing is learned."""
    d = durations(now)
    calls = [s for kind in OUTCOME for s in d.get(kind, [])]
    return [_one("agent_timeout_s", calls, 0.95, 1.5, "finished agent calls", dry_run, now),
            _one("mentor_after_s", d.get("implement", []), 0.75, 1.0, "finished implement calls", dry_run, now)]
