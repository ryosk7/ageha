"""ageha compete: implement one spec N times in parallel and keep the best candidate.

  ageha compete SPEC.md [-n 2] [-C DIR] [--base B] [--mode local|remote]

Each attempt is an ordinary task run with AGENTKIT_HOLD=1, so an approved attempt stops as a held candidate
instead of merging. The winner is chosen by evidence, never by an LLM: approved over not approved, then fewer
review rounds, then fewer blocking findings in its last round, then the smaller diff. The winner goes through the
normal merge gate (policy and human approval still apply); the others are discarded with their work saved.
Why: the local implementer is cheap but variable; two tries with execution-based selection beat one long fix
loop for small tasks. n is capped at the implementer's concurrency (models.json): attempts beyond what it serves at once only queue.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agentkit import decide, store
from agentkit.text import say

ROOT = Path(__file__).resolve().parent.parent


def _attempt(argv: list[str]) -> dict:
    env = {**os.environ, "AGENTKIT_HOLD": "1"}
    p = subprocess.run([str(ROOT / "bin" / "agent-task"), "run", *argv], capture_output=True, text=True, env=env)
    out = p.stdout
    try:
        return json.loads(out[out.index("{\n"):])
    except ValueError:
        return {"status": "error", "message": (p.stderr or out)[-500:]}


def rank(t: store.Task) -> tuple:
    """Smaller is better. Only evidence recorded by the pipeline is used."""
    held = t.stop_reason == "held"
    last = t.rounds[-1] if t.rounds else {}
    blocking = decide.blocking_count(last)
    diff_lines = 0
    if t.final_patch and Path(t.final_patch).is_file():
        diff_lines = sum(1 for ln in Path(t.final_patch).read_text().splitlines()
                         if ln[:1] in "+-" and not ln.startswith(("+++", "---")))
    return (not held, len(t.rounds) or 99, blocking if blocking is not None else 99, diff_lines)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="ageha compete", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("spec", type=Path)
    ap.add_argument("-n", type=int, default=2)
    ap.add_argument("-C", dest="dir", default=".")
    ap.add_argument("--base")
    ap.add_argument("--mode", choices=["local", "remote"])
    a = ap.parse_args(argv)
    if not 2 <= a.n <= 4:
        ap.error("-n must be between 2 and 4")
    from agentkit import fit, registry
    repo = Path(a.dir)
    models, roles = registry.load(repo), registry.roles(repo)
    n = fit.parallel_attempts(fit.implementer(models, roles), a.n)
    if n < 2:
        print(say("The implementer model handles only one request at a time, so competing gains nothing "
                  "(concurrency in models.json)."), file=sys.stderr)
        return 2
    fit.team(models, roles, self_review=registry.self_review_allowed())
    run_argv = ["-C", a.dir, *(["--base", a.base] if a.base else []), *(["--mode", a.mode] if a.mode else []),
                str(a.spec)]
    with ThreadPoolExecutor(max_workers=n) as pool:
        reports = list(pool.map(lambda _: _attempt(run_argv), range(n)))
    tasks = [store.load(r["task"]) for r in reports if r.get("task")]
    if not tasks:
        print(say("No attempt could start: {messages}", messages="; ".join(r.get("message", "") for r in reports)),
              file=sys.stderr)
        return 1
    tasks.sort(key=rank)
    winner, others = tasks[0], tasks[1:]
    from agentkit import task as T
    for t in others:
        if t.status.value in ("needs_human", "escalated", "error"):
            try:
                T.discard(t.id)
            except SystemExit:
                pass
    print(say("Competition results:"))
    for t in tasks:
        print(f"  {'★' if t is winner else ' '} {t.id}  " + say("round {n}", n=len(t.rounds))
              + f"  {t.stop_reason or t.status.value}")
    if winner.stop_reason != "held":
        print(say("No attempt was approved. The best one is kept: `ageha status {task_id}` "
                  "(continue with `ageha resume {task_id}`)", task_id=winner.id))
        return 4
    rc = T.recheck(winner.id)
    print(say("Adopted: {task_id} (exit code {code})", task_id=winner.id, code=rc))
    return rc
