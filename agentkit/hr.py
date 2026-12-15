"""HR (roadmap team/S4, D-0050): measures each reviewer's missed findings and proposes, never changes, the cast.

A chance is a `reviewed` event with two or more reviewers in which some reviewer had a `blocking` finding: each
reviewer of that event gets a chance, and those with no blocking finding of their own also get a miss. Reviewer
names are keyed as recorded (a second session `name#2` is its own row). Findings downgraded to `minor` before
the event was written are not blocking and give no chance.
"""

from __future__ import annotations

from . import events, issues, tunables


def missed(now: float, days: int = 14) -> dict[str, tuple[int, int]]:
    """Per reviewer name, (missed, chances) over the `reviewed` events of the last `days` days."""
    since = now - days * 86400
    counts: dict[str, list[int]] = {}
    for task_id in events.task_ids():
        for e in events.for_task(task_id):
            if e.type != "reviewed" or e.ts < since:
                continue
            reviewers = e.payload.get("reviewers") or []
            if len(reviewers) < 2:
                continue
            found = {f.get("reviewer") for f in e.payload.get("findings") or [] if f.get("severity") == "blocking"}
            if not found:
                continue
            for name in reviewers:
                c = counts.setdefault(name, [0, 0])
                c[1] += 1
                c[0] += name not in found
    return {name: (m, c) for name, (m, c) in sorted(counts.items())}


def _named(now: float) -> list[tuple[str, str]]:
    least = tunables.value("calibration_min_blocking")
    return [(name, f"{name} missed {m} of {c} blocking findings other reviewers found in 14 days; "
                   "propose another model for the review role")
            for name, (m, c) in missed(now).items() if c >= least and m / c > 0.5]


def proposals(now: float) -> list[str]:
    """One line per reviewer with enough chances that missed more than half of them."""
    return [line for _, line in _named(now)]


def run(now: float, act: bool) -> list[str]:
    """The proposals; with `act`, each is filed in the issue store (one open issue per reviewer, by its key)."""
    named = _named(now)
    if act:
        for name, line in named:
            issues.file(title=line[:100], body=line, kind="hr_proposal", filed_by="hr", key=f"hr:review:{name}")
    return [line for _, line in named]
