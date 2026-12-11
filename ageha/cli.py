"""ageha: one command for the harness.

  ageha run SPEC.md [-C DIR] [--base BRANCH] [--mode local|remote]
                               delegate a spec (the implementer agent implements, reviewers check, the policy gates the merge)
  ageha status [ID]            tasks with their state and the next step (repairs stale "running" records)
  ageha watch [ID [--feed]] [--once]  the agents at work (keys: Enter details, t tab, p pane, i instruct the
                               implementer), one task, or its agents' live actions (Rex opens a tab per task)
  ageha approve [ID]           review and approve waiting tasks: a summary, then y / N / q
  ageha recheck [ID]           put tasks waiting for a human through the current gate again (no approval implied)
  ageha discard ID             drop a task (its work is kept as a patch)
  ageha history ID             the task's recorded events
  ageha stats                  outcomes, revert rate, recurring findings
  ageha import                 load tasks from before the event log into it
  ageha resume ID [--spec S]   continue a stopped task's saved work (optionally with an amended spec)
  ageha setup [--check]        make this machine match the repository (launchers, model connections, hooks, venv)
  ageha config [show|set|unset] [--project]  your settings (asked once at first run): report language, commit
                               author, trailer, merge mode, notifications; per project with --project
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
from agentkit import events, human, store, task
from agentkit.text import say

from . import approval, views

APPROVE_REFUSAL = "ageha approve is run by a person in a terminal (such as a Rex pane). Agents cannot approve."


def _tasks() -> list:
    return store.all_tasks()


def cmd_status(task_id: str | None) -> int:
    fixed = task.reconcile_stale()
    for tid in fixed:
        print(say("Fixed the record: {task_id} was stuck as running, so it is now interrupted (the diff is saved).",
                  task_id=tid))
    if task_id:
        print(views.detail(store.load(task_id)))
        return 0
    tasks = _tasks()
    if not tasks:
        print(say("No tasks yet."))
        return 0
    for t in tasks[-20:]:
        print(views.one_line(t))
    waiting = [t for t in tasks if t.status.value == "needs_human"]
    if waiting:
        print("\n" + say("Waiting for approval: {n}. Review them with `ageha approve`.", n=len(waiting)))
    return 0



def cmd_approve(task_id: str | None, ask=input) -> int:
    # One human predicate for both CLIs. This early check only spares a non-human a prompt that could not
    # succeed (G3): the check that decides is task.approve at the merge entry point (G1), whose refusal is
    # mapped below. A new screen should rely on task.approve, not copy this check.
    if not human.human_terminal():
        print(say(APPROVE_REFUSAL), file=sys.stderr)
        return 2
    candidates = approval.candidates(task_id)
    if not candidates:
        print(say("No changes are waiting for approval."))
        return 0
    rc = 0
    for i, t in enumerate(candidates, 1):
        print(f"\n[{i}/{len(candidates)}]")
        print(views.approval_summary(t))
        question = "\n" + say("Approve and merge this change? [y/N/q] ")
        if t.status.value == "escalated":
            question = "\n" + say("This task stopped without passing review. Merge it anyway, with the open findings? "
                                  "(To keep fixing it: `ageha resume {task_id}`) [y/N/q] ", task_id=t.id)
        answer = ask(question).strip().lower()
        if answer == "q":
            print(say("Quitting."))
            break
        if answer != "y":
            print(say("Not approved (left as is)."))
            continue
        try:
            result = approval.approve(t.id, "terminal")
        except human.NotHuman:
            # the merge entry point refused (G1): same refusal and exit code as above
            print(say(APPROVE_REFUSAL), file=sys.stderr)
            return 2
        if result.kind == "conflict":
            # the base moved with a conflicting change: the approval came back at once, nothing merged,
            # and the work is handed back to the implementer. This is not a failure of the approval,
            # and it contributes nothing to the exit code.
            print(say("Approved, but {base} moved and conflicts with this change. "
                      "Hand it back to the implementer with `ageha resume {task_id}` (or ask your orchestrator).",
                      base=result.task.base, task_id=result.task.id))
            continue
        if result.kind == "merged":
            print(say("Merged."))
        else:
            print(say("Approved, but the merge failed (exit code {code}). See why with `ageha status {task_id}`.",
                      code=result.code, task_id=result.task.id))
            rc = rc or result.code
    return rc


def cmd_discard(task_id: str) -> int:
    """Drop the task. The pipeline's JSON report is suppressed; one line says where the work was saved."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):  # the JSON report is not for humans
            task.discard(task_id)
    except SystemExit as exc:
        print(say("Cannot discard: {error}", error=exc.code), file=sys.stderr)
        return 2
    except KeyError as exc:
        print(say("Cannot discard: {error}", error=exc), file=sys.stderr)
        return 2
    t = store.load(task_id)
    if t.final_patch:
        print(say("Discarded: {task_id} (work saved to {path})", task_id=t.id, path=t.final_patch))
    else:
        print(say("Discarded: {task_id} (there were no changes to save)", task_id=t.id))
    return 0


def cmd_models(argv: list[str]) -> int:
    from agentkit import fit, observe, registry
    models = registry.load()
    if argv[:1] == ["observe"]:
        obs = observe.collect(_tasks())
        for name, o in sorted(obs.items()):
            print(say("{name}: {reviews} reviews ({unavailable} unavailable), {blocking} blocking findings "
                      "({downgraded} downgraded for weak evidence), {implemented} implementations",
                      name=name, reviews=o.reviews, unavailable=o.unavailable,
                      blocking=o.blocking, downgraded=o.downgraded, implemented=o.implemented)
                  + (say(", stops {stops}", stops=dict(o.stops)) if o.stops else ""))
        suggestions = observe.suggest(models, obs)
        if not suggestions:
            print("\n" + say("The records give no reason yet to change values in models.json."))
            return 0
        print("\n" + say("Suggested changes to models.json (make them in a reviewed commit):"))
        for s in suggestions:
            print("  " + say("{model}.{trait}: {current} → {proposed} ({evidence})", model=s.model, trait=s.trait,
                             current=s.current, proposed=s.proposed, evidence=s.evidence))
        return 1 if "--check" in argv else 0  # --check: a suggestion puts it in the monthly hygiene report
    if argv:
        print("ageha models [observe]", file=sys.stderr)
        return 2
    for m in models.values():
        print(say("{name}: family {family}, reasoning {reasoning}, calibration {calibration}, structured {structured}, "
                  "tools {tool_use}, cost {cost}, concurrency {concurrency}",
                  name=m.name, family=m.family, reasoning=m.reasoning, calibration=m.calibration,
                  structured=m.structured, tool_use=m.tool_use, cost=m.cost, concurrency=m.concurrency)
              + (say(", stays local") if not m.egress else ""))
    cast = fit.team(models, registry.roles())
    second = fit.second_opinions(models, cast.reviewer, cast.implementer)
    print("\n" + say("Current cast: implementer {implementer}, spec review {contract}, code review {reviewer}, "
                     "extra reviewers {second}, council {council}",
                     implementer=cast.implementer.name, contract=cast.contract.name, reviewer=cast.reviewer.name,
                     second=", ".join(m.name for m in second) or say("none"),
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
    from . import onboarding
    if onboarding.needed(argv):
        try:
            onboarding.onboard()
        except (EOFError, KeyboardInterrupt):
            print("\nageha: the questions were skipped; they come again next time (or `ageha config`).")
    cmd, rest = argv[0], argv[1:]
    if cmd == "config":
        return onboarding.main(rest)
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
            print(say("No changes are waiting for approval."))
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
        print(say("Imported {n} tasks into the event log.", n=events.import_legacy()))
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
    print(say("ageha: unknown command: {cmd}", cmd=cmd) + f"\n{__doc__}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
