"""Views of tasks for people: one-line status, approval summary, history, live progress.

Read-only: these functions only read task state, the event log and git; they never change anything.
"""

from __future__ import annotations

import json
import subprocess
import time
import unicodedata
from pathlib import Path

from agentkit import decide, events, prrecord, store
from agentkit.store import Task
from agentkit.text import say

from . import board

# Stop reasons that get a label here; any other reason is shown as is.
STOP_REASONS = ("not_fixed", "no_progress", "max_rounds", "spec_conflict", "timeout", "output_cap", "budget",
                "interrupted", "agent_error", "gate_failure", "contract_rejected", "error")


def stop_label(reason: str | None) -> str | None:
    return board.stop_label(reason, reason) if reason in STOP_REASONS else reason


def event_label(kind: str) -> str:
    return {"task_started": say("started"), "contract_reviewed": say("spec reviewed"),
            "contract_pinned": say("spec review skipped (already passed)"), "implemented": say("implemented"),
            "verified": say("verified"), "reviewed": say("reviewed"), "decided": say("decided"),
            "stopped": say("stopped"), "merged": say("merged"), "needs_human": say("waiting for approval"),
            "approved": say("approved"), "discarded": say("discarded"), "synced": say("synced locally"),
            "imported": say("imported from old records")}.get(kind, kind)


def status_text(status: str) -> str:
    return {"running": say("running"), "merged": say("merged"), "needs_human": say("waiting for approval"),
            "contract_rejected": say("spec returned"), "escalated": say("escalated"), "error": say("error"),
            "discarded": say("discarded")}.get(status, status)


def ago(ts: float, now: float | None = None) -> str:
    s = max(0, int((now or time.time()) - ts))
    if s >= 3600:
        return say("{h}h {m}m", h=s // 3600, m=s % 3600 // 60)
    return say("{m}m {s:02d}s", m=s // 60, s=s % 60) if s >= 60 else say("{s}s", s=s)


def assessment(t: Task) -> decide.Assessment:
    return decide.assess(t.status.value, t.stop_reason, t.rounds, store.pid_alive(t.pid))


def status_label(t: Task) -> str:
    label = status_text(t.status.value)
    if t.status.value == "running" and assessment(t).state == "stale":
        return say("running (no process)")
    if t.stop_reason and t.stop_reason in STOP_REASONS and t.status.value in ("escalated", "error"):
        return say("{label} ({stop})", label=label, stop=stop_label(t.stop_reason))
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
    verify = say("verify OK") if r.get("verify_ok") else (
        say("verify failed") if "verify_ok" in r else say("no verify"))
    outcome = r.get("outcome") or say("running")
    review = r.get("review") or {}
    if review:
        b = _blocking(r)
        verdict = say("passed") if review.get("verdict") == "approve" else say("changes requested ({n} blocking)", n=b)
        who = say(", ").join(review.get("reviewers", ["?"]))
        return say("Round {n}: {verify} / review ({who}) {verdict}", n=r.get("round"), verify=verify, who=who, verdict=verdict)
    return say("Round {n}: {verify} / {outcome}", n=r.get("round"), verify=verify, outcome=outcome)


def diff_stat(t: Task) -> str:
    wt = Path(t.worktree)
    if not wt.is_dir():
        return ""
    p = subprocess.run(["git", "-C", str(wt), "diff", "--stat", f"{t.base_sha}...HEAD"], capture_output=True, text=True)
    return p.stdout.rstrip()


def approval_summary(t: Task) -> str:
    """What the user is about to approve (shown by `ageha approve`)."""
    lines = [f"■ {t.title}", f"  ID: {t.id}", "  " + say("State: {status}", status=status_label(t))]
    if t.pr_url:
        lines.append(f"  PR: {t.pr_url}")
    lines += [f"  {x}" for x in prrecord.head_lines(t)]  # purpose first (roadmap process/S5)
    if t.human_reasons:
        lines.append("  " + say("Why a person must approve:"))
        lines += [f"    - {x}" for x in t.human_reasons]
    if t.stop_reason == "gate_failure" or t.status.value == "escalated":
        lines.append("  " + say("Caution: {message}", message=t.message[:300]))
    lines += ["  " + say("Progress:")] + [f"    {round_line(r)}" for r in t.rounds]
    last = (t.rounds[-1].get("review") or {}) if t.rounds else {}
    open_blocking = [f for f in last.get("findings", []) if f.get("severity") == "blocking"]
    if open_blocking:
        lines.append("  " + say("Open blocking findings:"))
        lines += [f"    - [{f.get('reviewer', 'claude')}] {f.get('summary', '')[:200]}" for f in open_blocking]
    stat = diff_stat(t)
    if stat:
        lines += ["  " + say("Changes:")] + [f"    {x}" for x in stat.splitlines()[-12:]]
    if t.worktree and Path(t.worktree).is_dir():
        lines.append("  " + say("See the diff: git -C {worktree} diff {base}...HEAD", worktree=t.worktree, base=t.base_sha[:12]))
    return "\n".join(lines)


def detail(t: Task) -> str:
    a = assessment(t)
    lines = [approval_summary(t), "  " + say("Next step: {step}", step=a.next_step),
             "  " + say("Acts next: {owner}", owner=a.owner)]
    if t.final_patch:
        lines.append("  " + say("Saved patch: {path}", path=t.final_patch))
    if a.blocking_trend:
        lines.append("  " + say("Blocking findings by round: {trend}", trend=" → ".join(map(str, a.blocking_trend))))
    return "\n".join(lines)


def history(task_id: str) -> str:
    evs = events.for_task(task_id)
    if not evs:
        return say("No events recorded for {task_id} (a task from before the event log can be imported with "
                   "`ageha import`).", task_id=task_id)
    start = evs[0].ts
    out = []
    for e in evs:
        p = e.payload
        extra = {
            "verified": lambda: f"{'OK' if p.get('ok') else say("failed")} ({p.get('summary')})",
            "reviewed": lambda: say("{verdict}, {blocking} blocking", verdict=p.get("verdict"), blocking=p.get("blocking")),
            "decided": lambda: say("{action} ({reason})", action=p.get("action"), reason=p.get("reason")),
            "stopped": lambda: f"{stop_label(p.get('reason'))}: {str(p.get('message'))[:160]}",
            "contract_reviewed": lambda: say("passed") if p.get("agree")
            else say("returned ({n} issues)", n=len(p.get("issues", []))),
            "synced": lambda: str(p.get("outcome")),
            "implemented": lambda: say("round {n}", n=p.get("round")),
        }.get(e.type, lambda: "")()
        out.append(f"+{ago(start, e.ts):>8}  {event_label(e.type)}  {extra}".rstrip())
    return "\n".join(out)
