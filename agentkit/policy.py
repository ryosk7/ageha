"""Merge policy: which changes may merge automatically and which need a human.

Principles (Anthropic: "if a change can modify the check that judges it, the check
is broken"; SpaceXSI: judge verifiability and reversibility separately):
  * scope       : every changed path must match the spec's allowed_paths
  * judges      : verification entrypoints, lint/type/CI config and this policy file
  * tests       : new tests may be added; existing test lines may not be removed, and
                  skip markers may not be added
  * irreversible: dependencies, migrations/SQL/schema, secrets/auth, file deletions
A repository may add globs in .agent-policy.json {"human_review": [...]}; it cannot
remove any rule here.
"""

from __future__ import annotations

import fnmatch
import json
import re
from pathlib import PurePosixPath

from .gitutil import Change

POLICY_FILE = ".agent-policy.json"

JUDGE_GLOBS = (
    "Makefile", "makefile", "GNUmakefile", "*.mk", "justfile", "Taskfile.y*ml",
    "package.json", "pyproject.toml", "setup.cfg", "tox.ini", "noxfile.py", "pytest.ini", "conftest.py",
    ".flake8", "ruff.toml", ".ruff.toml", "mypy.ini", ".mypy.ini", ".pylintrc", ".pre-commit-config.yaml",
    ".eslintrc*", "eslint.config.*", ".prettierrc*", "prettier.config.*", "biome.json*",
    "tsconfig*.json", "jest.config.*", "vitest.config.*", "playwright.config.*",
    ".golangci.y*ml", "rustfmt.toml", "clippy.toml", ".rubocop.yml",
    ".github/**", ".gitlab-ci.yml", ".circleci/**", "scripts/verify*", POLICY_FILE,
)
DEPENDENCY_GLOBS = (
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "requirements*.txt", "poetry.lock",
    "uv.lock", "Pipfile*", "go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "Gemfile", "Gemfile.lock",
    "composer.json", "composer.lock", "Dockerfile*", "docker-compose*.y*ml",
)
IRREVERSIBLE_GLOBS = (
    "**/migrations/**", "**/migrate/**", "*.sql", "**/schema.*", "**/*.prisma",
    ".env*", "**/*secret*", "**/*credential*", "**/auth/**", "**/security/**",
)
TEST_GLOBS = (
    "test_*.py", "*_test.py", "*_test.go", "*.test.*", "*.spec.*", "**/tests/**", "**/test/**",
    "**/__tests__/**", "**/spec/**",
)
SKIP_MARKER = re.compile(
    r"^\+.*(@(pytest\.mark\.)?skip|unittest\.skip|\.skip\(|\bxit\(|\bxdescribe\(|\bt\.Skip\(|#\[ignore\]|"
    r"@Disabled|@Ignore|pending\(|skipIf|xfail)"
)


def match(path: str, globs: tuple[str, ...] | list[str]) -> bool:
    """Glob match where a pattern without '/' matches the file name at any depth and '**/' may match nothing."""
    p = PurePosixPath(path)
    for g in globs:
        if "/" not in g and fnmatch.fnmatchcase(p.name, g):
            return True
        if fnmatch.fnmatchcase(path, g):
            return True
        if g.startswith("**/") and fnmatch.fnmatchcase(path, g[3:]):
            return True
    return False


def parse_extra_globs(text: str | None) -> list[str]:
    """Globs from a .agent-policy.json body (read from the base commit, never from the branch under review)."""
    if not text:
        return []
    data = json.loads(text)
    globs = data.get("human_review", [])
    if not isinstance(globs, list) or not all(isinstance(g, str) for g in globs):
        raise ValueError(f"{POLICY_FILE}: human_review must be a list of strings")
    return globs


IMPORT_LINE = re.compile(r"^\s*(from\s+\S+\s+import\s|import\s)")


def _benign_removal(removed: str, added: list[str]) -> bool:
    """Blank lines, and import lines that were only extended (`from m import a` -> `from m import a, b`).
    Anything else, including an extended assertion (`assert x` -> `assert x or True`), is not benign."""
    if not removed.strip():
        return True
    return bool(IMPORT_LINE.match(removed)) and any(a.startswith(removed.rstrip()) for a in added)


def removed_test_lines(diff_text: str) -> dict[str, int]:
    """Count non-benign lines removed from pre-existing test files, per file."""
    removed: dict[str, list[str]] = {}
    added: dict[str, list[str]] = {}
    current: str | None = None
    existing = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            current, existing = None, True
        elif line.startswith("new file mode"):
            existing = False
        elif line.startswith("--- ") or line.startswith("index ") or line.startswith("@@"):
            continue
        elif line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif current and existing and match(current, TEST_GLOBS):
            if line.startswith("-"):
                removed.setdefault(current, []).append(line[1:])
            elif line.startswith("+"):
                added.setdefault(current, []).append(line[1:])
    counts = {}
    for path, lines in removed.items():
        n = sum(not _benign_removal(r, added.get(path, [])) for r in lines)
        if n:
            counts[path] = n
    return counts


def added_skip_markers(diff_text: str) -> list[str]:
    hits, current = [], None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif current and SKIP_MARKER.search(line) and not line.startswith("+++"):
            hits.append(f"{current}: {line[1:].strip()[:120]}")
    return hits


def human_review_reasons(changes: list[Change], diff_text: str, allowed_paths: tuple[str, ...],
                         extra_globs: list[str] = ()) -> list[str]:
    """Empty list = may merge automatically. Otherwise each entry says why a human must decide."""
    reasons: list[str] = []
    if not changes:
        reasons.append("no changes")
    for c in changes:
        paths = [c.path] + ([c.old_path] if c.old_path else [])
        for p in paths:
            if not match(p, allowed_paths):
                reasons.append(f"scope: {p} is outside allowed_paths")
            if match(p, JUDGE_GLOBS):
                reasons.append(f"judge: {p} configures verification, lint, CI or this policy")
            if match(p, DEPENDENCY_GLOBS):
                reasons.append(f"dependency/infra: {p}")
            if match(p, IRREVERSIBLE_GLOBS):
                reasons.append(f"hard to reverse: {p}")
            if extra_globs and match(p, list(extra_globs)):
                reasons.append(f"repository policy: {p}")
        if c.status == "D":
            reasons.append(f"deletion: {c.path}")
    for path, n in removed_test_lines(diff_text).items():
        reasons.append(f"tests weakened?: {n} line(s) removed or changed in existing test file {path}")
    for hit in added_skip_markers(diff_text):
        reasons.append(f"tests skipped?: {hit}")
    return list(dict.fromkeys(reasons))
