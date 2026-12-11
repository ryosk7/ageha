#!/usr/bin/env python3
"""PreToolUse(Bash) hook for the orchestrator: agent-to-agent CLI calls must carry AGENT_TO_AGENT.

When claude drives another agent non-interactively (any model's CLI from models.json, ageha-agent or one of
its aliases, with -p / exec) the traffic
is agent-to-agent and may be English; the Japanese gate of the driven agent must not judge it. That
exemption is the AGENT_TO_AGENT=1 marker. This hook denies such a command when it sets no AGENT_TO_AGENT
at all, so the marker cannot be forgotten. An explicit AGENT_TO_AGENT=0 is respected (e.g. to test the
gate itself). Deny, not rewrite: rewriting would need permissionDecision "allow", which skips the
user's permission rules.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
FALLBACK_AGENTS = ("claude", "codex", "agy", "ageha-agent")


def agent_commands() -> list[str]:
    """Every model's CLI plus the interactive launcher and its aliases; the fallback keeps the gate working, and
    is always included: a model resting or disabled in the local overlay still has its CLI on this machine."""
    try:
        from agentkit import registry
        names = ({m.command_name for m in registry.load().values()} | {"ageha-agent"} | set(registry.aliases())
                 | set(FALLBACK_AGENTS))
        return sorted(names, key=len, reverse=True)
    except Exception:
        return list(FALLBACK_AGENTS)


# The agent must be in command position: line start or after ; & | ( ` $( , optionally behind env assignments
# and wrappers (timeout N, nohup, env, exec, command). Mentions inside comments, strings or code don't match.
PREFIX = r"(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*|timeout\s+\S+|nohup|env|exec|command)\s+)*"
AGENT = (r"(?:^|[;&|(`]|\$\()\s*" + PREFIX + r"(?:\S*/)?(?:" + "|".join(map(re.escape, agent_commands()))
         + r")(?=\s)")
NONINTERACTIVE = re.compile(AGENT + r"[^;&|\n]*?(?:\s-p\b|\s-p=|\s--print\b|\s--prompt\b|\sexec\b)", re.M)
REASON = ("This command drives another agent non-interactively. Agent-to-agent traffic must carry the marker "
          "so the driven agent's Japanese gate does not judge it: prefix the command with `AGENT_TO_AGENT=1 ` "
          "(or `AGENT_TO_AGENT=0 ` when you are deliberately testing the gate).")


HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?^\s*\2\s*$", re.S | re.M)


def strip_heredocs(cmd: str) -> str:
    """Heredoc bodies are data (file contents, scripts for another interpreter), not shell commands."""
    return HEREDOC.sub("<<heredoc", cmd)


def decide(payload: dict) -> dict | None:
    if payload.get("tool_name") != "Bash":
        return None
    cmd = strip_heredocs((payload.get("tool_input") or {}).get("command", ""))
    if "AGENT_TO_AGENT=" in cmd or not NONINTERACTIVE.search(cmd):
        return None
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": REASON}}


def main() -> int:
    try:
        out = decide(json.load(sys.stdin))
    except Exception as e:  # visible, not silently open
        out = {"systemMessage": f"agent marker gate hook error ({type(e).__name__}): {e}"}
    if out:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
