"""ageha optimize propose: turn the newest metrics report into harness-change specs, never into changes.

An independent claude (read-only tools, cwd = the harness repository) reads the report and proposes at most three
small changes, each with the metric it should move. Every proposal is written as an ordinary task spec under
<state>/proposals/ and listed for the user; nothing runs by itself. A proposal reaches the harness only through
`ageha run`, whose verify step includes the regression suite (`ageha eval`), and evals/** plus every other judge
path is excluded here and is a human-only path in the merge policy: the optimizer cannot grade itself.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from agentkit import fit, policy, registry, runtimes, tunables
from agentkit.text import say

from . import core

REPO = Path(__file__).resolve().parent.parent

PROPOSAL = {"type": "object", "additionalProperties": False,
            "required": ["title", "problem", "evidence", "change", "allowed_paths", "expected_effect"],
            "properties": {"title": {"type": "string"}, "problem": {"type": "string"},
                           "evidence": {"type": "string"}, "change": {"type": "string"},
                           "allowed_paths": {"type": "array", "items": {"type": "string"}},
                           "expected_effect": {"type": "string"}}}
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["proposals"],
          "properties": {"proposals": {"type": "array", "items": PROPOSAL}}}

PROMPT = """You improve an agent harness (the repository in the current directory; read AGENTS.md and
docs/ARCHITECTURE.md first). Below is this week's metrics report. Propose at most {n} small, independent changes
that would move a measured metric in the right direction. For each: the problem, the evidence in the report
(quote the numbers), the change, the files it may touch (allowed_paths, as narrow as possible) and the expected
effect on which metric. Propose nothing without evidence in the report; an empty list is a fine answer.
Never propose changes to tests, evals/, Makefile, policy or CI files: they judge the harness and are not yours.

REPORT:
{report}
"""


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "proposal"


def admissible(p: dict) -> str | None:
    """Why a proposal is rejected, or None. Judge paths and tests are never the optimizer's to change."""
    paths = [x for x in p.get("allowed_paths", []) if isinstance(x, str) and x.strip()]
    if not paths:
        return "no allowed_paths"
    for path in paths:
        if policy.match(path, policy.JUDGE_GLOBS) or path.startswith(("tests/", "hooks/test_")) or "*" in path:
            return f"touches a judge path or is too broad: {path}"
    return None


def to_spec(p: dict, report: Path) -> str:
    # JSON strings are valid YAML scalars: titles and paths with ':' or '#' stay intact
    paths = "\n".join(f"  - {json.dumps(x, ensure_ascii=False)}" for x in p["allowed_paths"])
    return (f"---\ntitle: {json.dumps(p['title'], ensure_ascii=False)}\nallowed_paths:\n{paths}\n---\n\n"
            f"## Goal\n{p['change']}\n\n## Why\n{p['problem']}\n\nEvidence ({report.name}): {p['evidence']}\n\n"
            f"Expected effect: {p['expected_effect']}\n\n## Out of scope\nTests, evals, the Makefile, policy and CI.\n")


def propose(report: Path | None = None) -> tuple[list[Path], list[str]]:
    report = report or core.pending() or _latest_report()
    if not report:
        raise SystemExit(say("No report yet. Run `ageha optimize run` first."))
    out_dir = core.state_dir() / "proposals"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    model = fit.judge("propose", registry.load())
    reply = runtimes.call(model, runtimes.Request(PROMPT.format(n=tunables.value("optimizer_max_proposals"), report=report.read_text()), REPO,
                                                  out_dir / f"{stamp}-proposer.log", schema=SCHEMA, access="read",
                                                  timeout_s=fit.agent_timeout_s()))
    proposals = (reply.structured or {}).get("proposals") or []
    written, rejected = [], []
    for p in proposals[:tunables.value("optimizer_max_proposals")]:
        why = admissible(p)
        if why:
            rejected.append(f"{p.get('title', '?')}: {why}")
            continue
        f = out_dir / f"{stamp}-{_slug(p['title'])}.md"
        f.write_text(to_spec(p, report))
        written.append(f)
    return written, rejected


def _latest_report() -> Path | None:
    reports = sorted(core.state_dir().glob("report-*.md"))
    return reports[-1] if reports else None
