"""Decisions as pure functions of recorded facts (no I/O): what the loop does next, and how a task stands.

Exists because the implementer can loop without converging: on 2026-12-09 two tasks spent all rounds while the
reviewers' blocking findings went 14 -> 11 and 3 -> 4 -> 3. Stopping early saves a round and keeps the work.
"""

from __future__ import annotations

from dataclasses import dataclass

from agentkit.text import msg

MERGE, NEXT_ROUND, STOP = "merge", "next_round", "stop"


@dataclass(frozen=True)
class Decision:
    action: str          # MERGE | NEXT_ROUND | STOP
    reason: str          # machine-readable: approved, max_rounds, no_progress, verify_failed, no_changes, ...
    detail: str = ""


def blocking_count(rnd: dict) -> int | None:
    """Blocking findings of a reviewed round; None when the round never reached review."""
    review = rnd.get("review")
    if not isinstance(review, dict):
        return None
    return sum(1 for f in review.get("findings", []) if f.get("severity") == "blocking")


def after_round(rounds: list[dict], max_rounds: int) -> Decision:
    """Called after each round. `rounds` are the task's rounds so far (the last one just finished)."""
    if not rounds:
        raise ValueError("after_round needs at least one round")
    last, n = rounds[-1], len(rounds)
    outcome = last.get("outcome")
    if outcome == "approve":
        return Decision(MERGE, "approved")
    reason = {"no changes": "no_changes", "verify failed": "verify_failed"}.get(outcome, "changes_requested")
    if n >= max_rounds:
        return Decision(STOP, "max_rounds", f"no clean review after {max_rounds} rounds")
    cur = blocking_count(last)
    prev = next((c for c in (blocking_count(r) for r in reversed(rounds[:-1])) if c is not None), None)
    if cur is None or not prev:
        return Decision(NEXT_ROUND, reason)
    statuses = [p.get("status") for p in (last.get("review") or {}).get("previous", [])]
    if statuses:
        # Reviewers said which earlier findings are fixed: progress is fixing them, even if the fix surfaced
        # something new (a count comparison stopped such a task on 2026-12-09). Stop only when none was fixed.
        if "fixed" in statuses:
            return Decision(NEXT_ROUND, reason)
        return Decision(STOP, "not_fixed", f"none of the {prev} blocking finding(s) of the previous round was fixed")
    if cur >= prev:  # reviewers gave no per-finding status: fall back to the count
        return Decision(STOP, "no_progress",
                        f"blocking findings did not decrease ({prev} -> {cur}); revise or split the spec")
    return Decision(NEXT_ROUND, reason)


def open_blocking(rnd: dict) -> list[dict]:
    return [f for f in (rnd.get("review") or {}).get("findings", []) if f.get("severity") == "blocking"]


# ---------------------------------------------------------------- overall assessment (for people)

# States with a next step for people (text: decide.next.<state> in the message catalog).
NEXT_STEP_STATES = ("running", "stale", "needs_human", "contract_rejected", "not_fixed", "no_progress", "max_rounds",
                    "timeout", "output_cap", "interrupted", "agent_error", "gate_failure", "merged", "discarded", "error")


@dataclass(frozen=True)
class Assessment:
    state: str           # one of NEXT_STEP_STATES
    next_step_ja: str
    rounds: int
    blocking_trend: tuple[int, ...]


def assess(status: str, stop_reason: str | None, rounds: list[dict], pid_alive: bool) -> Assessment:
    if status == "running":
        state = "running" if pid_alive else "stale"
    elif status in ("escalated", "error") and stop_reason:
        state = stop_reason if stop_reason in NEXT_STEP_STATES else status
    else:
        state = status if status in NEXT_STEP_STATES else "error"
    trend = tuple(c for c in (blocking_count(r) for r in rounds) if c is not None)
    return Assessment(state, msg(f"decide.next.{state}"), len(rounds), trend)
