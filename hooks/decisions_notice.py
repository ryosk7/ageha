#!/usr/bin/env python3
"""SessionStart hook (startup, resume, clear, compact): give the orchestrator the person's decisions and the
roadmaps in progress, every time its context starts or is rebuilt.

Decisions that lived only in a conversation were lost at compaction and after /clear, or were overridden by
older notes (audit 2026-12-11). The ledger is the durable source (agentkit/decisions.py); this hook makes sure
the orchestrator reads it again whenever its memory of the conversation is gone. Sources: this repository's
ledger (ageha's own decisions), the ledger of the repository the session starts in (when it has one), and the
person's private ledger (~/.config/ageha/decisions). Skipped for agent-to-agent sessions (AGENT_TO_AGENT=1):
pipeline agents get the relevant entries with their task instead.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


def _repo_root(cwd: str) -> Path | None:
    p = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


def ledgers(cwd: str) -> list[tuple[str, Path]]:
    """(label, directory) of every ledger that applies, without duplicates."""
    from agentkit import decisions
    out, seen = [], set()
    for label, root in (("ageha", HERE), ("this repository", _repo_root(cwd))):
        if root is not None:
            d = (root / decisions.DIR).resolve()
            if d.is_dir() and d not in seen:
                seen.add(d)
                out.append((label, d))
    personal = decisions.personal_dir()
    if personal.is_dir():
        out.append(("personal (never commit these)", personal))
    return out


def notice(cwd: str) -> str:
    from agentkit import decisions, roadmap
    parts = []
    for label, d in ledgers(cwd):
        entries = [e for e in decisions.load_dir(d) if e.status != "superseded"]
        if not entries:
            continue
        lines = [f"Decision ledger, {label} ({d}):"]
        open_ = [e for e in entries if e.status == "open"]
        if open_:
            lines.append("  Open questions (ask the person; never settle them yourself):")
            lines += [f"  - {e.id} [{e.area}] {e.statement}" for e in open_]
        lines.append("  Decisions (built: done/partial/none):")
        lines += [f"  - {e.id} [{e.area}, {e.built}] {e.statement}" for e in entries if e.status == "active"]
        parts.append("\n".join(lines))
        maps = roadmap.load_dir(d.parent.parent / roadmap.DIR)
        for r in maps.values():
            active = [s for s in r.steps if s.status in ("doing", "todo")]
            if active:
                parts.append(f"Roadmap {r.name} ({r.goal}): " + "; ".join(f"{s.id} {s.title} ({s.status})"
                                                                         for s in active))
    if not parts:
        return ""
    rules = ("These are the person's decisions. Before you write a spec, a plan or a report, read the entries of "
             "the areas it touches and do not contradict them; a spec names its `roadmap` step and `areas`. A change "
             "of scope or of a decision needs the person's OK before it happens: ask, then record it as a new "
             "decision the same turn. A memory note that disagrees with the ledger is stale: fix the note.")
    return rules + "\n\n" + "\n\n".join(parts)


def main() -> int:
    if os.environ.get("AGENT_TO_AGENT") == "1":
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        payload = {}
    try:
        text = notice(payload.get("cwd") or os.getcwd())
    except Exception as e:  # a broken ledger must be visible, not silently skipped
        print(json.dumps({"systemMessage": f"decisions_notice: the decision ledger cannot be read "
                                           f"({type(e).__name__}): {e}"}))
        return 0
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}},
                         ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
