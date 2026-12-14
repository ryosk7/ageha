"""Roadmaps: a goal broken into small steps, each one an internal PR (docs/roadmaps/<name>.md).

    ---
    name: process
    goal: A goal given to ageha ends merged, without the failure modes of 2026-12-10.
    ---
    (free text: context, rules)

    ### S1: The builder can stop and consult
    status: done            # todo | doing | done | dropped
    pr: 12                  # optional
    purpose: Why this step exists, in one or two sentences.

A spec names its step in its front matter (`roadmap: process/S1`). The task then carries the goal and the
step's purpose to every role, the intent review asks "is this the right change for this step?" before the
code review, and the same text opens the pull request (agentkit/task.py).
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import yaml

DIR = "docs/roadmaps"
STEP = re.compile(r"^### (S[0-9]+): (.+)$")
STATUSES = ("todo", "doing", "done", "dropped")
REF = re.compile(r"^([a-z0-9][a-z0-9-]*)/(S[0-9]+)$")


class RoadmapError(ValueError):
    pass


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    status: str
    purpose: str
    pr: str = ""


@dataclass(frozen=True)
class Roadmap:
    name: str
    goal: str
    steps: tuple[Step, ...]

    def step(self, step_id: str) -> Step:
        for s in self.steps:
            if s.id == step_id:
                return s
        raise RoadmapError(f"roadmap {self.name} has no step {step_id}")


def parse(name: str, text: str) -> Roadmap:
    if not text.startswith("---\n"):
        raise RoadmapError(f"{name}: must start with '---' front matter (name, goal)")
    end = text.find("\n---", 4)
    if end < 0:
        raise RoadmapError(f"{name}: front matter is not closed")
    try:
        meta = yaml.safe_load(text[4:end]) or {}
    except yaml.YAMLError as e:
        raise RoadmapError(f"{name}: front matter is not valid YAML: {e}") from e
    if not isinstance(meta, dict) or set(meta) - {"name", "goal"}:
        raise RoadmapError(f"{name}: front matter takes exactly name and goal")
    rname, goal = str(meta.get("name") or ""), str(meta.get("goal") or "").strip()
    if Path(name).stem != rname or not re.match(r"^[a-z0-9][a-z0-9-]*$", rname):
        raise RoadmapError(f"{name}: name must be lowercase-with-dashes and match the file name")
    if not goal:
        raise RoadmapError(f"{name}: goal is empty")
    steps, current = [], None
    for line in text[end + 4:].splitlines():
        m = STEP.match(line.rstrip())
        if m:
            current = {"id": m.group(1), "title": m.group(2).strip(), "status": "", "purpose": "", "pr": ""}
            steps.append(current)
            continue
        if line.startswith("## "):
            current = None
            continue
        if current is not None:
            fm = re.match(r"^(status|purpose|pr):\s*(.*)$", line.strip())
            if fm and not current[fm.group(1)]:
                current[fm.group(1)] = fm.group(2).strip()
            elif current["purpose"] and line.strip() and not fm and line.startswith("  "):
                current["purpose"] += " " + line.strip()  # an indented continuation of purpose
    if not steps:
        raise RoadmapError(f"{name}: no steps (### S1: title)")
    seen = set()
    for s in steps:
        if s["id"] in seen:
            raise RoadmapError(f"{name}: step {s['id']} appears twice")
        seen.add(s["id"])
        if s["status"] not in STATUSES:
            raise RoadmapError(f"{name}: {s['id']} status must be one of {STATUSES}")
        if not s["purpose"]:
            raise RoadmapError(f"{name}: {s['id']} has no purpose")
    return Roadmap(rname, goal, tuple(Step(**s) for s in steps))


def load_dir(path: Path) -> dict[str, Roadmap]:
    if not path.is_dir():
        return {}
    return {f.stem: parse(f.name, f.read_text()) for f in sorted(path.glob("*.md"))}


def load_at(repo: Path, sha: str, name: str) -> Roadmap:
    p = subprocess.run(["git", "-C", str(repo), "show", f"{sha}:{DIR}/{name}.md"], capture_output=True, text=True)
    if p.returncode != 0:
        raise RoadmapError(f"no roadmap {DIR}/{name}.md at {sha[:8]}")
    return parse(f"{name}.md", p.stdout)


def split_ref(ref: str) -> tuple[str, str]:
    m = REF.match(ref)
    if not m:
        raise RoadmapError(f"roadmap reference must look like name/S3, got {ref!r}")
    return m.group(1), m.group(2)


def prompt_section(r: Roadmap, step_id: str) -> str:
    """What every role is told about where this task sits."""
    s = r.step(step_id)
    others = "; ".join(f"{x.id} {x.title} ({x.status})" for x in r.steps if x.id != s.id)
    return (f"ROADMAP {r.name}: {r.goal}\n"
            f"THIS TASK IS STEP {s.id}: {s.title}\nPURPOSE OF THIS STEP: {s.purpose}\n"
            f"Other steps: {others}\n"
            "Judge the work by this purpose and the goal, not only by the letter of the spec: a task serves the "
            "step when it moves the step forward; it need not complete the step.\n\n")


# ---------------------------------------------------------------- progress derived from the task records (D-0065)

STOPPED = ("escalated", "contract_rejected", "error")
_SPEC_ROADMAP = re.compile(r"^roadmap:\s*['\"]?([^'\"\s#]+)", re.M)


def _task_step(t) -> tuple[str, str] | None:
    """(roadmap, step) named by the `roadmap:` front-matter line of the task's spec.md, or None."""
    try:
        text = (t.dir / "spec.md").read_text()
    except (OSError, UnicodeDecodeError):
        return None
    end = text.find("\n---", 4)
    if not text.startswith("---\n") or end < 0:
        return None
    m = _SPEC_ROADMAP.search(text[4:end])
    ref = REF.match(m.group(1)) if m else None
    return (ref.group(1), ref.group(2)) if ref else None


def _merged_key(entry: str) -> tuple:
    """PR numbers first, by value; then commits and ids, by text."""
    return (0, int(entry), "") if entry.isdigit() else (1, 0, entry)


def progress(roadmaps: dict[str, Roadmap], tasks) -> list[dict]:
    """One dict per step of every roadmap, in file order: the status written in the file next to the tasks that
    merged, run or stopped for the step (from their specs' `roadmap:` line), and the status derived from them."""
    from . import store
    steps = {(r.name, s.id) for r in roadmaps.values() for s in r.steps}
    named = [(t, ref) for t in tasks if (ref := _task_step(t)) in steps]
    merged_at: dict[str, list[float]] = {}
    for t, _ in named:
        if t.status == "merged":
            merged_at.setdefault(t.title, []).append(t.created)
    out = []
    for r in roadmaps.values():
        for s in r.steps:
            merged, running, stopped = [], [], []
            for t in (t for t, ref in named if ref == (r.name, s.id)):
                if t.status == "merged":
                    if t.pr_url:
                        merged.append(t.pr_url.rstrip("/").rsplit("/", 1)[-1])
                    else:
                        merged.append(t.merge_commit[:7] if t.merge_commit else store.short_id(t.id))
                elif t.status == "running":
                    running.append(store.short_id(t.id))
                elif t.status in STOPPED and not any(c > t.created for c in merged_at.get(t.title, [])):
                    stopped.append(store.short_id(t.id))
            merged.sort(key=_merged_key)
            derived = "done" if s.status == "done" else "doing" if merged or running else s.status
            out.append({"roadmap": r.name, "step": s.id, "title": s.title, "written": s.status,
                        "merged": merged, "running": running, "stopped": stopped, "derived": derived})
    return out


def progress_lines(rows: list[dict]) -> list[str]:
    """`name/Sn  derived  (written)  title  merged: #a #b  running: id  stopped: id`, empty parts omitted."""
    lines = []
    for row in rows:
        parts = [f"{row['roadmap']}/{row['step']}", row["derived"], f"({row['written']})", row["title"]]
        if row["merged"]:
            parts.append("merged: " + " ".join(f"#{m}" if m.isdigit() else m for m in row["merged"]))
        for key in ("running", "stopped"):
            if row[key]:
                parts.append(f"{key}: " + " ".join(row[key]))
        lines.append("  ".join(parts))
    return lines
