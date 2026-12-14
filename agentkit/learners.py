"""Learners (roadmap adaptive/S2, D-0044): tunables that move with the event log, each change audited with its
evidence through `tunables.learn`.

A finished agent call runs from a `step` event of an agent kind to that kind's outcome event of the same task,
with no other `step` in between; a call that ended in `stopped`, another step or nothing is not a sample.
  agent_timeout_s  p95 * 1.5 of every finished agent call (the timeout of every role's calls)
  mentor_after_s   p75 of the finished implement calls (the mentor cuts implement calls)
  verify_timeout_s p95 * 2 of the finished verifications (`_verifications`; one value for every model; no line
                   from `run` when there is none)
The values are one per tunable, so they fit the slowest model: the calls are grouped by the model names of their
`step` event (`who`; a call with several names counts for each, so a review step credits its whole wall time to
every reviewer, which only pushes the value up; a step without names joins one unnamed group), the statistic is
taken per group with at least the tunable's `min_samples` calls, and the largest is learned with that group's count.
A quantile is `sorted(d)[min(n - 1, int(q * n))]`. A value moves only when, clamped to its rail, it differs from
the current one by more than 10%.

The task limits learn from the tasks with status merged whose `merged` event lies in the 14 days, one group each
(they do not depend on the model), rounded up to an integer before the 10% rule; no line from `run` without samples:
  round_rail          p95 * 2 of the `implemented` events after the task's last `spec_amended` (the rounds of
                      the revision that merged, the quantity the rail limits)
  spec_max_lines      p90 * 1.25 of the body lines of the task's spec.md (a spec that does not parse is skipped)
  spec_max_guarantees p90 * 1.25 of its guarantees
These samples are capped by the current limits (a task over the rail escalates, a spec over a size limit is
refused), so the values rise only through the factor; when every recent task merges in one round, round_rail falls
to 2, its rail minimum.

  risk_diff_lines     p10 of the `diff_lines` of the `reviewed` events in the 14 days whose extra review ran for a
                      reason other than `diff size:` or `ran in an earlier round` (independent of the current limit,
                      so the value can fall as well as rise) and found a blocking issue from a reviewer that is neither
                      the primary (the first of `reviewers`) nor its second session (`#2`); no line without samples.
                      Under `extra_review_when=always`, rounds over the limit record only `diff size:` and are no
                      samples, so in that mode the value can only fall (a later task may record the run mode).

`revert` (`ageha learn --revert NAME`) moves a tunable back to its value before its last change, audited like any
change; for 14 days after a revert, the sample window, `run` holds that tunable, so it is not re-learned from the
samples the person rejected. `history` (`ageha learn --history`) lists every audited change with its evidence.
"""

from __future__ import annotations

import math
import time

from . import events, spec, store, tunables

OUTCOME = {"implement": "implemented", "contract": "contract_reviewed", "architect": "spec_amended",
           "intent": "intent_reviewed", "review": "reviewed"}
MOVED = ": moved "  # a line of `run` that names a change contains this
REVERT = "revert of the change at"  # the evidence of a revert starts with this


UNNAMED = "(no model)"  # the group of calls whose step event names no model


def _calls(now: float) -> list[tuple[str, list[str], float]]:
    """(kind, model names, wall time in s) of the finished agent calls that started within the last 14 days."""
    since = now - 14 * 86400
    out: list[tuple[str, list[str], float]] = []
    for t in store.all_tasks():
        open_kind, who, start = None, [UNNAMED], 0.0
        for e in events.for_task(t.id):
            if e.type == "step":
                kind = e.payload.get("kind")
                open_kind, start = (kind, e.ts) if kind in OUTCOME and e.ts >= since else (None, 0.0)
                who = list(dict.fromkeys(e.payload.get("who") or [])) or [UNNAMED]
            elif e.type == "stopped":
                open_kind = None
            elif open_kind is not None and e.type == OUTCOME[open_kind]:
                out.append((open_kind, who, e.ts - start))
                open_kind = None
    return out


def durations(now: float) -> dict[str, list[float]]:
    """Kind -> wall times (s) of the finished agent calls that started within the last 14 days."""
    out: dict[str, list[float]] = {}
    for kind, _, d in _calls(now):
        out.setdefault(kind, []).append(d)
    return out


NOT_VERIFY = {"acceptance", "tests on the original code", "mutation testing"}  # `verified` labels of other checks


def _verifications(now: float) -> list[float]:
    """Wall times (s) of the finished verifications that started within the last 14 days: a `step` of kind verify
    to the first `verified` after it; no sample when another `step`, a `stopped` or an `environment_repaired` comes
    in between, or when that `verified` is another check's or a verification cut off by the timeout."""
    since = now - 14 * 86400
    out: list[float] = []
    for t in store.all_tasks():
        start = None
        for e in events.for_task(t.id):
            if e.type == "step":
                start = e.ts if e.payload.get("kind") == "verify" and e.ts >= since else None
            elif e.type in ("stopped", "environment_repaired"):
                start = None
            elif start is not None and e.type == "verified":
                if e.payload.get("label") not in NOT_VERIFY and "timed out" not in str(e.payload.get("summary", "")):
                    out.append(e.ts - start)
                start = None
    return out


def _merged(now: float) -> tuple[list[float], list[float], list[float]]:
    """Rounds of the last revision, spec body lines and spec guarantees of the tasks with status merged whose
    `merged` event lies within the last 14 days (lines and guarantees only of a spec.md that parses)."""
    since = now - 14 * 86400
    rounds: list[float] = []
    lines: list[float] = []
    guarantees: list[float] = []
    for t in store.all_tasks():
        if t.status is not store.Status.MERGED:
            continue
        n, merged = 0, False
        for e in events.for_task(t.id):
            if e.type == "implemented":
                n += 1
            elif e.type == "spec_amended":
                n = 0
            elif e.type == "merged":
                merged = e.ts >= since
        if not merged:
            continue
        rounds.append(n)
        try:
            s = spec.parse((t.dir / "spec.md").read_text())
        except (OSError, ValueError):  # SpecError is a ValueError
            continue
        lines.append(len(s.body.splitlines()))
        guarantees.append(len(s.guarantees))
    return rounds, lines, guarantees


def _limit_reason(r) -> bool:
    """An extra-review reason that depends on risk_diff_lines: the size limit itself, or a round continuing one."""
    return str(r).startswith("diff size:") or r == "ran in an earlier round"


def _extra_blocking_diffs(now: float) -> list[float]:
    """`diff_lines` of the `reviewed` events within the last 14 days whose extra review ran for a reason
    independent of risk_diff_lines and that carry a blocking finding of an extra reviewer (not the primary, the
    first of `reviewers`, nor its second session `<name>#2`)."""
    since = now - 14 * 86400
    out: list[float] = []
    for t in store.all_tasks():
        for e in events.for_task(t.id):
            p = e.payload
            if e.type != "reviewed" or e.ts < since or type(p.get("diff_lines")) is not int:
                continue
            extra = p.get("extra_review")
            if not (isinstance(extra, dict) and extra.get("ran")
                    and any(not _limit_reason(r) for r in extra.get("reasons") or [])):
                continue
            primary = (p.get("reviewers") or [None])[0]
            if any(f.get("severity") == "blocking" and f.get("reviewer") not in (None, primary)
                   and not str(f.get("reviewer")).endswith("#2") for f in p.get("findings") or []):
                out.append(p["diff_lines"])
    return out


def _by_model(calls: list[tuple[str, list[str], float]], kinds: tuple[str, ...]) -> dict[str, list[float]]:
    """Model name -> wall times of the `calls` of `kinds`; a call counts for each name of its step."""
    out: dict[str, list[float]] = {}
    for kind, who, d in calls:
        if kind in kinds:
            for m in who:
                out.setdefault(m, []).append(d)
    return out


def _quantile(d: list[float], q: float) -> float:
    s = sorted(d)
    return s[min(len(s) - 1, int(q * len(s)))]


def _clamped(name: str, v: float) -> float:
    t = tunables.REGISTRY[name]
    lo, hi = t.rail
    v = min(max(float(v), lo), hi)
    return float(round(v)) if t.integer else v


def _utc(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts))


def _line(e: dict) -> str:
    """One audited change: `<UTC time> <name>: <old> -> <new> (<samples> samples; <evidence>)`."""
    return (f"{_utc(e.get('at', 0))} {e.get('name')}: {e.get('old')} -> {e.get('new')} "
            f"({e.get('samples')} samples; {e.get('evidence')})")


def history(name: str | None = None) -> list[str]:
    """One line per audited change, oldest first (of one tunable when `name` is given; ValueError if unknown)."""
    if name is not None and name not in tunables.REGISTRY:
        raise ValueError(f"{name}: no such tunable")
    return [_line(e) for e in tunables.audit(name)]


def revert(name: str, now: float | None = None) -> str:
    """Move `name` back to its value before its last audited change; the revert is audited too, so a second
    revert goes forward again. Returns the history line of the revert. ValueError on an unknown name or none."""
    if name not in tunables.REGISTRY:
        raise ValueError(f"{name}: no such tunable")
    entries = tunables.audit(name)
    if not entries:
        raise ValueError(f"{name}: no learned change to revert")
    last = entries[-1]
    tunables.learn(name, last["old"], f"{REVERT} {_utc(last['at'])}: {last['evidence']}",
                   samples=tunables.REGISTRY[name].min_samples, now=now)
    return _line(tunables.audit(name)[-1])


def _one(name: str, groups: dict[str, list[float]], q: float, factor: float, what: str, dry_run: bool,
         now: float, unit: str = " s", ceil: bool = False) -> str:
    """One line for `name`: the `q` quantile of the largest group times `factor` (rounded up with `ceil`)."""
    t = tunables.REGISTRY[name]
    last = (tunables.audit(name) or [{}])[-1]  # a revert holds the tunable for the 14 days of the sample window
    if str(last.get("evidence", "")).startswith(REVERT) and last.get("at", 0) > now - 14 * 86400:
        return (f"{name}: unchanged at {tunables.value(name)} (reverted at {_utc(last['at'])}; "
                f"held until {_utc(last['at'] + 14 * 86400)})")
    enough = {m: _quantile(s, q) for m, s in sorted(groups.items()) if len(s) >= t.min_samples}
    if not enough:
        n = max((len(s) for s in groups.values()), default=0)
        return f"{name}: unchanged ({n} {what} in 14 days, {t.min_samples} needed)"
    model = max(enough, key=lambda m: enough[m])
    x, n = enough[model], len(groups[model])
    asked = math.ceil(x * factor) if ceil else x * factor
    new, old = _clamped(name, asked), tunables.value(name)
    if len(enough) == 1:
        evidence = f"p{round(q * 100)} of {n} {what} in 14 days: {round(x)}{unit}"
    else:
        evidence = (f"p{round(q * 100)} of {n} {what} of {model} in 14 days: {round(x)}{unit}; "
                    f"the largest of {len(enough)} models")
    if abs(new - old) <= 0.1 * old:
        return f"{name}: unchanged at {old} ({evidence}; {new:g} is within 10%)"
    if dry_run:
        return f"{name}: would move {old} -> {new:g} ({evidence})"
    try:
        v = tunables.learn(name, asked, evidence, n, now=now)
    except ValueError as e:
        return f"{name}: unchanged ({e})"
    return f"{name}{MOVED}{old} -> {v:g} ({evidence})"


def run(now: float, dry_run: bool = False) -> list[str]:
    """One line per tunable: moved, or why not. With `dry_run` nothing is learned."""
    calls, verifications = _calls(now), _verifications(now)
    lines = [_one("agent_timeout_s", _by_model(calls, tuple(OUTCOME)), 0.95, 1.5, "finished agent calls", dry_run,
                  now),
             _one("mentor_after_s", _by_model(calls, ("implement",)), 0.75, 1.0, "finished implement calls", dry_run,
                  now)]
    if verifications:  # no line when no verification finished in the window
        lines.append(_one("verify_timeout_s", {"verify": verifications}, 0.95, 2.0, "finished verifications",
                          dry_run, now))
    rounds, spec_lines, guarantees = _merged(now)
    for name, d, q, factor, unit in (("round_rail", rounds, 0.95, 2.0, " rounds"),
                                     ("spec_max_lines", spec_lines, 0.90, 1.25, " body lines"),
                                     ("spec_max_guarantees", guarantees, 0.90, 1.25, " guarantees")):
        if d:  # no line when no merged task gave a sample
            lines.append(_one(name, {"merged": d}, q, factor, "merged tasks", dry_run, now, unit=unit, ceil=True))
    diffs = _extra_blocking_diffs(now)
    if diffs:  # no line when no extra review found a blocking issue in the window
        lines.append(_one("risk_diff_lines", {"extra": diffs}, 0.10, 1.0, "diffs with an extra reviewer's blocking "
                          "finding", dry_run, now, unit=" lines"))
    return lines
