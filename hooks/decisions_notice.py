#!/usr/bin/env python3
"""SessionStart hook (startup, resume, clear, compact): give the orchestrator the person's decisions and the
roadmaps in progress, every time its context starts or is rebuilt. Registered by `ageha setup` in the
orchestrator's own Claude Code config only.

Decisions that lived only in a conversation were lost at compaction and after /clear, or were overridden by
older notes (audit 2026-12-11). The ledger is the durable source (agentkit/decisions.py); this hook makes sure
the orchestrator reads it again whenever its memory of the conversation is gone. Sources: the person's private
ledger (~/.config/ageha/decisions), the ledger of the repository the session starts in and ageha's own ledger
(once per repository, whichever worktree). Skipped for agent-to-agent sessions (AGENT_TO_AGENT=1): pipeline
agents get the relevant repository entries with their task, and never the private ones.

The text is kept under MAX_CHARS (a hook's added context is cut when it grows large): open questions first,
then decisions still to build in full, then built ones by id only; anything cut is named with where to read it.
When the text is too long, the unbuilt decisions of ageha's own ledger are given by id and area only before
anything is cut.

chief's own record (roadmap team/S5: specs sent back, too big, multi-stage; agentkit/events.py chief_record) comes
right after the rules whenever a count is not zero, and is never cut. So does the count of changes merged without
the person since they last looked (roadmap team/S6, agentkit/autorevert.py unseen); it marks nothing seen.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

MAX_CHARS = 8000
LINE_CHARS = 220
RULES = ("These are the person's decisions. Before you write a spec, a plan or a report, read the entries of the "
         "areas it touches and do not contradict them; a spec names its `roadmap` step and `areas`. A change of "
         "scope or of a decision needs the person's OK before it happens: ask, then record it as a new decision the "
         "same turn. A memory note that disagrees with the ledger is stale: fix the note. Personal (P-) entries "
         "never go into specs, briefs, reviewer prompts or repository files.")


def _common_dir(path: Path) -> str | None:
    p = subprocess.run(["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                       capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def _toplevel(path: str) -> Path | None:
    p = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


def sources(cwd: str) -> list[tuple[str, Path, bool]]:
    """(label, ledger directory, personal) of every ledger that applies, one per repository."""
    from agentkit import decisions
    out = [("personal", decisions.personal_dir(), True)]
    seen = set()
    for label, root in (("ageha", HERE), ("this repository", _toplevel(cwd))):
        if root is None:
            continue
        key = _common_dir(root) or str(root.resolve())
        if key not in seen and (root / decisions.DIR).is_dir():
            seen.add(key)
            out.append((f"{label} ({root / decisions.DIR})", root / decisions.DIR, False))
    return out


def _line(e) -> str:
    text = e.statement if len(e.statement) <= LINE_CHARS else e.statement[:LINE_CHARS - 1] + "…"
    return f"- {e.id} [{e.area}] {text}"


def record() -> str:
    """chief's record as one part of the notice, "" when every count is zero."""
    from agentkit import events
    r = events.chief_record()
    if not any(r.values()):
        return ""
    return (f"chief's record (your specs): sent back {r['sent_back']}, too big {r['too_big']}, multi-stage "
            f"{r['multi_stage']}. Keep specs to one stage and within the size limits; see agent-task stats.")


def merged() -> str:
    """The count of changes merged without the person since they last looked, "" when none or unreadable."""
    from agentkit import autorevert
    try:
        n = len(autorevert.unseen(time.time()))
    except Exception:  # the count is a reminder: a broken state dir must not cost chief the decisions
        return ""
    if not n:
        return ""
    return (f"{n} changes merged without you since you last looked: `ageha merged` lists them, "
            "`ageha revert ID` undoes one.")


def notice(cwd: str) -> str:
    from agentkit import decisions, roadmap
    opens, todo, built, maps, errors = [], [], [], [], []
    try:
        head = record()
    except Exception as e:  # the record is evidence: a broken event log must not cost chief the decisions
        head = ""
        errors.append(f"- chief's record cannot be read ({type(e).__name__}): {e}")
    head = "\n\n".join(p for p in (head, merged()) if p)
    for label, d, personal in sources(cwd):
        try:
            entries = [e for e in decisions.load_dir(d, personal=personal) if e.status != "superseded"]
        except (decisions.LedgerError, OSError) as e:
            errors.append(f"- the {label.split(' (')[0]} ledger cannot be read ({type(e).__name__}): {e}")
            continue
        opens += [_line(e) for e in entries if e.status == "open"]
        mark = {"none": "", "partial": " (partly built)"}
        todo += [(_line(e) + mark[e.built], f"- {e.id} [{e.area}]" + mark[e.built], label.startswith("ageha ("))
                 for e in entries if e.status == "active" and e.built != "done"]
        built += [e.id for e in entries if e.status == "active" and e.built == "done"]
        if not personal:
            try:
                for r in roadmap.load_dir(d.parent.parent / roadmap.DIR).values():
                    active = [s for s in r.steps if s.status in ("doing", "todo")]
                    if active:
                        maps.append(f"- {r.name}: " + "; ".join(f"{s.id} {s.title} ({s.status})" for s in active))
            except (roadmap.RoadmapError, OSError) as e:
                errors.append(f"- the roadmaps of {label} cannot be read ({type(e).__name__}): {e}")
    if not (opens or todo or built or errors or head):
        return ""
    where = ", ".join(str(d) for _, d, _ in sources(cwd))
    text = _assemble(head, errors, opens, [full for full, _, _ in todo], built, maps)
    if len(text) > MAX_CHARS:
        text = _assemble(head, errors, opens, [short if ours else full for full, short, ours in todo], built, maps)
    if len(text) > MAX_CHARS:
        cut = f"\n\n[cut at {MAX_CHARS} characters: read the rest in {where}]"
        kept = RULES + ("\n\n" + head if head else "")  # the text starts with it; it is never cut
        body = text[:MAX_CHARS - len(cut)].rsplit("\n", 1)[0]
        text = (body if len(body) >= len(kept) else kept) + cut
    return text


def _assemble(head: str, errors: list[str], opens: list[str], todo: list[str], built: list[str],
              maps: list[str]) -> str:
    parts = [RULES] + ([head] if head else [])
    if errors:
        parts.append("Broken (tell the person):\n" + "\n".join(errors))
    if opens:
        parts.append("Open questions (ask the person; never settle them yourself):\n" + "\n".join(opens))
    if todo:
        parts.append("Decisions not yet fully built:\n" + "\n".join(todo))
    if built:
        parts.append("Decisions built (read the file before touching their area): " + ", ".join(built))
    if maps:
        parts.append("Roadmaps in progress:\n" + "\n".join(maps))
    return "\n\n".join(parts)


def main() -> int:
    if os.environ.get("AGENT_TO_AGENT") == "1":
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        payload = {}
    try:
        text = notice(payload.get("cwd") or os.getcwd())
    except Exception as e:  # a broken notice must be visible, not silently skipped
        print(json.dumps({"systemMessage": f"decisions_notice failed ({type(e).__name__}): {e}"}))
        return 0
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}},
                         ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
