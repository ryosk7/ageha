#!/usr/bin/env python3
"""Claude Code PreToolUse hook for the orchestrator (host `claude` only, never an implementer agent).

Denies Edit / Write / MultiEdit / NotebookEdit on files inside a git repository,
except documentation (DOC_SUFFIXES), so implementation goes to the implementer agent via
`ageha run`. Files outside git repositories (machine config, scratch) are allowed.

The user can lift the rule for one session by launching `CLAUDE_DIRECT_EDIT=1 claude`;
the agent cannot set that variable for its own process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

GATED_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
DOC_SUFFIXES = {".md", ".mdx", ".rst", ".txt", ".adoc"}

REASON = (
    "Orchestrator rule: Claude designs, the implementer agent implements. {path} is inside the git repository {root}, "
    "so do not edit it yourself. Write a spec (front matter: title, allowed_paths) and run "
    "`agent-task run -C {root} spec.md` in the background: it gets the contract reviewed, has the implementer model (chosen from models.json) implement in a "
    "worktree, verifies, runs an independent adversarial review, and merges only if the policy allows. "
    "Docs ({docs}) and files outside git repositories may be edited directly. "
    "Do not work around this with shell redirection or sed. If the pipeline cannot do the task, tell the user; "
    "only the user can allow direct edits, by relaunching with CLAUDE_DIRECT_EDIT=1."
)


def git_root(path: Path) -> Path | None:
    d = path if path.is_dir() else path.parent
    while not d.exists():  # a file being created in a new directory
        d = d.parent
    p = subprocess.run(["git", "-C", str(d), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(p.stdout.strip()) if p.returncode == 0 else None


def decide(payload: dict) -> str | None:
    """Return a deny reason, or None to allow."""
    if os.environ.get("CLAUDE_DIRECT_EDIT") == "1" or payload.get("tool_name") not in GATED_TOOLS:
        return None
    inp = payload.get("tool_input") or {}
    raw = inp.get("file_path") or inp.get("notebook_path")
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = Path(payload.get("cwd") or os.getcwd()) / path
    if path.suffix.lower() in DOC_SUFFIXES:
        return None
    root = git_root(path)
    if root is None:
        return None
    return REASON.format(path=path, root=root, docs=", ".join(sorted(DOC_SUFFIXES)))


def main() -> int:
    try:
        reason = decide(json.load(sys.stdin))
    except Exception as e:  # a broken guard must be visible, not silently open
        print(json.dumps({"systemMessage": f"delegate gate hook error ({type(e).__name__}): {e}"}))
        return 0
    if reason:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
