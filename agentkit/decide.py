"""Decisions as pure functions of recorded facts (no I/O): what the loop does next, and how a task stands.

Exists because the implementer can loop without converging: on 2026-12-09 two tasks spent all rounds while the
reviewers' blocking findings went 14 -> 11 and 3 -> 4 -> 3. Stopping early saves a round and keeps the work.
"""

from __future__ import annotations

from dataclasses import dataclass

from agentkit.text import say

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


def after_round(rounds: list[dict], rail: int) -> Decision:
    """Called after each round. `rounds` are the rounds of the current spec revision so far (the last one just
    finished). The work goes on while it progresses: an approval merges; a spec conflict, a review where nothing
    of the previous one was fixed, or the same unreviewed outcome twice (no changes; the same verification
    failure) stops. `rail` is a runaway rail, not a budget (roadmap lifecycle/S3; a starting value until the
    tunables learn it, D-0044)."""
    if not rounds:
        raise ValueError("after_round needs at least one round")
    last, n = rounds[-1], len(rounds)
    outcome = last.get("outcome")
    if outcome == "approve":
        return Decision(MERGE, "approved")
    # A reviewer shows the spec cannot be met as written: no implementation can pass, so stop for a redesign
    # before any other rule (even the round limit); only a new spec can fix it.
    conflicts = [f for f in open_blocking(last) if f.get("basis") == "spec-conflict"]
    if conflicts:
        return Decision(STOP, "spec_conflict",
                        "the spec contradicts itself: " + "; ".join(f.get("summary", "") for f in conflicts))
    reason = {"no changes": "no_changes", "verify failed": "verify_failed"}.get(outcome, "changes_requested")
    stop = _no_progress(rounds)
    if stop:
        return stop
    if n >= rail:  # still progressing: only the runaway rail stops it
        return Decision(STOP, "max_rounds", f"no clean review after {n} rounds, still converging (the runaway rail)")
    return Decision(NEXT_ROUND, reason)


def _no_progress(rounds: list[dict]) -> Decision | None:
    """Why the last round shows the work is not progressing, or None."""
    last, n = rounds[-1], len(rounds)
    outcome = last.get("outcome")
    statuses = [p.get("status") for p in (last.get("review") or {}).get("previous", [])]
    if "fixed" in statuses:
        # Reviewers said earlier findings are fixed: that is progress, even if the fix surfaced something new
        # (a count comparison stopped such a task on 2026-12-09) or the code passed through an earlier state.
        return None
    if outcome != "no changes" and last.get("tree"):
        # the code is what an earlier round already submitted and had judged (verified and reviewed, or failed)
        back = next((r for r in rounds[:-1] if r.get("tree") == last["tree"]
                     and r.get("outcome") in ("verify failed", "request_changes")), None)
        if back:
            return Decision(STOP, "no_progress", f"the code went back to what it was after round "
                                                 f"{back.get('round', rounds.index(back) + 1)} (oscillation)")
    cur = blocking_count(last)
    if cur is None and n >= 2:
        before = rounds[-2]
        if outcome == "no changes" and before.get("outcome") == "no changes":
            return Decision(STOP, "no_progress", "two rounds in a row made no changes")
        if (outcome == "verify failed" and before.get("outcome") == "verify failed"
                and last.get("verify_failure") and last.get("verify_failure") == before.get("verify_failure")):
            return Decision(STOP, "no_progress",
                            f"the same verification failure twice in a row ({last.get('verify_summary', '')})")
    prev = next((c for c in (blocking_count(r) for r in reversed(rounds[:-1])) if c is not None), None)
    if cur is None or not prev:
        return None
    if statuses:
        return Decision(STOP, "not_fixed", f"none of the {prev} blocking finding(s) of the previous round was fixed")
    if cur >= prev:  # reviewers gave no per-finding status: fall back to the count
        return Decision(STOP, "no_progress",
                        f"blocking findings did not decrease ({prev} -> {cur}); revise or split the spec")
    return None


def open_blocking(rnd: dict) -> list[dict]:
    return [f for f in (rnd.get("review") or {}).get("findings", []) if f.get("severity") == "blocking"]


# ---------------------------------------------------------------- overall assessment (for people)

# States with a next step for people (text: next_step()).
NEXT_STEP_STATES = ("running", "stale", "needs_human", "contract_rejected", "not_fixed", "no_progress", "max_rounds",
                    "spec_conflict", "timeout", "output_cap", "budget", "interrupted", "agent_error", "gate_failure",
                    "merged", "discarded", "error", "consult", "intent", "rebase_conflict", "rate_limited")


# Who acts next on a task in each state (roadmap process/S7): nothing should wait for someone to notice.
# architect: the spec or the design must change; chief: the work must be split, retried or routed; person: a
# decision only the person makes; none: nothing to do.
OWNERS = {
    "running": "none", "merged": "none", "discarded": "none",
    "needs_human": "person",
    "contract_rejected": "architect", "spec_conflict": "architect", "consult": "architect", "intent": "architect",
    "not_fixed": "architect", "no_progress": "architect", "max_rounds": "architect",
    "stale": "chief", "timeout": "chief", "budget": "chief", "output_cap": "chief", "interrupted": "chief",
    "agent_error": "chief", "gate_failure": "chief", "error": "chief", "rebase_conflict": "chief",
    "rate_limited": "chief",
}


@dataclass(frozen=True)
class Assessment:
    state: str           # one of NEXT_STEP_STATES
    next_step: str
    rounds: int
    blocking_trend: tuple[int, ...]
    owner: str = "chief"  # OWNERS


def next_step(state: str) -> str:
    """What a person does next with a task in this state (built when shown, in the current language)."""
    return {
        "running": say("Wait (watch progress with `ageha watch`)"),
        "stale": say("The process that ran it is gone. Fix the record with `ageha status`, then look at the diff and "
                     "resubmit or discard"),
        "needs_human": say("Review and approve with `ageha approve`, or discard with `ageha discard`"),
        "contract_rejected": say("The spec review and the architect could not agree (the open issues are in the "
                                 "task state, contract.findings). Revise the spec and continue with `ageha resume ID "
                                 "--spec NEW_SPEC`, or discard it"),
        "not_fixed": say("Not one blocking finding from the previous round was fixed. Review the findings and the spec, "
                         "then resubmit as a new task or decide with `ageha approve`"),
        "no_progress": say("The findings did not decrease. Split the spec, or describe the input domain more fully, "
                           "and resubmit as a new task"),
        "max_rounds": say("The work kept converging until the runaway rail. Read the open findings, then fix the spec "
                          "and resubmit as a new task, or discard"),
        "spec_conflict": say("The spec contradicts itself (see the findings) and the architect could not amend it. "
                             "Redesign the spec, then continue the saved work with `ageha resume ID --spec NEW_SPEC`"),
        "consult": say("The implementer stopped to consult (its evidence and proposal are in the task state, "
                       "rounds[-1].consult), and the architect could not answer it (or it asks for a split). Amend "
                       "the spec and continue with `ageha resume ID --spec NEW_SPEC`, or split the task"),
        "intent": say("The intent review found this is not the right change for the step (reasons in the task "
                      "state, rounds[-1].intent) and the architect could not amend the spec. Redesign the spec or the roadmap step, then continue with "
                      "`ageha resume ID --spec NEW_SPEC`, or discard it and start a new task"),
        "timeout": say("Timed out. Look at the saved diff, split the task into smaller ones and resubmit"),
        "budget": say("The implementer used more tokens than the task budget allows. Look at the saved diff; split the task or sharpen the spec, then resubmit"),
        "output_cap": say("The implementer's output exceeded the limit. Split the task into smaller ones and resubmit"),
        "interrupted": say("Interrupted. Look at the saved diff, then resubmit or discard"),
        "agent_error": say("Agent error. Read the log, fix the cause and resubmit"),
        "rate_limited": say("Every model that can take a role is at its usage limit. Resume the task once one is "
                            "back (resting models and when they are back: the state dir's resting.json)"),
        "gate_failure": say("A merge precondition broke (such as a rebase conflict). Check the change and approve "
                            "again, or resubmit"),
        "rebase_conflict": say("Approved, but the base moved and conflicts with the change. Hand it back to the "
                               "implementer with `ageha resume ID`"),
        "merged": say("Done"),
        "discarded": say("Discarded"),
        "error": say("Read the log to find the cause"),
    }[state]


def assess(status: str, stop_reason: str | None, rounds: list[dict], pid_alive: bool) -> Assessment:
    if status == "running":
        state = "running" if pid_alive else "stale"
    elif status in ("escalated", "error") and stop_reason:
        state = stop_reason if stop_reason in NEXT_STEP_STATES else status
    else:
        state = status if status in NEXT_STEP_STATES else "error"
    trend = tuple(c for c in (blocking_count(r) for r in rounds) if c is not None)
    if status == "needs_human" and stop_reason == "rebase_conflict":
        state = "rebase_conflict"  # approved, but the base moved: handing it back is chief's job, not the person's
    return Assessment(state, next_step(state), len(rounds), trend, OWNERS[state])
