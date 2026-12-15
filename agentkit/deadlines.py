"""Deadlines for running tasks, learned from how long similar merged tasks took (roadmap team/S8, D-0052).

A merged task's lead time runs from its first event to its `merged` event. Tasks are similar when their specs name
the same roadmap (the part of `roadmap:` before `/`; none or an unreadable spec: group ""); every task also counts
in group "*". A running task's deadline is its first event plus `deadline_margin` times the p90 (nearest rank,
flow._p90) of its group, or of "*" when its group has fewer than `deadline_min_samples` lead times. The window,
the margin and the sample minimum are tunables (agentkit/tunables.py, D-0044). Read-only.
"""

from __future__ import annotations

from . import events, spec, store, tunables
from .flow import _p90

ALL = "*"


def _group(t: store.Task) -> str:
    try:
        ref = spec.parse((t.dir / "spec.md").read_text()).roadmap
    except (OSError, spec.SpecError):
        return ""
    return ref.split("/", 1)[0]


def lead_times(now: float) -> dict[str, list[float]]:
    """Seconds from first event to `merged` for every task merged within `deadline_window_s` before `now`, by
    roadmap name."""
    since = now - tunables.value("deadline_window_s")
    out: dict[str, list[float]] = {}
    for t in store.all_tasks():
        evs = events.for_task(t.id)
        merged = next((e for e in evs if e.type == "merged"), None)
        if merged is None or merged.ts < since:
            continue
        lead = merged.ts - evs[0].ts
        for g in {_group(t), ALL}:
            out.setdefault(g, []).append(lead)
    return out


def deadline(t: store.Task, now: float, times: dict[str, list[float]]) -> float | None:
    """The time `t` should be done by, or None when there are fewer than `deadline_min_samples` lead times in all."""
    least = tunables.value("deadline_min_samples")
    xs = times.get(_group(t), [])
    if len(xs) < least:
        xs = times.get(ALL, [])
        if len(xs) < least:
            return None
    evs = events.for_task(t.id)
    first = evs[0].ts if evs else t.created
    return first + tunables.value("deadline_margin") * _p90(xs)
