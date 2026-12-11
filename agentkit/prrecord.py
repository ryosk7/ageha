"""The internal PR record: one task as a reviewer and the person should read it, purpose first.

The same text opens the GitHub pull request (agentkit/task.py) and the approval screen shows its head
(ageha/views.py), so the person sees the step, its purpose and the decisions it was held to before the diff
(roadmap process/S5).
"""

from __future__ import annotations

import re

from .store import Task


def spec_goal(spec_text: str) -> str:
    """The first paragraph of the spec's `## Goal` section ("" when it has none)."""
    m = re.search(r"^## Goal[ \t]*\n+(.+?)(?:\n\s*\n|\n## |\Z)", spec_text, re.S | re.M)
    return " ".join(m.group(1).split()) if m else ""


def head_lines(t: Task) -> list[str]:
    """Where the task sits and what it was held to: the lines a reviewer and the person read first."""
    c = t.context or {}
    lines = []
    if c.get("spec_goal"):
        lines.append(f"Spec goal: {c['spec_goal']}")
    if c.get("roadmap"):
        lines.append(f"Step: {c['roadmap']} {c.get('step', '')}".rstrip())
        lines.append(f"Purpose: {c.get('purpose', '')}")
        lines.append(f"Goal: {c.get('goal', '')}")
    if c.get("decisions"):
        lines.append("Decisions held to: " + ", ".join(c["decisions"]))
    if c.get("open_questions"):
        lines.append("Open questions (not decided): " + ", ".join(c["open_questions"]))
    revision = c.get("revision", 1)  # the verdict on the spec as it is now, not on an earlier revision
    intent = next((r["intent"] for r in reversed(t.rounds) if r.get("intent") and r.get("revision", 1) == revision),
                  None)
    if intent:
        lines.append(f"Intent review: {intent['verdict']}"
                     + "".join(f"; {r['kind']}: {r['detail']} ({r.get('evidence', '')})" for r in intent.get("reasons", [])))
    elif c.get("carried_intent"):
        lines.append(f"Intent review: {c['carried_intent']['verdict']} (in {c['carried_intent']['from']}, same spec)")
    return lines


def render(t: Task, spec_text: str = "") -> str:
    out = [f"Internal PR of `ageha` task {t.id}. Implemented by {t.implementer}; independent review by "
           f"{t.team.get('reviewer', '?')}.", ""]
    head = head_lines(t)
    if head:
        out += ["## Purpose", ""] + [f"- {x}" for x in head] + [""]
    goal = spec_goal(spec_text) if not (t.context or {}).get("spec_goal") else ""
    if goal:
        out += ["## Spec goal", "", goal, ""]
    consults = [(r["round"], r["consult"]) for r in t.rounds if r.get("consult")]
    if consults:
        out += ["## Consults", ""] + [f"- round {n}: {c['kind']}: {c['proposal']}" for n, c in consults] + [""]
    out += ["## Rounds", ""]
    for r in t.rounds:
        out.append(f"- round {r['round']}: {r.get('outcome')} (verify: {r.get('verify_summary', '-')})")
        for key in ("intent_note", "note"):
            if r.get(key):
                out.append(f"  - {r[key]}")
        for f in (r.get("review") or {}).get("findings", []):
            out.append(f"  - [{f['severity']}/{f['category']}] {f['summary']}")
    if t.human_reasons:
        out += ["", "**Needs human review:**"] + [f"- {x}" for x in t.human_reasons]
    return "\n".join(out)
