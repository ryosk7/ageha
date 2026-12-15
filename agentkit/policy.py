"""Merge policy: which changes may merge automatically and which need a human.

Principles (Anthropic: "if a change can modify the check that judges it, the check
is broken"; SpaceXSI: judge verifiability and reversibility separately):
  * scope       : every changed path must match the spec's allowed_paths
  * judges      : verification entrypoints, lint/type/CI config and this policy file
  * tests       : existing tests may change (an expected value follows the spec) but may not lose
                  test cases or assertions, become trivially true, swap imports, or gain skip markers
  * irreversible: dependencies, migrations/SQL/schema, secrets/auth, file deletions
A repository may add globs in .agent-policy.json {"human_review": [...]}; it cannot
remove any rule here.
"""

from __future__ import annotations

import fnmatch
import json
import re
from pathlib import PurePosixPath

from . import tunables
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
    "evals/**",  # the harness regression suite: an implementer or optimizer must not grade itself
    "models.json",  # model profiles decide who implements and who reviews
)
# What the person decided and what every agent is told: a change here is a change of a decision, a plan or
# the agents' brief, and only the person makes it (docs/decisions, D-0036). Any repository using ageha.
DECISION_GLOBS = ("docs/decisions/**", "docs/roadmaps/**", "AGENTS.md", "CLAUDE.md")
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
SENSITIVE_GLOBS = (
    "*auth*", "*crypt*", "*token*", "*password*", "*passwd*", "*permission*", "*secret*", "*session*",
    "*credential*", "*sandbox*",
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
ASSERTION = re.compile(
    r"^\s*(assert\b|self\.(assert\w*|fail\w*)\(|with\s+self\.assert\w*\(|with\s+pytest\.raises\(|pytest\.raises\(|"
    r"expect\(|assert\w*\(|t\.(Error|Errorf|Fatal|Fatalf)\(|require\.\w+\()")
TEST_CASE = re.compile(r"^\s*((async\s+)?def\s+test\w*\s*\(|(it|test)\s*\(|func\s+Test\w+\s*\(|#\[test\])")
TRIVIAL = re.compile(
    r"(\bor\s+True\b|\|\|\s*true\b|^\s*assert\s+(True|1)\s*(#.*)?$|assertTrue\(\s*True\s*\)|"
    r"assert\w*\(\s*([^,()]+)\s*,\s*\4\s*\)|expect\(\s*true\s*\))")


def _test_file_lines(diff_text: str) -> dict[str, tuple[list[str], list[str]]]:
    """Removed and added lines of each pre-existing test file in a unified diff."""
    out: dict[str, tuple[list[str], list[str]]] = {}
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
        elif current and existing and match(current, TEST_GLOBS) and line[:1] in ("+", "-"):
            removed, added = out.setdefault(current, ([], []))
            (removed if line[0] == "-" else added).append(line[1:])
    return out


def _imports(line: str) -> tuple[str, set[str]]:
    """`from m import a, b as c` -> ("m", {"a", "b as c"}); `import a, b` -> ("", {"a", "b"})."""
    line = line.split("#", 1)[0].strip().rstrip("\\").replace("(", "").replace(")", "")
    if line.startswith("from "):
        module, _, names = line[5:].partition(" import ")
        return module.strip(), {n.strip() for n in names.split(",") if n.strip()}
    return "", {n.strip() for n in line[len("import "):].split(",") if n.strip()}


def _widens(new: str, old: str) -> bool:
    """`new` imports from the same module everything `old` did (names may be added in any order)."""
    if not IMPORT_LINE.match(new):
        return False
    (m_new, n_new), (m_old, n_old) = _imports(new), _imports(old)
    return m_new == m_old and n_old <= n_new


def weakened_tests(diff_text: str) -> dict[str, list[str]]:
    """How each pre-existing test file got weaker, per file. Judged by what the tests still check, not by
    whether lines changed: updating an expected value is normal when the spec changes the behaviour, so a
    changed assertion is fine as long as no test case or assertion disappears, nothing becomes trivially
    true (`or True`, `assert True`, `assertEqual(x, x)`), and no import is swapped for another module."""
    out = {}
    for path, (removed, added) in _test_file_lines(diff_text).items():
        why = []
        for name, pat in (("test case", TEST_CASE), ("assertion", ASSERTION)):
            lost = sum(bool(pat.match(r)) for r in removed) - sum(bool(pat.match(a)) for a in added)
            if lost > 0:
                why.append(f"{lost} {name}(s) removed")
        why += [f"trivially true: {a.strip()[:80]}" for a in added if TRIVIAL.search(a)]
        why += [f"import replaced: {r.strip()[:80]}" for r in removed
                if IMPORT_LINE.match(r) and not any(_widens(a, r) for a in added)]
        if why:
            out[path] = why
    return out


def added_skip_markers(diff_text: str) -> list[str]:
    hits, current = [], None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif current and SKIP_MARKER.search(line) and not line.startswith("+++"):
            hits.append(f"{current}: {line[1:].strip()[:120]}")
    return hits


SECRET_PATTERNS = (
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("GitHub token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{60,}\b")),
    ("Anthropic/OpenAI key", re.compile(r"\bsk-(ant-)?[A-Za-z0-9_-]{32,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("assigned secret", re.compile(
        r"(?i)(password|passwd|secret|api[_-]?key|token)[A-Za-z0-9_-]*[\"']?\s*[:=]\s*[\"']"
        r"(?=[A-Za-z0-9_/+=]*[0-9])(?=[A-Za-z0-9_/+=]*[A-Za-z])[A-Za-z0-9_/+=]{20,}[\"']")),
)
HUNK_HEADER = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def added_secrets(diff_text: str) -> list[str]:
    """One `<file>:<new line number>: <kind>` per (added line, kind) that matches SECRET_PATTERNS.
    Never includes the matched text. Hunk bodies are delimited by the counts in their @@ header, so an
    added line that starts with `++ ` is not mistaken for a file header; lines are split on "\\n" only, as
    git counts them (splitlines would also break on \\f, U+2028 and others and desync the counts). A file
    whose header is not `+++ b/<path>` (git quotes unusual names) is named by its raw header text, or `?`,
    so its hits are still reported."""
    hits: list[str] = []
    current, lineno, old_left, new_left = "?", 0, 0, 0
    for line in diff_text.split("\n"):
        if old_left > 0 or new_left > 0:
            tag = line[:1]
            if tag == "\\":
                continue
            if tag == "-":
                old_left -= 1
                continue
            if tag == "+":
                new_left -= 1
                hits += [f"{current}:{lineno}: {kind}" for kind, pat in SECRET_PATTERNS if pat.search(line[1:])]
            else:  # context line (' ', or empty when trailing whitespace was stripped)
                old_left -= 1
                new_left -= 1
            lineno += 1
        elif line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else (line[4:].strip() or "?")
        elif m := HUNK_HEADER.match(line):
            old_left = int(m.group(1)) if m.group(1) is not None else 1
            lineno = int(m.group(2))
            new_left = int(m.group(3)) if m.group(3) is not None else 1
    return list(dict.fromkeys(hits))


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
            if match(p, DECISION_GLOBS):
                reasons.append(f"decision: {p} records the person's decisions, a roadmap or the agents' brief")
            if match(p, DEPENDENCY_GLOBS):
                reasons.append(f"dependency/infra: {p}")
            if match(p, IRREVERSIBLE_GLOBS):
                reasons.append(f"hard to reverse: {p}")
            if extra_globs and match(p, list(extra_globs)):
                reasons.append(f"repository policy: {p}")
        if c.status == "D":
            reasons.append(f"deletion: {c.path}")
    for path, why in weakened_tests(diff_text).items():
        reasons.append(f"tests weakened: {path}: {'; '.join(why)}")
    for hit in added_skip_markers(diff_text):
        reasons.append(f"tests skipped?: {hit}")
    for hit in added_secrets(diff_text):
        reasons.append(f"secret: {hit}")
    return list(dict.fromkeys(reasons))


def _diff_line_count(diff_text: str) -> int:
    """Added plus removed lines of a unified diff. Only the +++/--- file header lines are excluded,
    recognized by position (they precede the first @@ of each file section); hunk content such as
    '++i;' or '--- x' is counted."""
    n, in_hunk = 0, False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line[:1] in ("+", "-"):
            n += 1
    return n


def risk_reasons(changes: list[Change], diff_text: str, allowed_paths: tuple[str, ...],
                 extra_globs: list[str] = ()) -> list[str]:
    """Why the extra reviewers (codex, agy) must review this diff: every human_review_reason, a diff
    with more than the risk_diff_lines tunable's added/removed lines, or a changed path matching SENSITIVE_GLOBS.
    Empty list = low risk, the independent claude reviewer alone is enough."""
    reasons = human_review_reasons(changes, diff_text, allowed_paths, extra_globs)
    n = _diff_line_count(diff_text)
    if n > (limit := tunables.value("risk_diff_lines")):
        reasons.append(f"diff size: {n} added/removed lines (more than {limit})")
    for c in changes:
        for p in [c.path] + ([c.old_path] if c.old_path else []):
            if match(p, SENSITIVE_GLOBS):
                reasons.append(f"sensitive path: {p}")
    return list(dict.fromkeys(reasons))
