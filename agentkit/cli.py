"""agent-task: run a spec through implement -> verify -> adversarial review -> merge gate.

  agent-task run [-C DIR] [--base BRANCH] [--mode local|remote] SPEC.md
  agent-task status [ID]           list tasks, or show one
  agent-task approve ID            human approval (interactive terminal only)
  agent-task discard ID            drop the branch/worktree (and close the PR)
  agent-task resume ID [--spec S]  continue a stopped task's work in a new task (optionally with an amended spec)
  agent-task stats                 outcomes, revert rate, recurring review findings
"""

from __future__ import annotations

import argparse
import collections
import json
import subprocess
import sys
from pathlib import Path

from . import spec as specmod
from . import events, human, rexui, store, task

APPROVE_REFUSAL = ("agent-task approve must be run by a human in an interactive terminal "
                   "(your own shell, e.g. a Rex pane; not from inside an agent)")


def _refused_size(s: specmod.Spec, over_budget: str) -> bool:
    """The size check (task.check_size) before anything starts, a background process included: True when the
    spec is refused, after saying why."""
    try:
        task.check_size(s, over_budget)
    except SystemExit as e:
        print(e.code, file=sys.stderr)
        return True
    return False


def _spec_changed(task_id: str, s: specmod.Spec) -> bool:
    """Whether the given spec differs from the task's saved spec, the way task.resume compares them
    (task._same_spec): a resume with its own spec continues that work, so only a changed spec is size-checked
    here, before anything starts. A task that does not exist is changed; task.resume reports it, as before."""
    try:
        return not task._same_spec(store.load(task_id), s)
    except KeyError:
        return True


def _stats() -> int:
    entries = list({e["id"]: e for e in store.ledger()}.values())  # last record per task wins
    if not entries:
        print("no finished tasks yet")
        _chief_line()
        return 0
    by_status = collections.Counter(e["status"] for e in entries)
    print("outcomes:", dict(by_status))
    merged = [e for e in entries if e["status"] == "merged" and e.get("merge_commit")]
    reverted, unknown = 0, 0
    for e in merged:
        if not Path(e["repo"]).is_dir():
            unknown += 1
            continue
        if e["mode"] in ("remote", "github"):  # "github": the earlier name
            subprocess.run(["git", "-C", e["repo"], "fetch", "-q", "--all"], capture_output=True)
        p = subprocess.run(["git", "-C", e["repo"], "log", "--all", "--format=%H",
                            f"--grep=This reverts commit {e['merge_commit']}"], capture_output=True, text=True)
        reverted += bool(p.stdout.strip())
    if merged:
        measured = len(merged) - unknown
        print(f"merged: {len(merged)}, reverted: {reverted}" + (f", repo missing for {unknown}" if unknown else "")
              + (f", revert rate: {reverted / measured:.1%}" if measured else ""))
        print(f"auto-merged: {sum('human-approved' not in e['message'] for e in merged)}, "
              f"human-approved: {sum('human-approved' in e['message'] for e in merged)}")
    rounds = [len(e["rounds"]) for e in entries if e["rounds"]]
    if rounds:
        print(f"rounds per task: mean {sum(rounds) / len(rounds):.2f}, max {max(rounds)}")
    cats = collections.Counter(f["category"] for e in entries for r in e["rounds"]
                               for f in (r.get("review") or {}).get("findings", []) if f["severity"] == "blocking")
    recurring = [(c, n) for c, n in cats.most_common() if n >= 3]
    if recurring:
        print("recurring blocking findings (candidates for a lint rule, type, or test):")
        for c, n in recurring:
            print(f"  {n}x {c}")
    _chief_line()
    return 0


def _chief_line() -> None:
    r = events.chief_record()
    print(f"chief: sent back {r['sent_back']}, too big {r['too_big']}, multi-stage {r['multi_stage']}")


def _status(task_id: str | None) -> int:
    if task_id:
        print((store.ROOT / "tasks" / task_id / "task.json").read_text())
        return 0
    for t in store.all_tasks():
        print(f"{t.id}\t{t.status.value}\t{t.mode}\t{t.repo}\t{t.message[:80]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    rexui.handoff()
    ap = argparse.ArgumentParser(prog="agent-task", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("spec", type=Path, nargs="?")
    r.add_argument("-C", dest="dir", type=Path, default=Path("."))
    r.add_argument("--base")
    r.add_argument("--mode", choices=["local", "remote"],
                   help="local: merge into the local branch; remote: through a pull request (default: remote when the repository is on GitHub and gh is signed in)")
    budget_help = ("chief's reason to run a roadmap step whose redesign budget is spent, or a spec over the size limits "
                   "(recorded in the event log)")
    r.add_argument("--over-budget", default="", metavar="REASON", help=budget_help)
    for name in ("approve", "discard"):
        sub.add_parser(name).add_argument("id")
    rs = sub.add_parser("resume")
    rs.add_argument("id")
    rs.add_argument("--spec", type=Path, help="amended spec (default: the task's own spec)")
    rs.add_argument("--over-budget", default="", metavar="REASON", help=budget_help)
    sub.add_parser("status").add_argument("id", nargs="?")
    sub.add_parser("stats")
    argv = list(sys.argv[1:] if argv is None else argv)
    a = ap.parse_args(argv)

    if a.cmd == "run":
        if a.spec is None:
            print("ageha run needs a spec file: ageha run SPEC.md [-C DIR] [--base BRANCH] [--mode local|remote]\n"
                  "A spec is Markdown with front matter (title, allowed_paths) and Goal / Input domain / Out of scope sections.\n"
                  "How to write one: skills/agent-task/SKILL.md (usually the orchestrator writes it and runs this for you).",
                  file=sys.stderr)
            return 2
        try:
            s = specmod.parse(a.spec.read_text())
        except (OSError, specmod.SpecError) as e:
            print(f"agent-task: invalid spec: {e}", file=sys.stderr)
            return 2
        if _refused_size(s, a.over_budget):
            return 2
        if rexui.available() and not rexui.handoff().detached:
            return rexui.run_in_background(argv[argv.index("run"):], Path.cwd())
        return task.run(a.dir, s, a.base, a.mode, over_budget=a.over_budget)
    if a.cmd == "approve":
        # Human-in-the-loop: agents run commands without a terminal, so they cannot approve.
        # This early check only spares a non-human the JSON and the prompt (G3); the check that decides
        # is task.approve at the merge entry point (G1), and its refusal maps back here. A new screen
        # should rely on task.approve, not copy this check.
        if not human.human_terminal():
            print(APPROVE_REFUSAL, file=sys.stderr)
            return 2
        t = store.load(a.id)
        print(json.dumps({"task": t.id, "title": t.title, "status": t.status.value,
                          "human_reasons": t.human_reasons, "worktree": t.worktree, "pr": t.pr_url}, indent=2, ensure_ascii=False))
        if input(f"Review the diff first (git -C {t.worktree} show). Type the task id to approve: ").strip() != t.id:
            print("not approved")
            return 2
        try:
            return task.approve(a.id, via="terminal")
        except human.NotHuman:
            print(APPROVE_REFUSAL, file=sys.stderr)
            return 2
    if a.cmd == "discard":
        return task.discard(a.id)
    if a.cmd == "resume":
        try:
            s = specmod.parse(a.spec.read_text()) if a.spec else None
        except (OSError, specmod.SpecError) as e:
            print(f"agent-task: invalid spec: {e}", file=sys.stderr)
            return 2
        if s is not None and _spec_changed(a.id, s) and _refused_size(s, a.over_budget):
            return 2
        if rexui.available() and not rexui.handoff().detached:  # like run: in the background, followed here
            return rexui.run_in_background(argv[argv.index("resume"):], Path.cwd())
        return task.resume(a.id, s, a.over_budget)
    if a.cmd == "status":
        return _status(a.id)
    return _stats()


if __name__ == "__main__":
    from .langgraph_env import bootstrap
    bootstrap("agentkit.cli", sys.argv[1:])
    sys.exit(main())
