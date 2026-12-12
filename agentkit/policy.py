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
from collections.abc import Iterable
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
        why += [f"trivially true: {redact(a.strip())[:80]}" for a in added if TRIVIAL.search(a)]
        why += [f"import replaced: {redact(r.strip())[:80]}" for r in removed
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
            hits.append(f"{current}: {redact(line[1:].strip())[:120]}")
    return hits


# Shapes of secrets (kind, pattern). For `assigned-secret` group 2 is the quoted literal; it counts only when the
# literal mixes at least 3 of the 4 character classes (_mixed).
SECRET_SHAPES: tuple[tuple[str, re.Pattern], ...] = (
    ("aws-access-key", re.compile(r"(?:AKIA|ASIA)[A-Z0-9]{16}")),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,}")),
    ("api-key", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{32,}")),
    ("private-key", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")),
    # \b: a name starts at a word start only, so a long run of word characters is scanned once, not per position
    ("assigned-secret", re.compile(r"\b\w*(?:key|token|secret|password)[\"']?\s*[:=]\s*([\"'])([^\s\"']{20,})\1",
                                   re.IGNORECASE)),
)


def _mixed(literal: str) -> bool:
    classes = (any(c.islower() for c in literal), any(c.isupper() for c in literal),
               any(c.isdigit() for c in literal), any(not c.isalnum() for c in literal))
    return sum(classes) >= 3


def _shape_values(line: str) -> list[tuple[str, str]]:
    """Every secret shape on a line, in the order of SECRET_SHAPES: (kind, matched text; for assigned-secret the
    literal without quotes, and only when it passes the class test)."""
    out = []
    for kind, pat in SECRET_SHAPES:
        for m in pat.finditer(line):
            if kind != "assigned-secret":
                out.append((kind, m.group(0)))
            elif _mixed(m.group(2)):
                out.append((kind, m.group(2)))
    return out


_ESCAPES = {"\\": "\\", '"': '"', "a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r"}


def _header_path(line: str) -> str | None:
    """The path of a `+++ ` file header line, unquoting Git's quoted form; None for /dev/null."""
    rest = line[4:]
    if rest == "/dev/null":
        return None
    if not rest.startswith('"'):
        rest = rest[:-1] if rest.endswith("\t") else rest
        return rest[2:] if rest.startswith("b/") else rest
    inner = rest[1:rest.rindex('"')] if rest.count('"') > 1 else rest[1:]
    inner = inner[2:] if inner.startswith("b/") else inner
    out, i = bytearray(), 0
    while i < len(inner):
        c = inner[i]
        if c == "\\" and i + 1 < len(inner):
            nxt = inner[i + 1]
            if nxt in "01234567" and re.fullmatch(r"[0-7]{3}", inner[i + 1:i + 4]):
                out.append(int(inner[i + 1:i + 4], 8) & 0xFF)
                i += 4
                continue
            out += _ESCAPES.get(nxt, nxt).encode()
            i += 2
            continue
        out += c.encode()
        i += 1
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return inner  # Git's escaping is reversible: keep the name exactly as Git wrote it


def _secret_lines(diff_text: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """(path, every (kind, matched text) on the line) for each added line holding a secret shape. Added lines are
    found by position, as in _diff_line_count: the +++ header precedes the first @@ of its file section."""
    hits, path, in_hunk = [], None, False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            path, in_hunk = None, False
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk:
            if line.startswith("+++ "):
                path = _header_path(line)
        elif path is not None and line.startswith("+"):
            found = _shape_values(line[1:])
            if found:
                hits.append((path, found))
    return hits


def added_secrets(diff_text: str) -> list[str]:
    """`<path>: <kind>` for each added line that looks like it holds a secret (the kind of the first shape that
    matches); never the matched text. The path is the original one, for policy matching: it is redacted where a
    reason is built from it (human_review_reasons, risk_reasons, the merge gate)."""
    return [f"{path}: {found[0][0]}" for path, found in _secret_lines(diff_text)]


def added_secret_values(diff_text: str) -> list[tuple[str, str]]:
    """(kind, matched text) of every match on the lines added_secrets reports, only for redacting gate output in
    memory (agentkit/task.py _prepare). Never save, log, emit or return it."""
    return [v for _, found in _secret_lines(diff_text) for v in found]


def redact(text: str, literals: Iterable[tuple[str, str]] = ()) -> str:
    """`text` with each given literal value, then each secret shape, replaced by `<redacted:<kind>>`."""
    for kind, value in sorted(literals, key=lambda kv: len(kv[1]), reverse=True):
        text = text.replace(value, f"<redacted:{kind}>")
    for kind, pat in SECRET_SHAPES:
        if kind == "assigned-secret":
            def sub(m: re.Match) -> str:
                if not _mixed(m.group(2)):
                    return m.group(0)
                s, e = m.span(2)
                return m.string[m.start():s] + "<redacted:assigned-secret>" + m.string[e:m.end()]
            text = pat.sub(sub, text)
        else:
            text = pat.sub(f"<redacted:{kind}>", text)
    return text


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
        reasons.append(f"secret?: {hit}")
    return list(dict.fromkeys(redact(r) for r in reasons))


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
    return list(dict.fromkeys(redact(r) for r in reasons))
