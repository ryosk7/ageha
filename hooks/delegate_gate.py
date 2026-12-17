#!/usr/bin/env python3
"""Claude Code PreToolUse hook for the orchestrator (host `claude` only, never an implementer agent).

Denies Edit / Write / MultiEdit / NotebookEdit on files inside a git repository,
except documentation (DOC_SUFFIXES), so implementation goes to the implementer agent via
`ageha run`. Files outside git repositories (machine config, scratch) are allowed.

The user can lift the rule for one session by launching `CLAUDE_DIRECT_EDIT=1 claude`,
or for one repository by running `ageha config set --project direct_edit on` at a
terminal; the agent cannot enable either on its own. Edits to `settings.json` and
`projects/*.json` in the ageha settings directory are always denied.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
GATED_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
DOC_SUFFIXES = {".md", ".mdx", ".rst", ".txt", ".adoc"}

REASON = (
    "Orchestrator rule: Claude designs, the implementer agent implements. {path} is inside the git repository {root}, "
    "so do not edit it yourself. Write a spec (front matter: title, allowed_paths) and run "
    "`agent-task run -C {root} spec.md` in the background: it gets the contract reviewed, has the implementer model (chosen from models.json) implement in a "
    "worktree, verifies, runs an independent adversarial review, and merges only if the policy allows. "
    "Docs ({docs}) and files outside git repositories may be edited directly. "
    "Do not work around this with shell redirection or sed. If the pipeline cannot do the task, tell the user; "
    "only the user can allow direct edits, by relaunching with CLAUDE_DIRECT_EDIT=1 "
    "or running `ageha config set --project direct_edit on` at a terminal."
)
SETTINGS_REASON = (
    "{path} is an ageha settings file and may not be edited directly. "
    "Use `ageha config` at a terminal instead."
)
SETTINGS_ERROR_REASON = (
    "Delegate gate could not load ageha settings and denied the edit to fail closed. "
    "See the system message for the error."
)


def _load_settings():
    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)
    from agentkit import settings
    return settings


def _is_settings_file(path: Path, settings_mod) -> bool:
    resolved = path.resolve()
    if resolved == settings_mod.user_file().resolve():
        return True
    projects_dir = (settings_mod.base_dir() / "projects").resolve()
    return resolved.parent == projects_dir and resolved.suffix.lower() == ".json"


def _deny(reason: str, error: Exception | None = None) -> dict:
    out: dict = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                        "permissionDecision": "deny",
                                        "permissionDecisionReason": reason}}
    if error is not None:
        out["systemMessage"] = f"delegate gate settings error ({type(error).__name__}): {error}"
    return out


def git_root(path: Path) -> Path | None:
    d = path if path.is_dir() else path.parent
    while not d.exists():  # a file being created in a new directory
        d = d.parent
    p = subprocess.run(["git", "-C", str(d), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(p.stdout.strip()) if p.returncode == 0 else None


def _evaluate(payload: dict) -> dict | None:
    """Return a PreToolUse hook output dict to deny, or None to allow."""
    if payload.get("tool_name") not in GATED_TOOLS:
        return None
    inp = payload.get("tool_input") or {}
    raw = inp.get("file_path") or inp.get("notebook_path")
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = Path(payload.get("cwd") or os.getcwd()) / path
    try:
        settings_mod = _load_settings()
        protected = _is_settings_file(path, settings_mod)
    except Exception as e:
        return _deny(SETTINGS_ERROR_REASON, error=e)
    if protected:
        return _deny(SETTINGS_REASON.format(path=path))
    if os.environ.get("CLAUDE_DIRECT_EDIT") == "1":
        return None
    if path.suffix.lower() in DOC_SUFFIXES:
        return None
    root = git_root(path)
    if root is None:
        return None
    reason = REASON.format(path=path, root=root, docs=", ".join(sorted(DOC_SUFFIXES)))
    try:
        proj_root = settings_mod.project_root(root)
        if proj_root is not None and settings_mod.project(proj_root).get("direct_edit") == "on":
            return None
    except Exception as e:
        return _deny(reason, error=e)
    return _deny(reason)


def decide(payload: dict) -> str | None:
    """Return a deny reason, or None to allow."""
    out = _evaluate(payload)
    return out["hookSpecificOutput"]["permissionDecisionReason"] if out else None


def main() -> int:
    try:
        out = _evaluate(json.load(sys.stdin))
    except Exception as e:  # a broken guard must be visible, not silently open
        print(json.dumps({"systemMessage": f"delegate gate hook error ({type(e).__name__}): {e}"}))
        return 0
    if out:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
