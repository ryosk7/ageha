"""Live views of the pipeline, drawn with rich: the dashboard (`ageha watch`), one task (`ageha watch ID`) and the
agents' live actions in a task (`ageha watch ID --feed`). Rex shows them in a tab per task (agentkit/rexui.py).

Everything shown comes from ageha/board.py; this module only lays it out. Without a terminal (or with --once)
it prints one frame and exits.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from agentkit import events, registry, store
from agentkit.store import Task
from agentkit.text import say

from . import board
from .board import ACTIVE, DONE, FAILED, PENDING, WARN

ICON = {DONE: ("✓", "green"), ACTIVE: ("●", "cyan"), FAILED: ("✗", "red"), WARN: ("!", "yellow"),
        PENDING: ("○", "grey50")}
STATUS_COLOR = {"running": "cyan", "merged": "green", "needs_human": "yellow", "contract_rejected": "magenta",
                "escalated": "red", "error": "red", "discarded": "grey50"}


def status_style(status: str) -> tuple[str, str]:
    """(label, color) of a task status; an unknown status is shown as is, in white."""
    if status not in STATUS_COLOR:
        return status, "white"
    label = {"running": say("running"), "merged": say("merged"), "needs_human": say("waiting for a decision"),
             "contract_rejected": say("spec returned"), "escalated": say("escalated"), "error": say("error"),
             "discarded": say("discarded")}[status]
    return label, STATUS_COLOR[status]


def dur(seconds: float) -> str:
    s = max(0, int(seconds))
    if s >= 3600:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def clock(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def pr_number(url: str | None) -> str:
    """The pull request number of `url` as `#<number>`, "" when `url` has no trailing /pull/<digits>."""
    if not url:
        return ""
    m = re.search(r"/pull/(\d+)$", url)
    return f"#{m.group(1)}" if m else ""


def _steps(t: Task) -> tuple[list[board.Step], list[board.Step]]:
    done = board.timeline(t, events.for_task(t.id))
    return done, board.upcoming(t, done)


def stepper(steps: list[board.Step], ahead: list[board.Step]) -> Text:
    out = Text()
    for i, s in enumerate(steps + ahead):
        if i:
            out.append(" › ", style="grey50")
        icon, color = ICON[s.state]
        out.append(f"{icon} {s.name}", style=f"bold {color}" if s.state == ACTIVE else color)
    return out


def activity(t: Task, since: float | None = None) -> list[board.Action]:
    """Live actions of every Claude Code model working in the task's worktree, oldest first."""
    if not t.worktree:
        return []
    seen, out = set(), []
    for m in registry.load().values():
        cfg = m.config_dir()
        if not cfg or cfg in seen:
            continue
        seen.add(cfg)
        proj = board.project_dir(cfg, t.worktree)
        for f in sorted(proj.glob("*.jsonl")) if proj.is_dir() else []:
            if f.stat().st_mtime >= (since or t.created):
                out += board.transcript_actions(f, m.family or m.name, t.worktree)
    return sorted(out, key=lambda a: a.ts)


# ---------------------------------------------------------------- dashboard

def _running_card(t: Task, now: float) -> Panel:
    steps, ahead = _steps(t)
    cur = steps[-1] if steps else None
    head = Text()
    head.append(f"{t.id}", style="grey50")
    head.append("   " + say("started {at}, {took}", at=clock(t.created), took=dur(now - t.created)))
    if t.team:
        head.append("   " + say("implementer {implementer}, reviewer {reviewer}", implementer=t.team.get("implementer", "?"),
                                 reviewer=t.team.get("reviewer", "?")), style="grey62")
    rows: list = [head, stepper(steps, ahead)]
    if cur and cur.state == ACTIVE:
        line = Text()
        line.append(f"{cur.name}", style="bold cyan")
        if cur.who:
            line.append(say(" ({names})", names=", ".join(cur.who)))
        line.append(f"  {dur(now - cur.start)}", style="grey62")
        acts = activity(t, since=cur.start)
        if acts:
            line.append(f"   {acts[-1].who}: {acts[-1].text[:70]}", style="grey70")
        rows.append(Group(Spinner("dots", text=line, style="cyan")))
    return Panel(Group(*rows), title=Text(t.title, style="bold"), title_align="left", border_style="cyan",
                 box=box.ROUNDED)


def dashboard(tasks: list[Task], now: float | None = None) -> Group:
    now = now or time.time()
    running = [t for t in tasks if t.status.value == "running" and store.pid_alive(t.pid)]
    waiting = [t for t in tasks if t.status.value == "needs_human"]
    today = [t for t in tasks if t.status.value == "merged" and time.localtime(t.updated)[:3] == time.localtime(now)[:3]]
    head = Text()
    head.append(" ageha ", style="bold black on cyan")
    head.append(f"  {time.strftime('%H:%M:%S', time.localtime(now))}   ")
    head.append(say("running {n}", n=len(running)), style="cyan")
    head.append("   ")
    head.append(say("waiting {n}", n=len(waiting)), style="yellow" if waiting else "grey50")
    head.append("   ")
    head.append(say("merged today {n}", n=len(today)), style="green")
    parts: list = [head, Text()]
    parts += [_running_card(t, now) for t in running] or [Text("  " + say("No tasks are running."), style="grey50")]
    if waiting:
        title = say("Waiting for a decision (`ageha recheck` to check against the current policy, "
                    "`ageha approve` to decide yourself)")
        tbl = Table(box=box.SIMPLE_HEAD, title=title, title_justify="left", title_style="yellow", expand=True)
        tbl.add_column(say("Task"))
        tbl.add_column(say("Reason"), style="grey70")
        tbl.add_column("PR", style="grey62")
        for t in waiting:
            tbl.add_row(t.title, "; ".join(t.human_reasons)[:90], t.pr_url or "")
        parts.append(tbl)
    recent = sorted((t for t in tasks if t.status.value not in ("running", "needs_human")),
                    key=lambda t: t.updated)[-8:]
    if recent:
        tbl = Table(box=box.SIMPLE_HEAD, title=say("Recent results"), title_justify="left", title_style="bold", expand=True)
        tbl.add_column("", width=12)
        tbl.add_column(say("Task"), no_wrap=True, overflow="ellipsis", ratio=1)
        tbl.add_column("PR", width=6, no_wrap=True, style="grey62")
        tbl.add_column("R", justify="right", width=2)
        tbl.add_column(say("Took"), justify="right", width=7)
        tbl.add_column(say("Ended"), width=5)
        for t in reversed(recent):
            label, color = status_style(t.status.value)
            if t.stop_reason and t.status.value in ("escalated", "error"):
                label = board.stop_label(t.stop_reason, label)
            tbl.add_row(Text(label, style=color), Text(t.title, style="grey50" if t.status.value == "discarded" else ""),
                        pr_number(t.pr_url), str(len(t.rounds)), dur(t.updated - t.created), clock(t.updated))
        parts.append(tbl)
    return Group(*parts)


SIDE_WIDTH = 70  # narrower than this, the dashboard is the slim side view (a pane beside the orchestrator)


def _line(text: str, style: str = "", indent: int = 0) -> Text:
    return Text(" " * indent + text, style=style, no_wrap=True, overflow="ellipsis")


def side(tasks: list[Task], now: float | None = None) -> Group:
    """The dashboard for a slim pane: what runs, what waits for a person, what just finished, one line each."""
    now = now or time.time()
    running = [t for t in tasks if t.status.value == "running" and store.pid_alive(t.pid)]
    waiting = [t for t in tasks if t.status.value == "needs_human"]
    head = Text(no_wrap=True)
    head.append(" ageha ", style="bold black on cyan")
    head.append(f" {time.strftime('%H:%M', time.localtime(now))}  ")
    head.append(f"● {len(running)}", style="cyan")
    head.append("  ")
    head.append(f"⏸ {len(waiting)}", style="yellow" if waiting else "grey50")
    parts: list = [head, Text()]
    for t in running:
        steps, ahead = _steps(t)
        parts.append(_line(f"● {t.title}", "bold cyan"))
        cur = steps[-1] if steps else None
        if cur and cur.state == ACTIVE:
            acts = activity(t, since=cur.start)
            doing = f"{cur.name} {dur(now - cur.start)}" + (f"  {acts[-1].who}: {acts[-1].text}" if acts else "")
            parts.append(_line(doing, "grey70", 2))
        parts.append(Text("  ", no_wrap=True, overflow="ellipsis").append_text(stepper(steps, ahead)))
    if not running:
        parts.append(_line(say("No tasks running"), "grey50"))
    if waiting:
        parts += [Text(), _line(say("Waiting"), "bold yellow")]
        parts += [_line(f"⏸ {t.title}", "yellow") for t in waiting]
    recent = sorted((t for t in tasks if t.status.value not in ("running", "needs_human")), key=lambda t: t.updated)[-10:]
    if recent:
        parts += [Text(), _line(say("Recent"), "bold")]
        for t in reversed(recent):
            icon, color = {"merged": ("✓", "green"), "discarded": ("·", "grey50")}.get(t.status.value, ("✗", "red"))
            line = Text(no_wrap=True, overflow="ellipsis")
            line.append(f"{icon} ", style=color)
            line.append(f"{clock(t.updated)} ", style="grey50")
            line.append(t.title, style="grey50" if t.status.value == "discarded" else "")
            parts.append(line)
    return Group(*parts)


# ---------------------------------------------------------------- one task

def task_view(t: Task, now: float | None = None) -> Group:
    now = now or time.time()
    steps, ahead = _steps(t)
    label, color = status_style(t.status.value)
    head = Text()
    head.append(f" {label} ", style=f"bold black on {color}")
    head.append(f"  {t.title}", style="bold")
    meta = Text(f"{t.id}   {t.base}@{t.base_sha[:8]}   {t.mode}", style="grey50")
    if t.pr_url:
        meta.append(f"   {t.pr_url}", style="underline grey62")
    tbl = Table(box=box.SIMPLE, show_header=False, expand=True, padding=(0, 1))
    tbl.add_column(width=1)
    tbl.add_column(width=12, no_wrap=True)
    tbl.add_column(style="grey62", width=28, no_wrap=True, overflow="ellipsis")
    tbl.add_column(ratio=1)
    tbl.add_column(justify="right", width=7)
    for s in steps + ahead:
        icon, c = ICON[s.state]
        took = "" if s.state == PENDING else dur((s.end or now) - s.start)
        mark: object = Spinner("dots", style="cyan") if s.state == ACTIVE else Text(icon, style=c)
        tbl.add_row(mark, Text(s.name, style=f"bold {c}" if s.state == ACTIVE else c), ", ".join(s.who),
                    Text(s.detail, style="grey70"), took)
    parts: list = [head, meta, tbl]
    findings = board.open_findings(t)
    if findings:
        ft = Table(box=box.ROUNDED, title=say("Open blocking findings"), title_justify="left", title_style="yellow",
                   show_header=False, expand=True, border_style="yellow")
        ft.add_column(style="grey62", width=12)
        ft.add_column()
        for f in findings:
            ft.add_row(f.get("reviewer", ""), f.get("summary", ""))
        parts.append(ft)
    if t.message and t.status.value != "running":
        parts.append(Panel(Text(t.message, style="grey85"), title=say("Result"), title_align="left", border_style=color))
    return Group(*parts)


def feed_view(t: Task, now: float | None = None, rows: int = 40) -> Group:
    now = now or time.time()
    acts = activity(t)[-rows:]
    head = Text()
    head.append(" " + say("Activity") + " ", style="bold black on cyan")
    head.append(f"  {t.title[:40]}", style="bold")
    if not acts:
        return Group(head, Text("  " + say("No activity yet."), style="grey50"))
    lines = []
    for a in acts:
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(f"{clock(a.ts) if a.ts else '     '} ", style="grey50")
        line.append(f"{a.who[:6]:<6} ", style="cyan")
        line.append(a.text, style="grey62" if a.text == say("thinking…") else "")
        lines.append(line)
    return Group(head, *lines)


# ---------------------------------------------------------------- loop

def _tasks() -> list[Task]:
    return sorted(store.all_tasks(), key=lambda t: t.created)


def frame(task_id: str | None, feed: bool, width: int = 120) -> Group:
    if not task_id:
        return side(_tasks()) if width < SIDE_WIDTH else dashboard(_tasks())
    t = store.load(task_id)
    return feed_view(t) if feed else task_view(t)


def watch(task_id: str | None = None, feed: bool = False, once: bool = False) -> int:
    console = Console()
    if once or not console.is_terminal:
        console.print(frame(task_id, feed, console.width))
        return 0
    try:
        with Live(frame(task_id, feed, console.width), console=console, screen=True, refresh_per_second=4) as live:
            while True:
                time.sleep(1)
                live.update(frame(task_id, feed, console.width))
    except KeyboardInterrupt:
        return 0
