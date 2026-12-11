"""Deterministic verification: the same entrypoint the verify-gate hook uses."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hooks"))
from verify_gate import find_entrypoint  # noqa: E402  single source of truth for the entrypoint contract
from . import tunables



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
        p = subprocess.run(entry.argv, cwd=root, capture_output=True, text=True, timeout=tunables.value("verify_timeout_s"),
                           stdin=subprocess.DEVNULL)
        out, ok, summary = p.stdout + p.stderr, p.returncode == 0, f"exit {p.returncode}"
    except subprocess.TimeoutExpired:
        out, ok, summary = "", False, f"timed out after {tunables.value('verify_timeout_s')}s"
    return Result(ok, entry.label, summary, "\n".join(out.rstrip().splitlines()[-tunables.value("verify_tail_lines"):]))


# A failure that says a dependency is missing from the environment, not that the code is wrong.
MISSING = re.compile(r"No module named|command not found|Cannot find module|ERR_MODULE_NOT_FOUND"
                     r"|not installed|executable file not found", re.IGNORECASE)


def setup_entry(root: Path) -> tuple[str, ...] | None:
    """The repository's own way to set its environment up: a Makefile `setup` target, a package.json `setup`
    script, or `npm ci` for a package-lock.json without node_modules."""
    for name in ("GNUmakefile", "makefile", "Makefile"):
        mk = root / name
        if mk.is_file() and re.search(r"(?m)^setup\s*:(?!=)", mk.read_text(errors="replace")):
            return ("make", "setup")
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            scripts = json.loads(pkg.read_text()).get("scripts") or {}
        except (ValueError, AttributeError):
            scripts = {}
        if isinstance(scripts, dict) and "setup" in scripts:
            return ("npm", "run", "--silent", "setup")
        if (root / "package-lock.json").is_file() and not (root / "node_modules").is_dir():
            return ("npm", "ci")
    return None


def repair(root: Path, failed: Result) -> Result | None:
    """When verification failed for a missing dependency and the repository says how to set itself up, run that
    (roadmap lifecycle/S5): the environment is repaired deterministically, without spending a round on it.
    None when the failure is not about the environment or there is no setup to run."""
    argv = setup_entry(root) if not failed.ok and MISSING.search(failed.tail) else None
    if argv is None:
        return None
    label = " ".join(argv)
    try:
        p = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=tunables.value("verify_timeout_s"), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return Result(False, label, f"{label} failed: {e}", "")
    return Result(p.returncode == 0, label, f"exit {p.returncode}",
                  "\n".join((p.stdout + p.stderr).rstrip().splitlines()[-tunables.value("verify_tail_lines"):]))


def acceptance(root: Path, commands: tuple[str, ...]) -> Result | None:
    """Run the orchestrator's hidden acceptance commands in the worktree; the first failure, or None."""
    for i, cmd in enumerate(commands, 1):  # summaries name the check by number: the command stays hidden
        try:
            p = subprocess.run(cmd, shell=True, cwd=root, capture_output=True, text=True, timeout=tunables.value("verify_timeout_s"),
                               stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return Result(False, f"acceptance #{i}", f"acceptance check #{i} timed out after {tunables.value('verify_timeout_s')}s", "")
        if p.returncode != 0:
            out = p.stdout + p.stderr
            return Result(False, f"acceptance #{i}", f"acceptance check #{i} exit {p.returncode}",
                          "\n".join(out.rstrip().splitlines()[-tunables.value("verify_tail_lines"):]))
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
