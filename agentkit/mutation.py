"""Mutation testing of a change's own lines (D-0064 item 2): measured evidence for the reviewers, never a verdict.

Small mutants of the changed Python lines each run against the change's own test modules, in a detached temp
worktree of HEAD. A mutant the tests still pass on (a survivor) is a concrete, reproducible hint that a behaviour
of the change is untested. A kill counts only when the same test command passes on the unmutated code first.
"""

from __future__ import annotations

import ast
import fnmatch
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import gitutil, policy, tunables

_COMPARE = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq}
_BINOP = {ast.Add: ast.Sub, ast.Sub: ast.Add}
_BOOLOP = {ast.And: ast.Or, ast.Or: ast.And}
_SYMBOL = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!=",
           ast.Add: "+", ast.Sub: "-", ast.And: "and", ast.Or: "or"}
_UNSET = ("AGEHA_REPORT", "AGEHA_IN_TAB", "AGEHA_CALLER_PID")  # as `make verify` unsets them
_EXPORT = re.compile(r"^export\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
_HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class Mutant:
    line: int
    description: str
    source: str  # the whole mutated module


@dataclass(frozen=True)
class Survivor:
    description: str
    file: str
    line: int


@dataclass(frozen=True)
class Report:
    run: int
    killed: int
    survivors: tuple[Survivor, ...]
    timed_out: int  # how many of the killed timed out
    baseline_s: float  # the unmutated run's wall time (a measurement for mutant_timeout_s, D-0044)
    slowest_s: float  # the slowest mutant run's wall time


def _sites(tree: ast.AST, lines: set[int]) -> list[tuple[int, int, int, int, str]]:
    """(line, col, node index in ast.walk order, operator index, description) of every mutation site."""
    out = []
    for i, node in enumerate(ast.walk(tree)):
        line = getattr(node, "lineno", None)
        if line not in lines:
            continue
        col = node.col_offset
        if isinstance(node, ast.Compare):
            for k, op in enumerate(node.ops):
                if type(op) in _COMPARE:
                    out.append((line, col, i, k, f"`{_SYMBOL[type(op)]}` -> `{_SYMBOL[_COMPARE[type(op)]]}`"))
        elif isinstance(node, ast.BoolOp):
            out.append((line, col, i, 0, f"`{_SYMBOL[type(node.op)]}` -> `{_SYMBOL[_BOOLOP[type(node.op)]]}`"))
        elif isinstance(node, ast.BinOp) and type(node.op) in _BINOP:
            out.append((line, col, i, 0, f"`{_SYMBOL[type(node.op)]}` -> `{_SYMBOL[_BINOP[type(node.op)]]}`"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
            out.append((line, col, i, 0, f"`{node.value}` -> `{not node.value}`"))
        elif isinstance(node, ast.Constant) and type(node.value) is int:
            out.append((line, col, i, 0, f"`{node.value}` -> `{node.value + 1}`"))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            out.append((line, col, i, 0, "`not x` -> `x`"))
    return sorted(out)


def _replace(tree: ast.AST, old: ast.AST, new: ast.AST) -> None:
    for parent in ast.walk(tree):
        for field, value in ast.iter_fields(parent):
            if value is old:
                setattr(parent, field, new)
                return
            if isinstance(value, list) and any(v is old for v in value):
                value[[id(v) for v in value].index(id(old))] = new
                return


def _apply(source: str, index: int, k: int) -> str:
    tree = ast.parse(source)
    node = list(ast.walk(tree))[index]
    if isinstance(node, ast.Compare):
        node.ops[k] = _COMPARE[type(node.ops[k])]()
    elif isinstance(node, ast.BoolOp):
        node.op = _BOOLOP[type(node.op)]()
    elif isinstance(node, ast.BinOp):
        node.op = _BINOP[type(node.op)]()
    elif isinstance(node, ast.Constant):
        node.value = (not node.value) if isinstance(node.value, bool) else node.value + 1
    else:  # `not x`
        _replace(tree, node, node.operand)
    return ast.unparse(tree)


def mutants(source: str, lines: set[int]) -> list[Mutant]:
    """One mutant per mutation site on `lines`, the earliest lines first, at most `mutants_max`."""
    sites = _sites(ast.parse(source), lines)[:tunables.value("mutants_max")]
    return [Mutant(line, desc, _apply(source, i, k)) for line, _col, i, k, desc in sites]


def changed_lines(wt: Path, base_sha: str, path: str) -> set[int]:
    """The added or changed line numbers of `path` at HEAD, from the hunks of `base_sha...HEAD`."""
    out: set[int] = set()
    for line in gitutil.git(wt, "diff", "-U0", "-M", f"{base_sha}...HEAD", "--", path).splitlines():
        m = _HUNK.match(line)
        if m:
            start, count = int(m.group(1)), int(m.group(2) or 1)
            out.update(range(start, start + count))
    return out


def _environment(side: Path, facts: Path) -> dict[str, str]:
    """The test environment `make verify` gives: its exports, a fresh facts dir, the caller's variables unset."""
    env = {k: v for k, v in os.environ.items() if k not in _UNSET}
    makefile = side / "Makefile"
    if makefile.is_file():
        for line in makefile.read_text().splitlines():
            m = _EXPORT.match(line)
            if m:
                env[m.group(1)] = m.group(2)
    env["AGEHA_FACTS_DIR"] = str(facts)
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # a same-size mutant written within a second must not reuse a stale .pyc
    return env


def _run_tests(side: Path, groups: dict[str, list[str]], env: dict[str, str], timeout: float) -> tuple[bool, bool, float]:
    """(passed, timed_out, seconds) of one run of every directory's test command within `timeout` in all."""
    start = time.monotonic()
    for directory, stems in groups.items():
        if not (side / directory).is_dir():  # a test path HEAD does not have: the command cannot pass
            return False, False, time.monotonic() - start
        p = subprocess.Popen([sys.executable, "-m", "unittest", "-q", *stems], cwd=side / directory, env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        try:
            code = p.wait(timeout=max(0.0, timeout - (time.monotonic() - start)))
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)  # the whole group: a test's own children must not outlive the run
            p.wait()
            return False, True, time.monotonic() - start
        if code != 0:
            return False, False, time.monotonic() - start
    return True, False, time.monotonic() - start


def run(wt: Path, base_sha: str, tests: tuple[str, ...]) -> Report | None:
    """Mutate the change's code lines and run the change's test modules on each mutant. None when there is no
    changed Python code, no test module, or the test modules do not pass quickly enough on the unmutated code."""
    code = [c.path for c in gitutil.changes(wt, base_sha)
            if c.status != "D" and c.path.endswith(".py") and not policy.match(c.path, policy.TEST_GLOBS)]
    modules = [t for t in tests if fnmatch.fnmatchcase(PurePosixPath(t).name, "test*.py")]
    if not code or not modules:
        return None
    groups: dict[str, list[str]] = {}
    for t in modules:
        p = PurePosixPath(t)
        groups.setdefault(str(p.parent), []).append(p.stem)
    timeout = tunables.value("mutant_timeout_s")
    head = gitutil.rev(wt, "HEAD")
    with tempfile.TemporaryDirectory(prefix="ageha-mutation-") as tmp:
        side, facts = Path(tmp) / "head", Path(tmp) / "facts"
        facts.mkdir()
        subprocess.run(["git", "-C", str(wt), "worktree", "add", "-q", "--detach", str(side), head],
                       check=True, capture_output=True)
        try:
            env = _environment(side, facts)
            ok, _, baseline_s = _run_tests(side, groups, env, timeout)
            if not ok or baseline_s > timeout / 2:
                return None
            todo = []
            for path in code:
                source = (side / path).read_text()
                try:
                    found = mutants(source, changed_lines(wt, base_sha, path))
                except SyntaxError:  # not parseable Python: nothing to mutate in it
                    continue
                todo += [(m.line, path, m, source) for m in found]
            todo = sorted(todo, key=lambda x: (x[0], x[1]))[:tunables.value("mutants_max")]
            survivors, timed_out, slowest = [], 0, 0.0
            for line, path, m, source in todo:
                target = side / path
                target.write_text(m.source)
                try:
                    passed, late, seconds = _run_tests(side, groups, env, timeout)
                finally:
                    target.write_text(source)
                slowest = max(slowest, seconds)
                if passed:
                    survivors.append(Survivor(m.description, path, line))
                timed_out += late
        finally:
            subprocess.run(["git", "-C", str(wt), "worktree", "remove", "--force", str(side)], capture_output=True)
            shutil.rmtree(side, ignore_errors=True)  # a half-removed one: its directory goes, then its entry
            subprocess.run(["git", "-C", str(wt), "worktree", "prune"], capture_output=True)
    return Report(len(todo), len(todo) - len(survivors), tuple(survivors), timed_out, baseline_s, slowest)
