"""Approval as one module: which tasks to offer, and what an approval came out as.

It asks nothing and prints nothing itself, so the terminal (`ageha approve`) and the chat screen
share this one implementation and only own their prompts and their words. The human check lives in
`agentkit.task.approve`; `NotHuman`, `ValueError` and `SystemExit` propagate to the caller.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agentkit import store, task
from agentkit.store import Task


def candidates(task_id: str | None = None) -> list[Task]:
    """The tasks to offer for approval: only that one when an id is given, else the waiting ones.

    Without an id: needs_human first, then escalated tasks whose worktree still exists
    (approving one overrides the reviewers).
    """
    if task_id:
        return [store.load(task_id)]
    waiting = [t for t in store.all_tasks() if t.status.value == "needs_human"]
    escalated = [t for t in store.all_tasks()
                 if t.status.value == "escalated" and t.worktree and Path(t.worktree).is_dir()]
    return waiting + escalated


@dataclass(frozen=True)
class Result:
    """What an approval came out as. `task` is reloaded after the merge attempt."""
    kind: str  # "merged", "conflict" or "failed"
    code: int
    task: Task


def approve(task_id: str, via: str) -> Result:
    """Approve one task through the merge entry point and classify the outcome.

    `conflict` is not a failure: the base moved with a conflicting change, so the approval came
    back at once, nothing merged, and the task is handed back to the implementer.
    """
    code = task.approve(task_id, via=via)
    t = store.load(task_id)
    if t.status.value == "needs_human" and t.stop_reason == "rebase_conflict":
        return Result(kind="conflict", code=code, task=t)
    return Result(kind="merged" if code == 0 else "failed", code=code, task=t)
