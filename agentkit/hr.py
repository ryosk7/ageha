"""HR (roadmap team/S4, D-0050): measures each reviewer's missed findings and proposes, never changes, the cast.

A chance is a `reviewed` event with two or more reviewers in which some reviewer had a `blocking` finding: each
reviewer of that event gets a chance, and those with no blocking finding of their own also get a miss. Reviewer
names are keyed as recorded (a second session `name#2` is its own row). Findings downgraded to `minor` before
the event was written are not blocking and give no chance.

Recruiting (team/S13, D-0069): once a day the architect reads a digest of the whole record and proposes hires for
recurring work no bot owns and retirements of unused bots. Each proposal is filed for chief as an open issue of a
kind in PROPOSAL_KINDS (the improvement bot leaves those alone); a hire's drafted AGENTS.md is written under
store.ROOT/hr/<name>/, never into the bots dir. Model text is never run.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import yaml

from . import agents, bots, events, fit, flow, issues, roadmap, store, task, tunables


def missed(now: float, days: int = 14) -> dict[str, tuple[int, int]]:
    """Per reviewer name, (missed, chances) over the `reviewed` events of the last `days` days."""
    since = now - days * 86400
    counts: dict[str, list[int]] = {}
    for task_id in events.task_ids():
        for e in events.for_task(task_id):
            if e.type != "reviewed" or e.ts < since:
                continue
            reviewers = e.payload.get("reviewers") or []
            if len(reviewers) < 2:
                continue
            found = {f.get("reviewer") for f in e.payload.get("findings") or [] if f.get("severity") == "blocking"}
            if not found:
                continue
            for name in reviewers:
                c = counts.setdefault(name, [0, 0])
                c[1] += 1
                c[0] += name not in found
    return {name: (m, c) for name, (m, c) in sorted(counts.items())}


def _named(now: float) -> list[tuple[str, str]]:
    least = tunables.value("calibration_min_blocking")
    return [(name, f"{name} missed {m} of {c} blocking findings other reviewers found in 14 days; "
                   "propose another model for the review role")
            for name, (m, c) in missed(now).items() if c >= least and m / c > 0.5]


def proposals(now: float) -> list[str]:
    """One line per reviewer with enough chances that missed more than half of them."""
    return [line for _, line in _named(now)]


def run(now: float, act: bool) -> list[str]:
    """The proposals; with `act`, each is filed in the issue store (one open issue per reviewer, by its key)."""
    named = _named(now)
    if act:
        for name, line in named:
            issues.file(title=line[:100], body=line, kind="hr_proposal", filed_by="hr", key=f"hr:review:{name}")
    return [line for _, line in named]


PROPOSAL_KINDS = ("hr_hire", "hr_retire")
_PR = re.compile(r"\(#\d+\)\s*$")
_STR = {"type": "string"}
_STRS = {"type": "array", "items": _STR}
RECRUIT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["hires", "retire"],
    "properties": {
        "hires": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["name", "title", "role", "tools", "owns", "triggers", "instructions", "evidence"],
            "properties": {"name": _STR, "title": _STR, "role": {"enum": list(bots.ROLES)},
                           "tools": {"enum": list(bots.TOOLS)}, "owns": _STRS, "triggers": _STRS,
                           "instructions": _STR, "evidence": _STRS}}},
        "retire": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "evidence"],
            "properties": {"name": _STR, "evidence": _STRS}}}}}
RECRUIT_INSTRUCTION = """\
You are HR. Read the digest of the record below. Find work that recurs (two or more times) and that no current bot
owns, or that chief or the person did by hand. For each, propose one bot: name (lowercase-with-dashes), title, role,
tools, the issue kinds it owns, its triggers ("daily", "weekly" or "event:<issue kind>") and its instructions (the
body of its AGENTS.md). Propose retiring a bot only when the digest shows no use of it. Quote the digest lines that
are your evidence. When nothing qualifies, answer with empty lists.
"""


def _stamp() -> Path:
    return store.ROOT / "hr" / "last_recruit"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _section(title: str, lines: list[str]) -> str:
    return f"## {title}\n" + "".join(f"{line}\n" for line in lines[:tunables.value("hr_digest_section_lines")])


def _issue_lines(since: float) -> list[str]:
    out = []
    for i in reversed(issues.all()):
        if i.created < since:
            continue
        last = i.history[-1] if i.history else {}
        out.append(f"{i.id} {i.kind} filed_by={i.filed_by} state={i.state} owner={i.owner or '-'} "
                   f"last: {last.get('who', '')} {issues.one_line(str(last.get('text', '')))[:200]}")
    return out


def _by_hand(repo: Path) -> list[str]:
    r = subprocess.run(["git", "-C", str(repo), "log", "--since=14.days", "--format=%s", "main"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return []
    return [s for s in r.stdout.splitlines() if s.strip() and not _PR.search(s)]


def _chat(since: float) -> list[str]:
    from ageha import chatlog
    db = chatlog.state_dir() / "chat.db"
    if not db.is_file():
        return []
    con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT text FROM messages WHERE author = 'you' AND ts >= ? ORDER BY ts DESC",
                           (since,)).fetchall()
    finally:
        con.close()
    return [issues.one_line(text)[:200] for (text,) in rows]


def _decisions(repo: Path, now: float) -> list[str]:
    since = dt.date.fromtimestamp(now) - dt.timedelta(days=30)
    out = []
    for f in sorted((repo / "docs" / "decisions").glob("D-*.md"), reverse=True):
        text = f.read_text(encoding="utf-8")
        if not text.startswith("---\n") or (end := text.find("\n---", 4)) < 0:
            continue
        meta = yaml.safe_load(text[4:end]) or {}
        date = meta.get("date")
        if not isinstance(date, dt.date) or date < since:
            continue
        body = issues.one_line(text[end + 4:].lstrip("-\n"))
        out.append(f"{meta.get('id', f.stem)} {date}: {body.split('. ')[0][:200]}")
    return out


def _todo_steps(repo: Path) -> list[str]:
    return [f"{r.name}/{s.id}: {s.title}" for r in roadmap.load_dir(repo / roadmap.DIR).values()
            for s in r.steps if s.status == "todo"]


def _hygiene(now: float) -> list[str]:
    from agenthygiene import cli, config
    today = dt.date.fromtimestamp(now)
    return cli.collect(config.load(), today).lines(today)


def digest(now: float, repo: Path) -> str:
    """The record HR reads, in plain text sections of at most SECTION_LINES lines each, newest first."""
    since = now - 14 * 86400
    return "\n".join([
        _section("Issues, last 14 days", _issue_lines(since)),
        _section("Stopped tasks, last 14 days", flow.lines(flow.summary(store.all_tasks(), since), 14)),
        _section("Work by hand (direct commits on main), last 14 days", _by_hand(repo)),
        _section("The person's chat messages, last 14 days", _chat(since)),
        _section("Decisions, last 30 days", _decisions(repo, now)),
        _section("Roadmap steps to do", _todo_steps(repo)),
        _section("Instructions and memory (agent hygiene)", _hygiene(now)),
        _section("Current bots", [f"{b.name}: {b.title} (role {b.role}, tools {b.tools})" for b in bots.all()]),
    ])


def due(now: float) -> bool:
    """True when recruiting has not run within `hr_recruit_every_s` (24 h to start)."""
    f = _stamp()
    return not f.is_file() or now - f.stat().st_mtime >= tunables.value("hr_recruit_every_s")


def _draft(h: dict) -> str:
    meta = yaml.safe_dump({k: h[k] for k in ("name", "title", "role", "tools", "owns", "triggers")},
                          sort_keys=False, allow_unicode=True)
    return f"---\n{meta}---\n{str(h['instructions']).strip()}\n"


def recruit(now: float, repo: Path, act: bool) -> list[str]:
    """One architect call over the digest; one line per proposal. With `act`, each proposal is filed for chief
    (one open issue per bot name, by its key), each hire's AGENTS.md draft is written under store.ROOT/hr/<name>/,
    and the stamp `due` reads is written once the call returned, failed or not."""
    try:
        architect = task._available_cast().architect
    except fit.NoModel:
        architect = None
    if architect is None:
        return ["no architect in service"]
    work = store.ROOT / "hr" / "recruit"
    scratch = work / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    prompt = f"{RECRUIT_INSTRUCTION}\n# The record\n{digest(now, repo)}"
    try:
        answer = agents.judge_call(architect, "architect", repo, prompt, RECRUIT_SCHEMA, work / "architect.log",
                                   scratch)
    except agents.AgentError as e:
        return [f"architect failed ({e.kind}): {issues.one_line(str(e))}"]
    finally:
        if act:
            _write(_stamp(), f"{time.time()}\n")
    existing = {b.name for b in bots.all()}
    out = []
    for h in answer.get("hires") or []:
        name = str(h.get("name", ""))
        if (name in existing or not bots.NAME.fullmatch(name) or h.get("role") not in bots.ROLES
                or h.get("tools") not in bots.TOOLS):
            continue
        evidence = [str(e) for e in h.get("evidence") or []]
        owns, triggers = [str(k) for k in h.get("owns") or []], [str(t) for t in h.get("triggers") or []]
        line = (f"hire {name} ({h['role']}, tools {h['tools']}): {issues.one_line(str(h.get('title', '')))}; "
                f"owns {', '.join(owns) or '-'}; triggers {', '.join(triggers) or '-'}")
        if act:
            draft = _draft(h)
            body = (f"{line}\n\nEvidence:\n" + "".join(f"- {e}\n" for e in evidence)
                    + f"\nDrafted AGENTS.md:\n\n{draft}")
            issues.file(title=line[:100], body=body, kind="hr_hire", filed_by="hr", key=f"hire:{name}")
            _write(store.ROOT / "hr" / name / "AGENTS.md", draft)
        out.append(line)
    for r in answer.get("retire") or []:
        name = str(r.get("name", ""))
        if name not in existing:
            continue
        evidence = [str(e) for e in r.get("evidence") or []]
        line = f"retire {name}: {issues.one_line(evidence[0]) if evidence else 'no evidence of use'}"
        if act:
            body = f"{line}\n\nEvidence:\n" + "".join(f"- {e}\n" for e in evidence)
            issues.file(title=line[:100], body=body, kind="hr_retire", filed_by="hr", key=f"retire:{name}")
        out.append(line)
    return out
