#!/usr/bin/env python3
"""PostToolUse hook (Edit / Write / MultiEdit): check the edited file at once and hand a short error back.

Exists because the local implementer otherwise finds a syntax error only at `make verify`, many turns later, after
building on top of it. Cheap, file-local checks only: Python compiles, JSON parses, YAML parses (when PyYAML is
installed), shell scripts pass `sh -n`. Anything else, and any internal problem, passes silently: this hook must
never block an edit it cannot judge (the verify gate at Stop is the real gate).
Output on failure: {"decision": "block", "reason": "<file>: <first error lines>"}, which Claude Code shows to the
agent as feedback on its edit.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

TOOLS = {"Edit", "Write", "MultiEdit"}
MAX_REASON = 1200


def check(path: Path) -> str | None:
    """An error message, or None when the file is fine or cannot be judged."""
    if not path.is_file():
        return None
    suffix = path.suffix.lower()
    text = path.read_text(errors="replace")
    if suffix == ".py":
        try:
            compile(text, str(path), "exec")
        except SyntaxError as e:
            return f"SyntaxError: {e.msg} (line {e.lineno}, column {e.offset})"
    elif suffix == ".json":
        try:
            json.loads(text)
        except ValueError as e:
            return f"invalid JSON: {e}"
    elif suffix in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError:
            return None
        try:
            yaml.safe_load(text)
        except yaml.YAMLError as e:
            return f"invalid YAML: {str(e)[:400]}"
    elif suffix == ".sh" or text.startswith("#!/bin/sh") or text.startswith("#!/bin/bash"):
        p = subprocess.run(["sh", "-n", str(path)], capture_output=True, text=True, timeout=10)
        if p.returncode != 0:
            return "shell syntax error: " + p.stderr.strip()[:400]
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if payload.get("tool_name") not in TOOLS:
            return 0
        file_path = (payload.get("tool_input") or {}).get("file_path")
        if not file_path:
            return 0
        p = Path(file_path)
        if not p.is_absolute():
            p = Path(payload.get("cwd") or ".") / p
        err = check(p)
    except Exception:  # never block an edit because of the hook itself
        return 0
    if err:
        reason = f"{file_path}: {err}. Fix this before continuing."[:MAX_REASON]
        print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
