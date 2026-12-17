#!/usr/bin/env python3
"""Claude Code PreToolUse hook: keeps Japanese out of repositories whose content is English.

Applies to Edit / Write / MultiEdit on files inside a git repository whose ageha setting
`content_language` is "en" (`ageha config set --project content_language en`). It denies
the edit when the new text holds Hiragana, Katakana or CJK ideographs. Other repositories,
files outside repositories and removed text are never checked. A failure of the hook itself
allows the edit and shows a system message.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
JAPANESE = re.compile("[\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uff65-\uff9f]")
REASON = (
    "{path} is in a repository whose content is English (content_language = en), "
    "and the new text contains Japanese:\n{lines}\n"
    "Write the text in English, translating any quoted words."
)


def _load_settings():
    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)
    from agentkit import settings
    return settings


def _existing_dir(path: Path) -> Path:
    d = path if path.is_dir() else path.parent
    while not d.exists():  # a file being created in a new directory
        d = d.parent
    return d


def _new_texts(tool: str, inp: dict) -> list[str]:
    if tool == "Write":
        return [inp.get("content") or ""]
    if tool == "Edit":
        return [inp.get("new_string") or ""]
    if tool == "MultiEdit":
        return [e.get("new_string") or "" for e in inp.get("edits") or []]
    return []


def _evaluate(payload: dict) -> dict | None:
    """Return a PreToolUse hook output dict to deny, or None to allow."""
    tool = payload.get("tool_name")
    if tool not in ("Edit", "Write", "MultiEdit"):
        return None
    inp = payload.get("tool_input") or {}
    raw = inp.get("file_path")
    if not raw:
        return None
    offending = [line for text in _new_texts(tool, inp) for line in text.splitlines() if JAPANESE.search(line)]
    if not offending:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = Path(payload.get("cwd") or os.getcwd()) / path
    d = _existing_dir(path)
    settings = _load_settings()
    if settings.project_root(d) is None or settings.get("content_language", d) != "en":
        return None
    # the message quotes 3 lines of 120 characters at most (the spec's display limit, not a tunable)
    lines = "\n".join(f"  {line.strip()[:120]}" for line in offending[:3])
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": REASON.format(path=path, lines=lines)}}


def main() -> int:
    try:
        out = _evaluate(json.load(sys.stdin))
    except Exception as e:  # never block on the hook's own failure, but make it visible
        print(json.dumps({"systemMessage": f"english gate hook error ({type(e).__name__}): {e}"}))
        return 0
    if out:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
