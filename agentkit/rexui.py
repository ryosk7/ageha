"""A Rex tab per task, so the work is visible where the user already is.

When the pipeline runs inside Rex (REX_BLOCK is set), each task opens a tab in that session without taking focus:

  ┌───────────────────────────────┬────────────────────┐
  │ ageha watch ID                │ ageha watch ID     │
  │ steps, rounds, findings       │   --feed           │
  │                               │ live agent actions │
  │                               ├────────────────────┤
  │                               │ shell in the       │
  │                               │ task's worktree    │
  └───────────────────────────────┴────────────────────┘

The tab's name carries the state (● running, ✓ merged, ⏸ waiting for a person, ✗ stopped). A merged or discarded
task's tab closes; the others stay for reading. The `ageha` tab (the dashboard of every task) opens with the first
task tab. Everything here is best effort: Rex being absent or failing never affects a task. AGEHA_REX=0 turns it off.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from .store import Status, Task

AGEHA = str(Path(__file__).resolve().parent.parent / "bin" / "ageha")
DASHBOARD = "ageha"
GLYPH = {Status.RUNNING: "●", Status.MERGED: "✓", Status.NEEDS_HUMAN: "⏸", Status.DISCARDED: "·"}
TITLE_COLUMNS = 28


def available() -> bool:
    return bool(os.environ.get("REX_BLOCK")) and os.environ.get("AGEHA_REX", "1") != "0" and bool(shutil.which("rex"))


def _rex(*args: str) -> dict | None:
    try:
        p = subprocess.run(["rex", *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0:
        return None
    try:
        return json.loads(p.stdout) if p.stdout.strip().startswith("{") else {}
    except ValueError:
        return {}


def label(t: Task) -> str:
    title = t.title if len(t.title) <= TITLE_COLUMNS else t.title[:TITLE_COLUMNS - 1] + "…"
    return f"{GLYPH.get(t.status, '✗')} {title}"


def _window_labels() -> dict[str, str]:
    d = _rex("window", "ls", "--json") or {}
    return {w.get("label", ""): w.get("window_id", "") for w in d.get("windows", [])}


def ensure_dashboard() -> None:
    if DASHBOARD not in _window_labels():
        _rex("window", "new", DASHBOARD, "--focus=false", "--json", "--", AGEHA, "watch")


def open_task(t: Task) -> None:
    if not available():
        return
    ensure_dashboard()
    w = _rex("window", "new", label(t), "--focus=false", "-c", t.worktree, "--json", "--", AGEHA, "watch", t.id)
    if not w or not w.get("block_ids"):
        return
    t.rex_window = w.get("window_id")
    t.save()
    main = w["block_ids"][0]
    feed = _rex("split", "-b", main, "--split=right", "--ratio", "38", "--focus=false", "--label", "activity",
                "--json", "--", AGEHA, "watch", t.id, "--feed")
    if feed and feed.get("block_ids"):
        _rex("split", "-b", feed["block_ids"][0], "--split=below", "--ratio", "35", "--focus=false",
             "--label", "worktree", "-c", t.worktree, "--json")


def finish(t: Task) -> None:
    """Show the outcome in the tab's name; close it when nothing is left to look at (merged or discarded)."""
    if not t.rex_window or not available():
        return
    if t.status in (Status.MERGED, Status.DISCARDED):
        _rex("window", "close", t.rex_window)
    else:
        _rex("window", "rename", t.rex_window, label(t))
