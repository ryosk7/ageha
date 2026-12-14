"""Harness regression suite: real incidents replayed with scripted agents, plus pass^k with real agents.

  ageha eval                       replay every case in evals/cases (deterministic, no network, ~seconds)
  ageha eval --history             the pass^k runs recorded by `ageha eval --real`, newest last, one line each
  ageha eval --real [SPEC -C REPO] [-k 3]   run a real spec k times on scratch clones; pass^k = all k merged.
                                   Without SPEC: the probe (evals/probe/spec.md on a fresh calc repo). Every run is
                                   appended to ~/.local/state/ageha/pass-k.jsonl with the team fit cast.

A case (evals/cases/<name>.json) records an incident and what the harness must do now:
  {"incident": "...", "spec": optional text, "runs": 1, "env": {...},
   "files": {"implement-1.sh": "...", "review-1.json": {...}, ...},   # scripted agent behaviour (tests/fake_agent.py)
   "expect": {"status": "merged", "stop_reason": null, "rounds": 1, "contract_calls": 1}}
evals/** is a judge path in the merge policy: changes to it always need a human, so whatever optimizes the
harness cannot rewrite its own grading (docs/ARCHITECTURE.md).
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .text import say

ROOT = Path(__file__).resolve().parent.parent
CASES = Path(os.environ.get("AGEHA_EVALS_DIR") or ROOT / "evals" / "cases")
FAKES = ROOT / "tests"
PROBE = ROOT / "evals" / "probe" / "spec.md"
HISTORY = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ageha" / "pass-k.jsonl"
DEFAULT_SPEC = "---\ntitle: Add div\nallowed_paths:\n  - calc.py\n  - test_calc.py\n---\n\nAdd div(a, b).\n"


@dataclass
class Outcome:
    case: str
    ok: bool
    detail: str


def _env(base: Path, wrapper: Path, extra: dict) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDECODE", "TRACEPARENT", "AGENTKIT_EXTRA_REVIEW_WHEN", "AGENTKIT_HOLD")
           and not k.startswith("LANGFUSE_")}
    env.update({"AGENTKIT_IMPLEMENTER": str(wrapper / "implement"), "AGENTKIT_CLAUDE": str(wrapper / "claude"),
                "AGENTKIT_CODEX": str(wrapper / "codex"), "AGENTKIT_AGY": str(wrapper / "agy"),
                "AGENTKIT_STATE_DIR": str(base / "state"), "FAKE_DIR": str(base / "fake"),
                "AGENTKIT_REVIEWERS": "", "AGENTKIT_CONFIG": str(base / "agentkit.json"),
                "AGEHA_REGISTRY": str(FAKES / "models.test.json"), "AGEHA_MODELS_OVERLAY": str(base / "none.json"),
                "AGENTTRACE_ENV_FILE": "/dev/null", "GIT_CONFIG_GLOBAL": "/dev/null", "AGEHA_REX": "0",
                "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    env.update(extra)
    return env


def replay(case_file: Path, *, on_tasks=None) -> Outcome:
    case = json.loads(case_file.read_text())
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        repo, fake, wrapper = base / "repo", base / "fake", base / "bin"
        for d in (repo, fake, wrapper):
            d.mkdir()
        for role in ("implement", "claude"):
            (wrapper / role).write_text(f"#!/bin/sh\nFAKE_ROLE={role} exec {sys.executable} {FAKES / 'fake_agent.py'} \"$@\"\n")
        for vendor in ("codex", "agy"):
            (wrapper / vendor).write_text(
                f"#!/bin/sh\nFAKE_VENDOR={vendor} exec {sys.executable} {FAKES / 'fake_vendor.py'} \"$@\"\n")
        for w in wrapper.iterdir():
            w.chmod(0o755)
        for name, body in case.get("files", {}).items():
            (fake / name).write_text(body if isinstance(body, str) else json.dumps(body))
        env = _env(base, wrapper, case.get("env", {}))
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, env=env)  # noqa: E731
        git("init", "-q", "-b", "main")
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (repo / "test_calc.py").write_text("from calc import add\nassert add(1, 2) == 3\n")
        (repo / "Makefile").write_text("verify:\n\t@test ! -e BROKEN\n")
        git("add", "-A")
        git("commit", "-qm", "init")
        spec = base / "spec.md"
        spec.write_text(case.get("spec", DEFAULT_SPEC))
        report = {}
        for _ in range(case.get("runs", 1)):
            p = subprocess.run([str(ROOT / "bin" / "agent-task"), "run", "-C", str(repo), "--mode", "local", str(spec)],
                               capture_output=True, text=True, env=env, timeout=300)
            try:
                report = json.loads(p.stdout[p.stdout.index("{\n"):])
            except ValueError:
                return Outcome(case_file.stem, False, f"no report: {(p.stderr or p.stdout)[-300:]}")
        counts = {k: int((fake / f"count-{k}").read_text()) if (fake / f"count-{k}").exists() else 0
                  for k in ("contract", "implement", "review")}
        if on_tasks is not None:
            on_tasks(_observed_events(base / "state" / "events.db"))
        got = {"status": report.get("status"), "stop_reason": report.get("stop_reason"), "rounds": report.get("rounds"),
               "contract_calls": counts["contract"], "implement_calls": counts["implement"],
               "patch_saved": bool(report.get("final_patch") and Path(report["final_patch"]).is_file())}
        wrong = {k: (v, got.get(k)) for k, v in case["expect"].items() if got.get(k) != v}
    if wrong:
        return Outcome(case_file.stem, False, "; ".join(f"{k}: expected {e!r}, got {g!r}" for k, (e, g) in wrong.items()))
    return Outcome(case_file.stem, True, "ok")


def _observed_events(db: Path) -> list[tuple[str, list[str]]]:
    """For each task in events.db, in creation order, return (task_id, [event_type, ...])."""
    if not db.is_file():
        return []
    with contextlib.closing(sqlite3.connect(db)) as con:
        order = [r[0] for r in con.execute("SELECT task_id FROM events GROUP BY task_id ORDER BY MIN(rowid)")]
        return [(tid, [r[0] for r in con.execute("SELECT type FROM events WHERE task_id = ? ORDER BY seq", (tid,))])
                for tid in order]


def run_suite() -> list[Outcome]:
    return [replay(f) for f in sorted(CASES.glob("*.json"))]


def _probe_repo(path: Path) -> Path:
    """The repository the probe spec is written against: calc.py with add(), tests run by `make verify`."""
    path.mkdir(parents=True)
    (path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (path / "test_calc.py").write_text("import unittest\n\nfrom calc import add\n\n\nclass AddTest(unittest.TestCase):\n"
                                       "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n")
    (path / "Makefile").write_text("verify:\n\tpython3 -m unittest -q\n")
    # The commit carries its own identity and is never signed: the host may have no git user set (CI,
    # sandboxes, fresh accounts) or a signing policy whose key is out of reach, and the probe repository must
    # be built the same way everywhere.
    for cmd in (["init", "-q", "-b", "main"], ["add", "-A"],
                ["-c", "user.name=ageha-eval", "-c", "user.email=eval@ageha.invalid", "-c", "commit.gpgsign=false",
                 "commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(path), *cmd], check=True, capture_output=True)
    return path


def record(spec: Path, k: int, statuses: list[str]) -> None:
    from . import fit, registry
    cast = fit.team(registry.load(), registry.roles(), self_review=registry.self_review_allowed())
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    with HISTORY.open("a") as f:
        f.write(json.dumps({"ts": time.time(), "spec": str(spec), "k": k, "statuses": statuses,
                            "pass": statuses.count("merged") == k,
                            "team": {r: getattr(cast, r).name for r in ("implementer", "contract", "reviewer")}}) + "\n")


def history() -> None:
    """The pass^k runs recorded by record(): one line per run, newest last, result from the row's `pass`."""
    rows = []
    if HISTORY.is_file():
        for line in HISTORY.read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    if not rows:
        print(say("No records yet."))
        return
    for row in rows:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["ts"]))
        team = row["team"]
        print(say("{stamp}  pass^{k}: {result} ({merged}/{k})  implementer {implementer}, reviewer {reviewer}",
                  stamp=stamp, k=row["k"],
                  result=say("passed") if row["pass"] else say("failed"),
                  merged=row["statuses"].count("merged"), implementer=team["implementer"], reviewer=team["reviewer"]))


def real_pass_k(repo: Path, spec: Path, k: int) -> tuple[int, list[str]]:
    """Run a real spec k times on scratch clones (never the real repo): how many merged, and their statuses."""
    statuses = []
    for i in range(k):
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "repo"
            subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
            p = subprocess.run([str(ROOT / "bin" / "agent-task"), "run", "-C", str(clone), "--mode", "local", str(spec)],
                               capture_output=True, text=True)
            try:
                statuses.append(json.loads(p.stdout[p.stdout.index("{\n"):])["status"])
            except ValueError:
                statuses.append("error")
    return sum(s == "merged" for s in statuses), statuses


def main(argv: list[str]) -> int:
    if argv[:1] == ["--history"]:
        history()
        return 0
    if argv[:1] == ["--real"]:
        k = int(argv[argv.index("-k") + 1]) if "-k" in argv else 3
        spec_given = len(argv) > 1 and not argv[1].startswith("-")
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(argv[1]) if spec_given else PROBE
            repo = (Path(argv[argv.index("-C") + 1]) if "-C" in argv else Path(".")) if spec_given \
                else _probe_repo(Path(tmp) / "probe")
            merged, statuses = real_pass_k(repo, spec, k)
        record(spec, k, statuses)
        print(say("pass^{k}: {result} ({merged}/{k} merged: {statuses})", k=k,
                  result=say("passed") if merged == k else say("failed"), merged=merged, statuses=", ".join(statuses)))
        return 0 if merged == k else 1
    outcomes = run_suite()
    for o in outcomes:
        print(f"{'OK ' if o.ok else 'NG '} {o.case}" + ("" if o.ok else f": {o.detail}"))
    passed = sum(o.ok for o in outcomes)
    print(say("Regression tests: {passed}/{total} passed.", passed=passed, total=len(outcomes)))
    return 0 if passed == len(outcomes) else 1
