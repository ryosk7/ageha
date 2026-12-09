"""Views of tasks for people: one-line status, approval summary, history, live progress.

Read-only: these functions only read task state, the event log and git; they never change anything.
"""

from __future__ import annotations

import json
import subprocess
import time
import unicodedata
from pathlib import Path

from agentkit import decide, events, store, text
from agentkit.store import Task
from agentkit.text import msg

# Stop reasons that get a label here; any other reason is shown as is.
STOP_REASONS = ("not_fixed", "no_progress", "max_rounds", "timeout", "output_cap", "interrupted", "agent_error",
                "gate_failure", "contract_rejected", "error")


def stop_label(reason: str | None) -> str | None:
    return msg(f"stop.{reason}") if reason in STOP_REASONS else reason


def event_label(kind: str) -> str:
    return msg(f"event.{kind}") if f"event.{kind}" in text.catalog(text.lang()) else kind


def ago(ts: float, now: float | None = None) -> str:
    s = max(0, int((now or time.time()) - ts))
    if s >= 3600:
        return msg("views.hours_minutes", h=s // 3600, m=s % 3600 // 60)
    return msg("views.minutes_seconds", m=s // 60, s=s % 60) if s >= 60 else msg("views.seconds", s=s)


def assessment(t: Task) -> decide.Assessment:
    return decide.assess(t.status.value, t.stop_reason, t.rounds, store.pid_alive(t.pid))


def status_label(t: Task) -> str:
    label = msg(f"status.{t.status.value}")
    if t.status.value == "running" and assessment(t).state == "stale":
        return msg("views.running_no_process")
    if t.stop_reason and t.stop_reason in STOP_REASONS and t.status.value in ("escalated", "error"):
        return msg("views.status_with_stop", label=label, stop=stop_label(t.stop_reason))
    return label


def display_width(text: str) -> int:
    """Terminal columns the text takes: a full-width (W/F) character counts as 2, everything else as 1."""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def pad(text: str, width: int) -> str:
    """text followed by spaces up to width display columns; unchanged when it is already that wide or wider."""
    return text + " " * max(0, width - display_width(text))


def one_line(t: Task) -> str:
    return f"{pad(status_label(t), 32)}  {t.id}  {t.title[:60]}"


def _blocking(r: dict) -> int | None:
    return decide.blocking_count(r)


def round_line(r: dict) -> str:
    verify = msg("views.verify_ok") if r.get("verify_ok") else (
        msg("views.verify_failed") if "verify_ok" in r else msg("views.verify_none"))
    outcome = r.get("outcome") or msg("views.round_running")
    review = r.get("review") or {}
    if review:
        b = _blocking(r)
        verdict = msg("views.passed") if review.get("verdict") == "approve" else msg("views.changes_requested", n=b)
        who = msg("views.reviewer_separator").join(review.get("reviewers", ["?"]))
        return msg("views.round_review", n=r.get("round"), verify=verify, who=who, verdict=verdict)
    return msg("views.round_outcome", n=r.get("round"), verify=verify, outcome=outcome)


def diff_stat(t: Task) -> str:
    wt = Path(t.worktree)
    if not wt.is_dir():
        return ""
    p = subprocess.run(["git", "-C", str(wt), "diff", "--stat", f"{t.base_sha}...HEAD"], capture_output=True, text=True)
    return p.stdout.rstrip()


def approval_summary(t: Task) -> str:
    """What the user is about to approve (shown by `ageha approve`)."""
    lines = [f"■ {t.title}", f"  ID: {t.id}", "  " + msg("views.state", status=status_label(t))]
    if t.pr_url:
        lines.append(f"  PR: {t.pr_url}")
    if t.human_reasons:
        lines.append("  " + msg("views.human_reasons"))
        lines += [f"    - {x}" for x in t.human_reasons]
    if t.stop_reason == "gate_failure" or t.status.value == "escalated":
        lines.append("  " + msg("views.caution", message=t.message[:300]))
    lines += ["  " + msg("views.progress")] + [f"    {round_line(r)}" for r in t.rounds]
    last = (t.rounds[-1].get("review") or {}) if t.rounds else {}
    open_blocking = [f for f in last.get("findings", []) if f.get("severity") == "blocking"]
    if open_blocking:
        lines.append("  " + msg("views.open_blocking"))
        lines += [f"    - [{f.get('reviewer', 'claude')}] {f.get('summary', '')[:200]}" for f in open_blocking]
    stat = diff_stat(t)
    if stat:
        lines += ["  " + msg("views.changes")] + [f"    {x}" for x in stat.splitlines()[-12:]]
    if t.worktree and Path(t.worktree).is_dir():
        lines.append("  " + msg("views.see_diff", worktree=t.worktree, base=t.base_sha[:12]))
    return "\n".join(lines)


def detail(t: Task) -> str:
    a = assessment(t)
    lines = [approval_summary(t), "  " + msg("views.next_step", step=a.next_step_ja)]
    if t.final_patch:
        lines.append("  " + msg("views.saved_patch", path=t.final_patch))
    if a.blocking_trend:
        lines.append("  " + msg("views.blocking_trend", trend=" → ".join(map(str, a.blocking_trend))))
    return "\n".join(lines)


def history(task_id: str) -> str:
    evs = events.for_task(task_id)
    if not evs:
        return msg("views.no_history", task_id=task_id)
    start = evs[0].ts
    out = []
    for e in evs:
        p = e.payload
        extra = {
            "verified": lambda: f"{'OK' if p.get('ok') else msg('views.failed')} ({p.get('summary')})",
            "reviewed": lambda: msg("views.reviewed", verdict=p.get("verdict"), blocking=p.get("blocking")),
            "decided": lambda: msg("views.decided", action=p.get("action"), reason=p.get("reason")),
            "stopped": lambda: f"{stop_label(p.get('reason'))}: {str(p.get('message'))[:160]}",
            "contract_reviewed": lambda: msg("views.passed") if p.get("agree")
            else msg("views.contract_returned", n=len(p.get("issues", []))),
            "synced": lambda: str(p.get("outcome")),
            "implemented": lambda: msg("views.implemented", n=p.get("round")),
        }.get(e.type, lambda: "")()
        out.append(f"+{ago(start, e.ts):>8}  {event_label(e.type)}  {extra}".rstrip())
    return "\n".join(out)
