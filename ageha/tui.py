"""Live views of the pipeline, drawn with rich: the dashboard (`ageha watch`), one task (`ageha watch ID`) and the
agents' live actions in a task (`ageha watch ID --feed`). In Rex the dashboard is a pane beside the caller
(agentkit/rexui.py; no tab per task, D-0046).

In a terminal, `ageha watch` is interactive: the agents at work (tasks and Claude Code subagents), a detail view of
the selected one's actions and thoughts, jumps to its Rex tab or pane, and instructions typed to an interactive
implementer (what each key does: ageha/fleet.py).

Everything shown comes from ageha/board.py; this module only lays it out. Without a terminal (or with --once)
it prints one frame and exits.
"""

from __future__ import annotations

import codecs
import os
import re
import select
import sys
import termios
import time
import tty
from collections.abc import Sequence
from pathlib import Path

from rich import box
from rich.cells import cell_len
from rich.console import Console, Group
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from agentkit import events, registry, rexui, store
from agentkit.store import Task
from agentkit.text import say

from . import approval, board, fleet, team
from .board import ACTIVE, DONE, FAILED, PENDING, WARN
from .team import Row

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
    waiting = approval.waiting(tasks)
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


REFRESH_S = 1.0   # how often the interactive dashboard reloads tasks and transcripts
TICK_S = 0.25     # how often it redraws (and so how fast keys take effect at most)
SIDE_WIDTH = 70  # narrower than this, the dashboard is the slim side view (a pane beside the orchestrator)


def _line(text: str, style: str = "", indent: int = 0) -> Text:
    return Text(" " * indent + text, style=style, no_wrap=True, overflow="ellipsis")


def side(tasks: list[Task], now: float | None = None) -> Group:
    """The dashboard for a slim pane: what runs, what waits for a person, what just finished, one line each."""
    now = now or time.time()
    running = [t for t in tasks if t.status.value == "running" and store.pid_alive(t.pid)]
    waiting = approval.waiting(tasks)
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
    parts += _recent(tasks, 10)
    return Group(*parts)


def _recent(tasks: list[Task], n: int) -> list[Text]:
    recent = sorted((t for t in tasks if t.status.value not in ("running", "needs_human")), key=lambda t: t.updated)[-n:]
    if not recent:
        return []
    out = [Text(), _line(say("Recent"), "bold")]
    for t in reversed(recent):
        icon, color = {"merged": ("✓", "green"), "discarded": ("·", "grey50")}.get(t.status.value, ("✗", "red"))
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(f"{icon} ", style=color)
        line.append(f"{clock(t.updated)} ", style="grey50")
        line.append(t.title, style="grey50" if t.status.value == "discarded" else "")
        out.append(line)
    return out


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


# ---------------------------------------------------------------- the interactive dashboard

def _entry_rows(e: fleet.Entry, selected: bool, now: float) -> list[Text]:
    mark = "▶ " if selected else "  "
    style = "reverse bold" if selected else ""
    if e.kind == "task" and e.task is not None:
        head = _line(f"{mark}● {e.title}", style or "bold cyan")
        steps, _ = _steps(e.task)
        cur = steps[-1] if steps else None
        doing = f"{cur.name} {dur(now - cur.start)}" if cur and cur.state == ACTIVE else ""
    elif e.kind == "session":
        head = _line(f"{mark}◇ {e.title}", style or "bold green")
        doing = f"{e.who} {e.state}".strip()
    else:
        head = _line(f"{mark}◆ {e.title}", style or "bold magenta")
        doing = e.who
    acts = fleet.detail(e, rows=1)
    if acts:
        doing += f"  {acts[-1].who}: {acts[-1].text}"
    return [head, _line(doing, "grey70", 4)]


def detail_lines(e: fleet.Entry, width: int, height: int, console: Console) -> list[Text]:
    """The agent's latest actions, thoughts and words, wrapped to `width`; the newest `height` lines."""
    lines: list[Text] = []
    for a in fleet.detail(e):
        head = Text(no_wrap=True, overflow="ellipsis")
        head.append(f"{clock(a.ts) if a.ts else '     '} ", style="grey50")
        head.append(f"{a.who[:8]} ", style="cyan")
        thinking = a.text == say("thinking…")
        head.append(a.text, style="grey62" if thinking else "")
        lines.append(head)
        if a.body and (thinking or len(a.body.splitlines()) > 1 or len(a.body) > width):
            body = Text(a.body[-2000:], style="italic grey62" if thinking else "grey85")
            lines += list(body.wrap(console, max(10, width - 2)))
    if not lines:
        lines = [Text(say("No activity yet."), style="grey50")]
    return lines[-max(1, height):]


def _team_section(rows: Sequence[Row], width: int, avail: int) -> Layout | None:
    """Fixed-height layout part for the team section, sized to fit within half of `avail`."""
    half = max(0, avail) // 2
    if half == 0:
        return None
    ls = team.lines(rows)
    wide = any(cell_len(line) > width for line in ls)
    full = 2 + len(ls) + (1 if wide else 0)
    if full <= half:
        body = [_line(""), _line(say("Team"), "bold"), *(_line(line) for line in ls)]
        if wide:
            body.append(_line(say("Rows cut at the right: ageha team or /team in the chat"), "grey50"))
        return Layout(Group(*body), name="team", size=full)
    if half >= 4:
        shown = half - 3
        body = [
            _line(""),
            _line(say("Team"), "bold"),
            *(_line(line) for line in ls[:shown]),
            _line(say("{n} more: ageha team or /team in the chat", n=len(ls) - shown), "grey50"),
        ]
        return Layout(Group(*body), name="team", size=half)
    body = [_line(say("Team: {n} rows: ageha team or /team in the chat", n=len(rows)), "grey50")]
    return Layout(Group(*body), name="team", size=1)


def _team_rows() -> list[Row]:
    try:
        return team.rows()
    except Exception:
        return []


def _refresh() -> tuple[list[fleet.Entry], list[Task], list[Row]]:
    return fleet.entries(), _tasks(), _team_rows()


def screen(items: list[fleet.Entry], tasks: list[Task], state: fleet.State, console: Console,
           now: float | None = None, team: Sequence[Row] = ()) -> Layout:
    now = now or time.time()
    cur = fleet.current(state, items)
    top: list = []
    head = Text(no_wrap=True)
    head.append(" ageha ", style="bold black on cyan")
    head.append(f" {time.strftime('%H:%M:%S', time.localtime(now))}  ")
    head.append(say("{n} at work", n=len(items)), style="cyan")
    top += [head, Text()]
    for e in items:
        top += _entry_rows(e, cur is not None and e.key == cur.key, now)
    if not items:
        top.append(_line(say("No agents at work"), "grey50"))
        top.append(_line("Running ageha tasks, Claude Code sessions in Rex panes and subagents appear here.", "grey50"))
    waiting = approval.waiting(tasks)
    if waiting:
        top += [Text(), _line(say("Waiting"), "bold yellow")] + [_line(f"⏸ {t.title}", "yellow") for t in waiting]
    top += _recent(tasks, 6)
    if state.typing:
        foot = Text(no_wrap=True, overflow="ellipsis")
        foot.append("› ", style="bold cyan")
        foot.append(state.buffer)
        foot.append("▏", style="cyan")
        foot_help = _line(say("Enter: send   Esc: cancel"), "grey50")
    else:
        foot = _line(state.note, "yellow") if state.note else Text()
        foot_help = _line(say("↑↓ select  Enter details  t tab  p pane  i instruct  q quit"), "grey50")
    detail_h = max(6, console.height * 55 // 100) if (state.open and cur is not None) else 0
    layout = Layout()
    parts = [Layout(Group(*top), name="list")]
    if team:
        section = _team_section(team, console.width, console.height - 2 - detail_h)
        if section is not None:
            parts.append(section)
    if state.open and cur is not None:
        body = Group(*detail_lines(cur, console.width - 2, detail_h - 2, console))
        parts.append(Layout(Panel(body, title=Text(cur.title, style="bold"), title_align="left",
                                  border_style="magenta" if cur.kind == "subagent" else "cyan", box=box.ROUNDED),
                            name="detail", size=detail_h))
    parts.append(Layout(Group(foot, foot_help), name="footer", size=2))
    layout.split_column(*parts)
    return layout


def interactive() -> int:
    """`ageha watch` in a terminal: the agents at work, refreshed live, driven by keys (ageha/fleet.py)."""
    console = Console()
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="ignore")
    state, items, tasks, team_rows, loaded = fleet.State(), [], [], [], 0.0
    try:
        tty.setcbreak(fd)
        with Live(console=console, screen=True, auto_refresh=False) as live:
            while True:
                if time.time() - loaded >= REFRESH_S:
                    items, tasks, team_rows = _refresh()
                    loaded = time.time()
                live.update(screen(items, tasks, state, console, team=team_rows), refresh=True)
                ready, _, _ = select.select([fd], [], [], TICK_S)
                if not ready:
                    continue
                for key in fleet.decode(decoder.decode(os.read(fd, 4096))):
                    for fx in fleet.press(state, key, items, rexui.block_alive):
                        if fx.action == "quit":
                            return 0
                        if fx.action == "focus" and not rexui.focus(fx.target):
                            state.note = say("Rex could not switch there.")
                        if fx.action == "send" and not rexui.send(fx.target, fx.text):
                            state.note = say("Rex could not send it.")
    except KeyboardInterrupt:
        return 0
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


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
    if not task_id and not once and console.is_terminal and sys.stdin.isatty():
        return interactive()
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
