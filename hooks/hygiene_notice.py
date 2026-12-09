#!/usr/bin/env python3
"""SessionStart hook: tell the agent (and the user) about stale instructions, budget overruns and a pending
memory review, so stale guidance is fixed instead of silently followed. Silent when everything is fine.
Skipped for agent-to-agent sessions (AGENT_TO_AGENT=1), which are short-lived pipeline workers."""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    if os.environ.get("AGENT_TO_AGENT") == "1":
        return 0
    try:
        from agentkit.text import msg
        from agenthygiene import cli, config, review
        today = dt.date.today()
        f = cli.collect(config.load(), today)
        parts = []
        if f.failing:
            bad = [ln for ln in f.lines(today) if "needs review" not in ln and not ln.endswith(" OK")]
            parts.append(msg("hygiene.notice.failing") + "\n" + "\n".join(f"- {b}" for b in bad))
        if f.due_memories:
            parts.append(msg("hygiene.notice.due") + "\n"
                         + "\n".join(f"- {m.review_by}: {m.path}" for m in f.due_memories))
        pending = review.pending_report()
        if pending:
            parts.append(msg("hygiene.notice.pending_review", path=pending))
        from agentoptimize import core as optimize
        report = optimize.pending()
        if report:
            parts.append(msg("hygiene.notice.pending_optimize", path=report))
        if not parts:
            return 0
        print(json.dumps({"systemMessage": "agent-hygiene: " + " / ".join(p.splitlines()[0] for p in parts),
                          "hookSpecificOutput": {"hookEventName": "SessionStart",
                                                 "additionalContext": "\n\n".join(parts)}}, ensure_ascii=False))
    except Exception as e:  # a broken notice must be visible, not silently skipped
        print(json.dumps({"systemMessage": f"agent-hygiene hook error ({type(e).__name__}): {e}"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
