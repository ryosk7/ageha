"""ageha: one command for the harness.

  ageha run SPEC.md [-C DIR] [--base BRANCH] [--mode local|remote]
                               delegate a spec (the implementer agent implements, reviewers check, the policy gates the merge)
  ageha status [ID]            tasks with their state and the next step (repairs stale "running" records)
  ageha watch [ID [--feed]] [--once]  live dashboard, one task, or its agents' live actions (Rex opens
                               a tab per task by itself)
  ageha approve [ID]           review and approve waiting tasks: a Japanese summary, then y / N / q
  ageha recheck [ID]           put tasks waiting for a human through the current gate again (no approval implied)
  ageha discard ID             drop a task (its work is kept as a patch)
  ageha history ID             the task's recorded events
  ageha stats                  outcomes, revert rate, recurring findings
  ageha import                 load tasks from before the event log into it
  ageha resume ID [--spec S]   continue a stopped task's saved work (optionally with an amended spec)
  ageha setup [--check]        make this machine match the repository (launchers, model connections, hooks, venv)
  ageha council "QUESTION"     independent answers from claude / codex / agy, aggregated by evidence
  ageha compete SPEC.md [-n 2] implement a spec n times in parallel, keep the best by evidence
  ageha eval [--real [SPEC -C REPO] -k 3]  replay the regression suite (or pass^k with real agents)
  ageha deps [try NAME==VER [--apply]]  pinned dependencies; validated upgrades
  ageha models [observe [--check]]  model profiles and the cast; observe: what the records suggest changing
  ageha trace|hygiene|optimize ...   the tracing, hygiene and optimizer tools
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from pathlib import Path

from agentkit import cli as agentkit_cli
from agentkit import events, store, task
from agentkit.text import msg

from . import views



def _tasks() -> list:
    return store.all_tasks()


def human_terminal() -> bool:
    """Approval is for a person at a terminal, never for an agent (agents run without a TTY, or inside Claude Code)."""
    return sys.stdin.isatty() and sys.stdout.isatty() and not os.environ.get("CLAUDECODE")


def cmd_status(task_id: str | None) -> int:
    fixed = task.reconcile_stale()
    for tid in fixed:
        print(msg("cli.status.fixed_stale", task_id=tid))
    if task_id:
        print(views.detail(store.load(task_id)))
        return 0
    tasks = _tasks()
    if not tasks:
        print(msg("cli.status.no_tasks"))
        return 0
    for t in tasks[-20:]:
        print(views.one_line(t))
    waiting = [t for t in tasks if t.status.value == "needs_human"]
    if waiting:
        print("\n" + msg("cli.status.waiting", n=len(waiting)))
    return 0



def cmd_approve(task_id: str | None, ask=input) -> int:
    if not human_terminal():
        print(msg("cli.approve.not_human"), file=sys.stderr)
        return 2
    if task_id:
        candidates = [store.load(task_id)]
    else:
        # needs_human first; then escalated tasks whose work still exists (approving one overrides the reviewers)
        candidates = [t for t in _tasks() if t.status.value == "needs_human"]
        candidates += [t for t in _tasks() if t.status.value == "escalated" and t.worktree and Path(t.worktree).is_dir()]
    if not candidates:
        print(msg("cli.approve.nothing"))
        return 0
    rc = 0
    for i, t in enumerate(candidates, 1):
        print(f"\n[{i}/{len(candidates)}]")
        print(views.approval_summary(t))
        question = "\n" + msg("cli.approve.question")
        if t.status.value == "escalated":
            question = "\n" + msg("cli.approve.question_escalated", task_id=t.id)
        answer = ask(question).strip().lower()
        if answer == "q":
            print(msg("cli.approve.quit"))
            break
        if answer != "y":
            print(msg("cli.approve.declined"))
            continue
        code = task.approve(t.id)
        print(msg("cli.approve.merged") if code == 0 else msg("cli.approve.merge_failed", code=code, task_id=t.id))
        rc = rc or code
    return rc


def cmd_discard(task_id: str) -> int:
    """Drop the task. The pipeline's JSON report is suppressed; one line says where the work was saved."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):  # the JSON report is not for humans
            task.discard(task_id)
    except SystemExit as exc:
        print(msg("cli.discard.cannot", error=exc.code), file=sys.stderr)
        return 2
    except KeyError as exc:
        print(msg("cli.discard.cannot", error=exc), file=sys.stderr)
        return 2
    t = store.load(task_id)
    if t.final_patch:
        print(msg("cli.discard.saved", task_id=t.id, path=t.final_patch))
    else:
        print(msg("cli.discard.nothing_saved", task_id=t.id))
    return 0


def cmd_models(argv: list[str]) -> int:
    from agentkit import fit, observe, registry
    models = registry.load()
    if argv[:1] == ["observe"]:
        obs = observe.collect(_tasks())
        for name, o in sorted(obs.items()):
            print(msg("cli.models.observed", name=name, reviews=o.reviews, unavailable=o.unavailable,
                      blocking=o.blocking, downgraded=o.downgraded, implemented=o.implemented)
                  + (msg("cli.models.stops", stops=dict(o.stops)) if o.stops else ""))
        suggestions = observe.suggest(models, obs)
        if not suggestions:
            print("\n" + msg("cli.models.no_suggestions"))
            return 0
        print("\n" + msg("cli.models.suggestions"))
        for s in suggestions:
            print("  " + msg("cli.models.suggestion", model=s.model, trait=s.trait, current=s.current,
                                 proposed=s.proposed, evidence=s.evidence))
        return 1 if "--check" in argv else 0  # --check: a suggestion puts it in the monthly hygiene report
    if argv:
        print("ageha models [observe]", file=sys.stderr)
        return 2
    for m in models.values():
        print(msg("cli.models.model", name=m.name, family=m.family, reasoning=m.reasoning, calibration=m.calibration,
                  structured=m.structured, tool_use=m.tool_use, cost=m.cost, concurrency=m.concurrency)
              + (msg("cli.models.local_only") if not m.egress else ""))
    cast = fit.team(models)
    second = fit.second_opinions(models, cast.reviewer, cast.implementer)
    print("\n" + msg("cli.models.cast", implementer=cast.implementer.name, contract=cast.contract.name,
                     reviewer=cast.reviewer.name,
                     second=", ".join(m.name for m in second) or msg("cli.models.none"),
                     council=", ".join(m.name for m in fit.council(models))))
    return 0


def with_venv(argv: list[str]) -> None:
    """Re-execute under the `ageha setup` venv when LangGraph is not importable here (only once)."""
    try:
        import langgraph  # noqa: F401
        return
    except ImportError:
        pass
    from .setup import REPO, venv_python
    py = venv_python()
    if os.environ.get("AGEHA_IN_VENV") or not py.is_file():
        raise SystemExit("ageha: LangGraph is not installed; run `ageha setup` first")
    os.environ["AGEHA_IN_VENV"] = "1"
    code = "import sys; sys.path.insert(0, sys.argv.pop(1)); from ageha.cli import main; sys.exit(main())"
    os.execv(str(py), [str(py), "-I", "-c", code, str(REPO), *argv])


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "run":
        return agentkit_cli.main(["run", *rest])
    if cmd == "discard":
        ap = argparse.ArgumentParser(prog="ageha discard")
        ap.add_argument("id")
        return cmd_discard(ap.parse_args(rest).id)
    if cmd in ("stats", "resume"):
        return agentkit_cli.main([cmd, *rest])
    if cmd == "status":
        return cmd_status(rest[0] if rest else None)
    if cmd == "watch":
        from . import tui
        ids = [a for a in rest if not a.startswith("-")]
        return tui.watch(ids[0] if ids else None, feed="--feed" in rest, once="--once" in rest)
    if cmd == "approve":
        return cmd_approve(rest[0] if rest else None)
    if cmd == "recheck":
        ids = rest or [t.id for t in _tasks() if t.status.value == "needs_human" and t.worktree and Path(t.worktree).is_dir()]
        if not ids:
            print(msg("cli.approve.nothing"))
        rc = 0
        for tid in ids:
            rc = max(rc, task.recheck(tid))
        return rc
    if cmd == "history":
        if not rest:
            print("ageha history ID", file=sys.stderr)
            return 2
        print(views.history(rest[0]))
        return 0
    if cmd == "models":
        return cmd_models(rest)
    if cmd == "deps":
        from . import deps
        return deps.main(rest)
    if cmd == "eval":
        from agentkit import evals
        return evals.main(rest)
    if cmd == "compete":
        from . import compete
        return compete.main(rest)
    if cmd == "council":
        with_venv(argv)
        from . import council
        return council.main(rest)
    if cmd == "setup":
        from . import setup
        return setup.main(rest)
    if cmd == "import":
        print(msg("cli.imported", n=events.import_legacy()))
        return 0
    if cmd == "trace":
        from agenttrace.cli import main as trace_main
        return trace_main(rest)
    if cmd == "hygiene":
        from agenthygiene.cli import main as hygiene_main
        return hygiene_main(rest)
    if cmd == "optimize":
        from agentoptimize.cli import main as optimize_main
        return optimize_main(rest)
    print(msg("cli.unknown_command", cmd=cmd) + f"\n{__doc__}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
