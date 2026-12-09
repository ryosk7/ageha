"""Deterministic verification: the same entrypoint the verify-gate hook uses."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hooks"))
from verify_gate import find_entrypoint  # noqa: E402  single source of truth for the entrypoint contract

TIMEOUT_S = 900
TAIL = 120


@dataclass(frozen=True)
class Result:
    ok: bool
    label: str
    summary: str
    tail: str


def run(root: Path) -> Result:
    entry = find_entrypoint(root)
    if entry is None:
        return Result(False, "(none)", "no verification entrypoint (Makefile `verify` target or package.json "
                      "`verify` script); auto-merge requires one", "")
    try:
        p = subprocess.run(entry.argv, cwd=root, capture_output=True, text=True, timeout=TIMEOUT_S,
                           stdin=subprocess.DEVNULL)
        out, ok, summary = p.stdout + p.stderr, p.returncode == 0, f"exit {p.returncode}"
    except subprocess.TimeoutExpired:
        out, ok, summary = "", False, f"timed out after {TIMEOUT_S}s"
    return Result(ok, entry.label, summary, "\n".join(out.rstrip().splitlines()[-TAIL:]))


def acceptance(root: Path, commands: tuple[str, ...]) -> Result | None:
    """Run the orchestrator's hidden acceptance commands in the worktree; the first failure, or None."""
    for i, cmd in enumerate(commands, 1):  # summaries name the check by number: the command stays hidden
        try:
            p = subprocess.run(cmd, shell=True, cwd=root, capture_output=True, text=True, timeout=TIMEOUT_S,
                               stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return Result(False, f"acceptance #{i}", f"acceptance check #{i} timed out after {TIMEOUT_S}s", "")
        if p.returncode != 0:
            out = p.stdout + p.stderr
            return Result(False, f"acceptance #{i}", f"acceptance check #{i} exit {p.returncode}",
                          "\n".join(out.rstrip().splitlines()[-TAIL:]))
    return None
