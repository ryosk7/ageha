"""Deterministic verification: the same entrypoint the verify-gate hook uses."""

from __future__ import annotations

import subprocess
import sys
import tempfile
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


@dataclass(frozen=True)
class TestStrength:
    """Do the tests the change adds or edits fail on the original code? `catches` False means they pass there too,
    so they do not check this change (they could be deleted and nothing would notice the change undone)."""
    catches: bool
    tests: tuple[str, ...]
    detail: str


def test_strength(wt: Path, base_sha: str) -> TestStrength | None:
    """Put the change's test files onto the original code and run the same verification there.
    None when the change does not both edit code and add or edit tests (nothing to compare).

    Why: a passing `make verify` after the change says nothing about whether new tests exercise it; SWE-bench and
    Terminal-Bench require fail-before/pass-after (2026-12-10 survey). Evidence for the reviewers, not a verdict:
    a test that pins existing behaviour before a refactor legitimately passes on the original code."""
    from . import gitutil, policy
    head = gitutil.rev(wt, "HEAD")
    changed = [c for c in gitutil.changes(wt, base_sha)]
    tests = tuple(c.path for c in changed if c.status != "D" and policy.match(c.path, policy.TEST_GLOBS))
    code = [c for c in changed if not policy.match(c.path, policy.TEST_GLOBS)]
    if not tests or not code:
        return None
    with tempfile.TemporaryDirectory(prefix="ageha-strength-") as tmp:
        side = Path(tmp) / "original"
        subprocess.run(["git", "-C", str(wt), "worktree", "add", "-q", "--detach", str(side), base_sha],
                       check=True, capture_output=True)
        try:
            subprocess.run(["git", "-C", str(side), "checkout", "-q", head, "--", *tests], check=True, capture_output=True)
            r = run(side)
        finally:
            subprocess.run(["git", "-C", str(wt), "worktree", "remove", "--force", str(side)], capture_output=True)
    if r.ok:
        return TestStrength(False, tests, f"`{r.label}` passes on the original code with the new tests ({', '.join(tests)})")
    return TestStrength(True, tests, f"`{r.label}` fails on the original code with the new tests ({r.summary})")
