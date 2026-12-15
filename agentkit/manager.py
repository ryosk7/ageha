"""The manager's mechanical sweep (roadmap team/S2, D-0050): the rules that need no judgement.

Over every task that is not superseded and whose last activity lies within `manager_window_s` (older ones were
left on purpose or replaced; the boundary counts as recent), the first matching rule decides:
  wait     an error/rate_limited task while one of its team models rests: nothing at all
  recheck  needs_human/gate_failure because main moved or a run was flaky, once per task: `ageha recheck`
  resume   an error task stopped for a transient reason, with its worktree, under the resume cap counted over
           its `resumed_from` chain: `ageha resume`
  report   anything else that is neither merged, discarded nor running, and running tasks with no event for
           too long or past their deadline (agentkit/deadlines.py; the idle rule wins when both apply): one inbox
           line per task and status (store.ROOT/manager/inbox.jsonl) for chief to route,
           and, unless the task waits for the person (needs_human), an issue in the shared store (D-0054)
A start is a detached `ageha` process with a `managed` event on the task; with act False nothing is started or
written. The manager never approves or discards.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from . import bots, botwork, deadlines, events, gitutil, hr, improve, issues, learners, queue, rexui, store, task, tunables
from .store import Status, Task

RECHECK_MARKS = ("Base branch was modified", "fails on the rebased code")
RESUME_REASONS = frozenset({"timeout", "interrupted", "agent_error", "unavailable", "rate_limited"})


def _dir() -> Path:
    return store.ROOT / "manager"


def inbox_path() -> Path:
    return _dir() / "inbox.jsonl"


def inbox() -> list[dict]:
    try:
        lines = inbox_path().read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def _managed(task_id: str, action: str) -> int:
    return sum(1 for e in events.for_task(task_id) if e.type == "managed" and e.payload.get("action") == action)


def _chain_resumes(t: Task, by_id: dict[str, Task]) -> int:
    """Resumes the manager started on this task and on every earlier task it continues."""
    n, seen, cur = 0, set(), t
    while cur is not None and cur.id not in seen:
        seen.add(cur.id)
        n += _managed(cur.id, "resume")
        cur = by_id.get(cur.resumed_from) if cur.resumed_from else None
    return n


def _rests(t: Task, now: float) -> bool:
    return bool(set(t.team.values()) & set(task.resting(now)))


def _last_activity(t: Task) -> float:
    evs = events.for_task(t.id)
    return evs[-1].ts if evs else t.updated


def _recent(t: Task, now: float) -> bool:
    """Its last activity (`updated` or its last event, whichever is later) is no older than the window."""
    evs = events.for_task(t.id)
    last = max(t.updated, evs[-1].ts) if evs else t.updated
    return last >= now - tunables.value("manager_window_s")


def _rule(t: Task, by_id: dict[str, Task], now: float,
          times: dict[str, list[float]] | None = None) -> tuple[str, str] | None:
    """(action, why) of the first rule that matches, or None (wait, or nothing to do). `times` are the lead times
    of merged tasks (deadlines.lead_times); None checks no deadline."""
    if t.status in (Status.MERGED, Status.DISCARDED):
        return None
    if t.status is Status.RUNNING:
        idle = now - _last_activity(t)
        if idle > tunables.value("manager_overdue_s"):
            return "report", f"running with no event for {int(idle)}s"
        due = deadlines.deadline(t, now, times) if times is not None else None
        if due is not None and now > due:
            return "report", (f"past its deadline ({int((now - due) // 60)} min over "
                              f"{tunables.value('deadline_margin'):g} x the p90 of similar merged tasks)")
        return None
    if t.status is Status.ERROR and t.stop_reason == "rate_limited" and _rests(t, now):
        return None
    if (t.status is Status.NEEDS_HUMAN and t.stop_reason == "gate_failure"
            and any(m in (t.message or "") for m in RECHECK_MARKS) and not _managed(t.id, "recheck")):
        return "recheck", "main moved or a flaky run: rebase and verify again"
    if (t.status is Status.ERROR and t.stop_reason in RESUME_REASONS and t.worktree and Path(t.worktree).is_dir()
            and _chain_resumes(t, by_id) < tunables.value("manager_resumes_max")):
        return "resume", f"stopped for a transient reason ({t.stop_reason})"
    return "report", f"{t.status.value}" + (f" ({t.stop_reason})" if t.stop_reason else "")


def _start(t: Task, action: str) -> None:
    _dir().mkdir(parents=True, exist_ok=True)
    with open(_dir() / f"{t.short}.log", "ab") as log:
        subprocess.Popen([rexui.AGEHA, action, t.id], stdin=subprocess.DEVNULL, stdout=log,
                         stderr=subprocess.STDOUT, start_new_session=True)


def _append_inbox(line: dict) -> None:
    _dir().mkdir(parents=True, exist_ok=True)
    with open(inbox_path(), "a") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


def _file_issue(t: Task, why: str) -> str:
    """The id of the issue filed for a reported task (an open one with the same key is only seen again), or ""
    when the store failed: one line on stderr, never retried (the inbox line still marks the status reported)."""
    status = t.status.value + (f" ({t.stop_reason})" if t.stop_reason else "")
    title = f"{t.short} {status}: {(t.title or '')[:80]}"
    body = f"{(t.message or '')[:2000]}\n\n{why}"
    kind = "task_overdue" if t.status is Status.RUNNING else "task_stopped"
    try:
        issue = issues.file(title, body, kind, "manager", task=t.id, key=f"task:{t.id}:{t.status.value}")
    except Exception as e:  # noqa: BLE001 - a failure to file must not stop the sweep
        print(f"filing an issue for {t.short} failed: {type(e).__name__}: {e}", file=sys.stderr)
        return ""
    return issue.id


def sweep(now: float, act: bool) -> list[dict]:
    """One dict per action (`task` short id, `action`, `why`); a report also carries its `inbox` line, which is
    appended only when the task's last inbox line has another status (or there is none) and `act` is True, and
    then, unless the task is needs_human, the `issue` id filed for it in the shared store. Both running rules (idle,
    deadline) report the status `running`, so a running task reported by one is not reported again by the other."""
    tasks = store.all_tasks()
    by_id = {t.id: t for t in tasks}
    superseded = task.successors(tasks)
    last_status = {d.get("task"): d.get("status") for d in inbox()}
    times = deadlines.lead_times(now)
    starts, out = 0, []
    for t in tasks:
        if t.id in superseded or not _recent(t, now):
            continue
        rule = _rule(t, by_id, now, times)
        if rule is None:
            continue
        action, why = rule
        if action == "report":
            if last_status.get(t.short) == t.status.value:
                continue
            line = {"task": t.short, "status": t.status.value, "stop_reason": t.stop_reason,
                    "message": (t.message or "")[:300], "ts": now}
            entry = {"task": t.short, "action": action, "why": why, "inbox": line}
            if act:
                _append_inbox(line)
                if t.status is not Status.NEEDS_HUMAN:
                    issue_id = _file_issue(t, why)
                    if issue_id:
                        entry["issue"] = issue_id
            last_status[t.short] = t.status.value
            out.append(entry)
            continue
        if starts >= tunables.value("manager_starts_max"):
            continue
        starts += 1
        if act:
            _start(t, action)
            events.append(t.id, "managed", action=action, why=why)
        out.append({"task": t.short, "action": action, "why": why})
    if act:
        _learn(now)
        _bots(now)
        _improve(now)
        _recruit(now)
    return out


def _improvement_in_flight() -> bool:
    """A queue entry whose spec lies under store.ROOT/improve is queued, starting, or started with a running task."""
    root = (store.ROOT / "improve").resolve()
    for e in queue.entries():
        if not Path(e["spec"]).resolve().is_relative_to(root):
            continue
        if e["state"] in ("queued", "starting"):
            return True
        if e["state"] == "started" and store.load(e["task"]).status is Status.RUNNING:
            return True
    return False


def _bots(now: float) -> None:
    """Each hired bot runs at most once per sweep (team/S14, D-0069): on its oldest open issue of a kind it owns,
    else on its first due `daily` or `weekly` trigger (`event:` triggers are not run here). Each run's line goes to
    stderr; a failure is one line and the next bot runs. The checkout is looked up only when some bot has work."""
    try:
        hired = bots.all()
        open_ = issues.all("open") if hired else []
    except Exception as e:  # noqa: BLE001 - the bots' failure must not stop the sweep
        print(f"bots failed: {type(e).__name__}: {e}", file=sys.stderr)
        return
    repo = None
    for bot in hired:
        try:
            issue = next((i for i in open_ if i.kind in bot.owns), None)
            trigger = "" if issue else next(
                (t for t in bot.triggers if t in botwork.EVERY_S and botwork.due(bot, t, now)), "")
            if issue is None and not trigger:
                continue
            repo = repo or gitutil.toplevel(Path(__file__).resolve().parent)
            line = botwork.run(bot, repo, now, issue=issue, trigger=trigger)
        # SystemExit too: the casting code (registry, fit.NoModel) reports a bad overlay by raising it
        except (Exception, SystemExit) as e:  # noqa: BLE001 - one bot's failure must not stop the others
            print(f"bot {bot.name} failed: {type(e).__name__}: {e}", file=sys.stderr)
            continue
        print(f"bot {bot.name}: {line}", file=sys.stderr)


def _improve(now: float) -> None:
    """The improvement bot works one open issue per sweep (team/S9, D-0054), one improvement at a time, in the ageha
    checkout this code lives in (the scheduled sweep runs in $HOME). A failure, finding the checkout included, is one
    line on stderr and never stops the sweep."""
    try:
        repo = gitutil.toplevel(Path(__file__).resolve().parent)
        if _improvement_in_flight():
            return
        line = improve.run(repo, now)
    # SystemExit too: the casting code (registry, fit.NoModel) reports a bad overlay by raising it
    except (Exception, SystemExit) as e:  # noqa: BLE001 - the improvement bot's failure must not stop the sweep
        print(f"improve failed: {type(e).__name__}: {e}", file=sys.stderr)
        return
    if line != "no open issue":
        print(line, file=sys.stderr)


def _recruit(now: float) -> None:
    """HR reads the record once a day and files hiring and retirement proposals for chief (team/S13, D-0069), in
    the ageha checkout this code lives in. A failure is one line on stderr and never stops the sweep."""
    try:
        if not hr.due(now):
            return
        repo = gitutil.toplevel(Path(__file__).resolve().parent)
        lines = hr.recruit(now, repo, act=True)
    # SystemExit too: the casting code reports a bad overlay by raising it
    except (Exception, SystemExit) as e:  # noqa: BLE001 - HR's failure must not stop the sweep
        print(f"recruit failed: {type(e).__name__}: {e}", file=sys.stderr)
        return
    for line in lines:
        print(f"hr: {line}", file=sys.stderr)


def _learn(now: float) -> None:
    """The learners once per sweep (roadmap adaptive/S2): their lines are printed only when a value moved; a
    failure is one line and never stops the sweep. Both go to stderr, so `ageha manager --json` stays JSON."""
    try:
        lines = learners.run(now)
    except Exception as e:  # noqa: BLE001 - a learner's failure must not stop the sweep
        print(f"learners failed: {type(e).__name__}: {e}", file=sys.stderr)
        return
    if any(learners.MOVED in line for line in lines):
        for line in lines:
            print(line, file=sys.stderr)
