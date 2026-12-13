"""When the order of roadmaps, steps and queued tasks is due for a review, and the record of each review (D-0058).

A review is due at set moments the event log records (a roadmap step merges, a task stops twice or runs out of
time, a model goes out of service) and when a decision file is new. store.ROOT/priority.json keeps each review
with its reason and how far it covered, so the next `due` lists only what came after.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from pathlib import Path

from . import events, store, tunables

DECISION_FILE = re.compile(r"^[DP]-[0-9]{4}\.md$")


def path() -> Path:
    return store.ROOT / "priority.json"


def reviews() -> list[dict]:
    f = path()
    return json.loads(f.read_text()) if f.is_file() else []


def cursor() -> float:
    return max((r["covered_until"] for r in reviews()), default=0.0)


def decision_cursor(d: Path) -> float:
    key = str(d.resolve())
    return max((r["decisions_until"][key] for r in reviews() if key in r.get("decisions_until", {})), default=0.0)


def _chain(task_id: str) -> list[str]:
    """The task and the tasks it was resumed from, followed while they load."""
    out = [task_id]
    while True:
        try:
            prev = store.load(out[-1]).resumed_from
        except KeyError:
            return out
        if not prev or prev in out:
            return out
        out.append(prev)


def _roadmap(task_id: str) -> str | None:
    try:
        return store.load(task_id).context.get("roadmap")
    except KeyError:
        return None


def due(now: float, decision_dirs: list[Path]) -> tuple[list[str], float, dict[str, float]]:
    since = cursor()
    by_task = {tid: events.for_task(tid) for tid in events.task_ids()}
    new = sorted((e for evs in by_task.values() for e in evs if e.ts > since), key=lambda e: (e.ts, e.task_id, e.seq))
    used = [since]
    merged, stopped, models = [], [], {}
    for e in new:
        if e.type == "merged" and (roadmap := _roadmap(e.task_id)):
            merged.append(f"step merged: {roadmap} ({store.short_id(e.task_id)})")
            used.append(e.ts)
        elif e.type == "stopped" and e.payload.get("reason") == "timeout":
            stopped.append(f"task ran out of time: {store.short_id(e.task_id)}")
            used.append(e.ts)
        elif e.type == "stopped":
            earlier = sorted(((x.ts, x.task_id, x.seq) for tid in _chain(e.task_id) for x in by_task.get(tid, [])
                              if x.type == "stopped" and x.ts <= e.ts))
            if len(earlier) >= 2 and earlier[1] == (e.ts, e.task_id, e.seq):
                stopped.append(f"task stopped twice: {store.short_id(e.task_id)}")
                used.append(e.ts)
        elif e.type == "model_unavailable":
            if e.payload.get("model"):
                models.setdefault(e.payload["model"], None)
            used.append(e.ts)
    lines = merged + stopped + [f"model out of service: {m}" for m in models]
    decisions_until = {}
    for d in decision_dirs:
        if str(d.resolve()) in decisions_until:  # the same directory reached by two paths is read once
            continue
        start = decision_cursor(d)
        files = sorted((f.stat().st_mtime, f.stem) for f in d.iterdir()
                       if DECISION_FILE.fullmatch(f.name) and f.is_file() and not f.is_symlink()
                       and f.stat().st_mtime > start)
        lines += [f"new decision: {stem}" for _, stem in files]
        decisions_until[str(d.resolve())] = max([start, *(m for m, _ in files)])
    return lines, max(used), decisions_until


def daily(now: float) -> list[str]:
    """The daily moment: due when no review is recorded or the last one is older than `priority_daily_s`."""
    past = reviews()
    return ["daily"] if not past or now - past[-1]["at"] > tunables.value("priority_daily_s") else []


def record(reason: str, moments: list[str], covered_until: float, decisions_until: dict[str, float],
           now: float) -> None:
    """Append a review; an exclusive flock on a fresh open of priority.lock keeps overlapping records apart."""
    f = path()
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(store.ROOT / "priority.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            entries = reviews() + [{"at": now, "covered_until": covered_until, "decisions_until": decisions_until,
                                    "reason": reason, "moments": moments}]
            fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=f".priority-{os.getpid()}-")
            with os.fdopen(fd, "w") as out:
                json.dump(entries, out, indent=2, ensure_ascii=False)
            os.replace(tmp, f)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
