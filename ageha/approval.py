"""Approval as one module: which tasks to offer, the shared question loop, and what an approval came out as.

The human check lives in `agentkit.task.approve`; `NotHuman`, `ValueError` and `SystemExit` propagate from
`approve()`. `review()` shares the per-task summary/question/outcome loop between `ageha approve` and the chat
screen, differing only in channel, report output, streams, and error handling.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from agentkit import human, store, task
from agentkit.store import Task
from agentkit.text import say

from . import views

# The terminal channel merges in a forked child after the human check; tests that assert the merge synchronously
# patch this off.
BACKGROUND_MERGE = True

REFUSAL = "ageha approve is run by a person in a terminal (such as a Rex pane). Agents cannot approve."


def waiting(tasks: list[Task]) -> list[Task]:
    """The needs_human tasks not superseded by a later resumed task, in the given order."""
    superseded = task.successors(tasks)
    return [t for t in tasks if t.status.value == "needs_human" and t.id not in superseded]


def candidates(task_id: str | None = None) -> list[Task]:
    """The tasks to offer for approval: only that one when an id is given, else the waiting ones.

    Without an id: waiting(all tasks) first, then non-superseded escalated tasks whose worktree
    still exists (approving one overrides the reviewers).
    """
    if task_id:
        try:
            task_id = store.resolve(task_id)
        except store.AmbiguousId:
            raise
        except KeyError:
            pass  # no match: loaded as typed, as before (e.g. `./<long id>`)
        return [store.load(task_id)]
    tasks = store.all_tasks()
    superseded = task.successors(tasks)
    escalated = [t for t in tasks
                 if t.status.value == "escalated" and t.id not in superseded
                 and t.worktree and Path(t.worktree).is_dir()]
    return [t for t in waiting(tasks) + escalated if not task.merging(t)]


@dataclass(frozen=True)
class Result:
    """What an approval came out as. `task` is reloaded after the merge attempt."""
    kind: str  # "merged", "conflict", "failed" or "background" (the merge runs on in a forked child)
    code: int
    task: Task


def approve(task_id: str, via: str, report: bool = True, background: bool = False) -> Result:
    """Approve one task through the merge entry point and classify the outcome.

    `conflict` is not a failure: the base moved with a conflicting change, so the approval came
    back at once, nothing merged, and the task is handed back to the implementer. `background`: the merge was
    started and is not classified, since it has not finished.
    """
    code = task.approve(task_id, via=via, report=report, background=background)
    t = store.load(task_id)
    if background and code == 0:
        return Result(kind="background", code=0, task=t)
    if t.status.value == "needs_human" and t.stop_reason == "rebase_conflict":
        return Result(kind="conflict", code=code, task=t)
    return Result(kind="merged" if code == 0 else "failed", code=code, task=t)


def _one_line(value: object) -> str:
    return " ".join(str(value).splitlines()).strip()


def review(task_id: str | None = None, *, via: str = "terminal", ask=input, out=None, err=None,
           report: bool = True, catch_errors: bool = False) -> int:
    """Shared interactive approval loop for `ageha approve` (via='terminal') and chat `/approve` (via='chat')."""
    stdout = sys.stdout if out is None else out
    stderr = sys.stderr if err is None else err

    def emit(text: str, *, file=stdout) -> None:
        print(text, file=file, flush=True)

    # One human predicate for every screen. This early check only spares a non-human a prompt that could not
    # succeed: the check that decides is task.approve at the merge entry point, whose NotHuman is mapped below.
    if not human.human_terminal():
        emit(say(REFUSAL), file=stderr)
        return 2
    try:
        items = candidates(task_id)
        superseded = task.successors(store.all_tasks()) if items else {}
    except KeyError:
        if not catch_errors:
            raise
        emit(say("No task {task_id}", task_id=task_id))
        return 0
    except KeyboardInterrupt:
        if not catch_errors:
            raise
        emit(say("Approval cancelled."))
        return 0
    if not items:
        emit(say("No changes are waiting for approval."))
        return 0
    rc = 0
    refused = False
    for i, t in enumerate(items, 1):
        if t.id in superseded:
            newer = superseded[t.id]
            emit(say("Cannot approve {task_id}: superseded by {newer}; the work continues there (`ageha status {newer}`)",
                     task_id=t.id, newer=newer), file=stderr)
            refused = True
            continue
        if not t.worktree or not Path(t.worktree).is_dir():
            emit(say("Cannot approve {task_id}: worktree is missing; discard it (`ageha discard {task_id}`) "
                     "or resume it (`ageha resume {task_id}`)", task_id=t.id), file=stderr)
            refused = True
            continue
        try:
            summary = views.approval_summary(t)
        except KeyboardInterrupt:
            if not catch_errors:
                raise
            emit(say("Approval cancelled."))
            return 0
        emit(f"\n[{i}/{len(items)}]")
        emit(summary)
        question = "\n" + say("Approve and merge this change? [y/N/q] ")
        if t.status.value == "escalated":
            question = "\n" + say("This task stopped without passing review. Merge it anyway, with the open findings? "
                                  "(To keep fixing it: `ageha resume {task_id}`) [y/N/q] ", task_id=t.id)
        try:
            raw_answer = ask(question)
        except (EOFError, KeyboardInterrupt):
            if not catch_errors:
                raise
            emit(say("Approval cancelled."))
            return 0
        answer = raw_answer.strip().lower()
        if answer == "q":
            emit(say("Quitting."))
            break
        if answer != "y":
            emit(say("Not approved (left as is)."))
            continue
        try:
            # `background` is passed only when set, so the foreground call keeps its exact shape
            background = via == "terminal" and BACKGROUND_MERGE
            result = approve(t.id, via, report=report, **({"background": True} if background else {}))
        except human.NotHuman:
            # the merge entry point refused (G1): same refusal and exit code as above
            emit(say(REFUSAL), file=stderr)
            return 2
        except KeyboardInterrupt:
            if not catch_errors:
                raise
            emit(say("Approval interrupted."))
            return 130
        except SystemExit as exc:
            raw = exc.code if exc.code not in (None, "") else "aborted"
            emit(say("Cannot approve {task_id}: {reason}", task_id=t.id, reason=_one_line(raw)), file=stderr)
            refused = True
            continue
        except KeyError as exc:
            if not catch_errors:
                raise
            raw = exc.args[0] if exc.args else exc
            emit(say("Cannot approve {task_id}: {reason}", task_id=t.id, reason=_one_line(raw)), file=stderr)
            continue
        except Exception as exc:
            if not catch_errors:
                raise
            emit(say("Approval of {task_id} failed: {kind}: {message} (see `ageha status {task_id}`)",
                     task_id=t.id, kind=type(exc).__name__, message=_one_line(exc)))
            continue
        if result.kind == "conflict":
            # the base moved with a conflicting change: the approval came back at once, nothing merged,
            # and the work is handed back to the implementer. This is not a failure of the approval,
            # and it contributes nothing to the exit code.
            emit(say("Approved, but {base} moved and conflicts with this change. "
                     "Hand it back to the implementer with `ageha resume {task_id}` (or ask your orchestrator).",
                     base=result.task.base, task_id=result.task.id))
            continue
        if result.kind == "background":
            emit(say("Approved. Merging in the background; `ageha watch` shows its progress."))
            continue
        if result.kind == "merged":
            emit(say("Merged."))
        else:
            emit(say("Approved, but the merge failed (exit code {code}). See why with `ageha status {task_id}`.",
                     code=result.code, task_id=result.task.id))
            rc = rc or result.code
    return rc or (1 if refused else 0)
