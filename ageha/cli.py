"""ageha: one command for the harness.

  ageha                        open the chat (when stdin and stdout are terminals; otherwise print this help)
  ageha run SPEC.md [-C DIR] [--base BRANCH] [--mode local|remote]
                               delegate a spec (the implementer agent implements, reviewers check, the policy gates the merge)
  ageha status [ID]            tasks with their state and the next step (repairs stale "running" records)
  ageha team [--json]          every agent's state (working, waiting, owes, resting, idle)
  ageha learn [--dry-run | --history [NAME] | --revert NAME]
                               move the tunables with the measurements of 14 days (--dry-run: compute and print,
                               learn nothing; --history: every learned change with its evidence; --revert: move
                               NAME back to its value before its last change, held for 14 days)
  ageha env check [--verify]   run git, the toolchain (and with --verify the verify command) in the implementer's
                               sandbox, in a temporary worktree of this repository: one line per command and why not
  ageha hr [--file]          each reviewer's missed blocking findings (found by another reviewer of the same
                               round) in 14 days, and proposals for reviewers who miss most (--file: file them
                               as issues, one open issue per reviewer)
  ageha hr --recruit [--dry-run]  HR reads the whole record now and proposes hires and retirements of bots, filed
                               for chief as hr_hire / hr_retire issues (--dry-run: print them, file nothing)
  ageha hire NAME              make HR's drafted bot NAME one of your bots and close its `hire:NAME` issue
  ageha improve [--dry-run]    the improvement bot works the oldest open issue (HR's proposals are left to chief):
                               the architect drafts one small spec, checked and queued (--dry-run: take, comment and queue nothing)
  ageha manager [--dry-run] [--json]  recheck merges that failed because main moved, resume transient stops once,
                               report the rest to chief's inbox (--dry-run: start and write nothing)
  ageha watch [ID [--feed]] [--once]  the agents at work (keys: Enter details, t tab, p pane, i instruct the
                               implementer), one task, or its agents' live actions
  ageha approve [ID]           review and approve waiting tasks: a summary, then y / N / q
  ageha recheck [ID]           put tasks waiting for a human through the current gate again (no approval implied)
  ageha discard ID             drop a task (its work is kept as a patch)
  ageha history ID             the task's recorded events
  ageha stats                  outcomes, revert rate, recurring findings; `flow [--days N] [--json]`: lead time,
                               time per phase, send-backs, the bottleneck and the wait for the person
  ageha import                 load tasks from before the event log into it
  ageha resume ID [--spec S]   continue a stopped task's saved work (optionally with an amended spec)
  ageha queue [add SPEC [-C DIR] [--base B] [--after ID ...] | drop ID | fill]
                               queued specs start by themselves when a running task ends, within capacity
  ageha priority [done REASON] why a review of the order of roadmaps, steps and queued tasks is due; done:
                               record the review with its reason (D-0058)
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
import time
from pathlib import Path

from agentkit import cli as agentkit_cli
from agentkit import events, human, store, task
from agentkit.text import say

from . import approval, chat, views

APPROVE_REFUSAL = approval.REFUSAL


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
    superseded = task.successors(tasks)
    for t in tasks[-20:]:
        if t.id in superseded:
            print(f"{views.pad(f'superseded by {superseded[t.id]}', 32)}  {t.id}  "
                  f"{t.title[:60]}")
        else:
            print(views.one_line(t))
    waiting = approval.waiting(tasks)
    if waiting:
        print("\n" + say("Waiting for approval: {n}. Review them with `ageha approve`.", n=len(waiting)))
    return 0


def cmd_team(argv: list[str]) -> int:
    from dataclasses import asdict
    from . import team
    ap = argparse.ArgumentParser(prog="ageha team")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)
    rows = team.rows()
    if args.as_json:
        print(json.dumps([asdict(r) for r in rows], indent=2))
        return 0
    for line in team.lines(rows):
        print(line)
    return 0


def cmd_merged(argv: list[str]) -> int:
    """What merged without the person since they last looked (agentkit/autorevert.py; team/S6, D-0051)."""
    from agentkit import autorevert
    ap = argparse.ArgumentParser(prog="ageha merged")
    ap.add_argument("--all", action="store_true", help="the last 7 days; marks nothing as seen")
    args = ap.parse_args(argv)
    now = time.time()
    tasks = autorevert.unseen(now, since=autorevert.week_before(now) if args.all else None)
    for t in tasks:
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(autorevert.merged_at(t.id)))
        print(f"{t.short} {when} PR {t.pr_url} {t.title}")
    if not tasks:
        print(say("Nothing merged without you since you last looked."))
    if not args.all:
        autorevert.mark_seen(now)
    return 0


def cmd_revert(argv: list[str]) -> int:
    """Revert one change that merged, through a PR merged at once; only a person at a terminal (D-0051)."""
    from agentkit import autorevert
    ap = argparse.ArgumentParser(prog="ageha revert")
    ap.add_argument("id")
    args = ap.parse_args(argv)
    try:
        url = autorevert.revert(args.id)
    except human.NotHuman as exc:
        print(say("Cannot revert: {error}", error=exc), file=sys.stderr)
        return 2
    except SystemExit as exc:
        print(say("Cannot revert: {error}", error=exc.code), file=sys.stderr)
        return 2
    except KeyError as exc:
        print(say("Cannot revert: {error}", error=exc.args[0]), file=sys.stderr)
        return 2
    print(url)
    return 0


def cmd_learn(argv: list[str]) -> int:
    """The learners (agentkit/learners.py; roadmap adaptive/S2): one line per tunable, moved or why not."""
    from agentkit import learners
    ap = argparse.ArgumentParser(prog="ageha learn")
    one = ap.add_mutually_exclusive_group()
    one.add_argument("--dry-run", action="store_true")
    one.add_argument("--history", nargs="?", const="", default=None, metavar="NAME")
    one.add_argument("--revert", metavar="NAME")
    args = ap.parse_args(argv)
    if args.revert is None and args.history is None:
        lines = learners.run(time.time(), dry_run=args.dry_run)
    else:
        try:
            lines = ([learners.revert(args.revert)] if args.revert is not None
                     else learners.history(args.history or None))
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
    for line in lines:
        print(line)
    return 0


def cmd_env(argv: list[str]) -> int:
    """`ageha env check` (agentkit/envcheck.py; roadmap environment/S1, D-0067): the probes run in the
    implementer's sandbox, one classified line each; exit 1 when any is not ok."""
    from agentkit import envcheck, gitutil
    ap = argparse.ArgumentParser(prog="ageha env")
    ap.add_argument("action", choices=["check"])
    ap.add_argument("--verify", action="store_true", help="also run the verify command")
    args = ap.parse_args(argv)
    repo = gitutil.toplevel(Path.cwd())
    implementer = task._available_cast(repo=repo).implementer
    results = envcheck.check(repo, implementer, store.ROOT / "envcheck", with_verify=args.verify)
    for line in envcheck.lines(results):
        print(line)
    return 0 if all(envcheck.classify(r) == "ok" for r in results) else 1


def cmd_browser(argv: list[str]) -> int:
    """`ageha browser serve [--out DIR]` (agentkit/browser.py; roadmap environment/S6, D-0067): exec the dev server
    and the headless MCP server in a loopback-only namespace for this repository; `config`: the MCP config JSON."""
    from agentkit import browser, gitutil
    ap = argparse.ArgumentParser(prog="ageha browser")
    ap.add_argument("action", choices=["serve", "config"])
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    if args.action == "config":
        command = str(Path(__file__).resolve().parent.parent / "bin" / "ageha")
        print(json.dumps({"mcpServers": {"playwright": {"command": command, "args": ["browser", "serve"]}}}))
        return 0
    repo = gitutil.toplevel(Path.cwd())
    out = (args.out or store.ROOT / "browser" / f"{repo.name}-{time.strftime('%Y%m%d-%H%M%S')}").resolve()
    out.mkdir(parents=True, exist_ok=True)
    a = browser.argv(repo, out)
    os.execvp(a[0], a)
    return 1  # not reached


def cmd_hr(argv: list[str]) -> int:
    """HR (agentkit/hr.py; roadmap team/S4): the missed-findings table and the proposals it argues for."""
    from agentkit import hr
    ap = argparse.ArgumentParser(prog="ageha hr")
    ap.add_argument("--file", action="store_true")
    ap.add_argument("--recruit", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    now = time.time()
    if args.recruit:
        from agentkit import gitutil
        try:
            repo = gitutil.toplevel(Path.cwd())
        except gitutil.GitError:
            print("ageha hr --recruit: run it inside a git repository (it reads the record there)", file=sys.stderr)
            return 2
        for line in hr.recruit(now, repo, act=not args.dry_run):
            print(line)
        return 0
    for name, (m, c) in hr.missed(now).items():
        print(f"{name} {m}/{c} {m / c:.2f}")
    for line in hr.run(now, act=args.file):
        print(line)
    return 0


def cmd_hire(argv: list[str]) -> int:
    """Hire the bot HR drafted to store.ROOT/hr/NAME (agentkit/bots.py; roadmap team/S14, D-0069)."""
    from agentkit import bots, issues
    ap = argparse.ArgumentParser(prog="ageha hire")
    ap.add_argument("name")
    args = ap.parse_args(argv)
    try:
        if not bots.NAME.fullmatch(args.name):
            raise bots.BotError(f"{args.name!r}: name must match {bots.NAME.pattern}")
        bot = bots.hire(store.ROOT / "hr" / args.name / "AGENTS.md")
    except bots.BotError as exc:
        print(say("ageha hire: {error}", error=exc), file=sys.stderr)
        return 1
    print(f"hired {bot.name}: owns {', '.join(bot.owns) or 'none'}; triggers {', '.join(bot.triggers) or 'none'}")
    for i in issues.all():
        if i.key == f"hire:{bot.name}" and i.state != "closed":
            issues.close(i.id, "chief", "hired by chief")
            print(say("{id} closed", id=i.id))
    return 0


def cmd_improve(argv: list[str]) -> int:
    """The improvement bot (agentkit/improve.py; roadmap team/S9): one open issue, one line of outcome."""
    from agentkit import gitutil, improve
    ap = argparse.ArgumentParser(prog="ageha improve")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    try:
        repo = gitutil.toplevel(Path.cwd())
    except gitutil.GitError:
        print("ageha improve: run it inside a git repository (the drafted spec is queued there)", file=sys.stderr)
        return 2
    print(improve.run(repo, time.time(), dry_run=args.dry_run))
    return 0


def cmd_manager(argv: list[str]) -> int:
    """The manager's mechanical sweep (agentkit/manager.py; roadmap team/S2)."""
    from agentkit import manager
    ap = argparse.ArgumentParser(prog="ageha manager")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)
    actions = manager.sweep(time.time(), act=not args.dry_run)
    if args.as_json:
        print(json.dumps(actions, indent=2, ensure_ascii=False))
        return 0
    for a in actions:
        print(f"{a['task']}  {a['action']}: {a['why']}")
    for a in actions:
        if "inbox" in a:
            print(json.dumps(a["inbox"], ensure_ascii=False))
    return 0


def cmd_flow(argv: list[str]) -> int:
    from agentkit import flow
    ap = argparse.ArgumentParser(prog="ageha flow")
    ap.add_argument("--days", type=float, default=7)
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)
    sm = flow.summary(store.all_tasks(), time.time() - args.days * 86400)
    if args.as_json:
        print(json.dumps(sm, indent=2))
        return 0
    for line in flow.lines(sm, args.days):
        print(line)
    return 0


def cmd_roadmap(argv: list[str]) -> int:
    """Each step's progress derived from the task records, next to the status written in the file (D-0065)."""
    from agentkit import gitutil, roadmap
    ap = argparse.ArgumentParser(prog="ageha roadmap")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)
    try:
        repo = gitutil.toplevel(Path.cwd())
    except gitutil.GitError:
        print("ageha roadmap: run it inside a git repository (it reads docs/roadmaps there)", file=sys.stderr)
        return 2
    rows = roadmap.progress(roadmap.load_dir(repo / roadmap.DIR), _tasks())
    if args.as_json:
        print(json.dumps(rows, indent=2))
        return 0
    for line in roadmap.progress_lines(rows):
        print(line)
    return 0


def cmd_approve(task_id: str | None, ask=input) -> int:
    return approval.review(task_id, via="terminal", ask=ask)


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
    from agentkit import fit, modelfacts, observe, registry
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
    cast = fit.team(models, registry.roles(), self_review=registry.self_review_allowed())
    second = fit.second_opinions(models, cast.reviewer, cast.implementer)
    print("\n" + say("Current cast: implementer {implementer}, spec review {contract}, spec amendment {architect}, "
                     "code review {reviewer}, extra reviewers {second}, council {council}",
                     implementer=cast.implementer.name, contract=cast.contract.name,
                     architect=cast.architect.name if cast.architect else say("none"), reviewer=cast.reviewer.name,
                     second=", ".join(m.name for m in second) or say("none"),
                     council=", ".join(m.name for m in fit.council(models))))
    print("\nSeen per endpoint:")
    seen = modelfacts.scopes()
    if not seen:
        print("  No calls observed yet.")
    else:
        for sc in seen:
            s = modelfacts.summary(sc)
            parts = [
                f"{s.calls} calls (last 200)",
                f"{s.failures} failures",
                f"{s.overflows} overflows",
                f"{s.rate_limits} rate-limited",
            ]
            if s.stated_context_window is not None:
                parts.append(f"context {s.stated_context_window}")
            if s.stated_max_output_tokens is not None:
                parts.append(f"max output {s.stated_max_output_tokens}")
            if s.median_elapsed_s is not None:
                parts.append(f"median {s.median_elapsed_s:.2f}s")
            print(f"  {sc}: " + ", ".join(parts))
    _print_admission()
    return 0


def _print_admission() -> None:
    """Per scope with admission state: its limit, live holders and last limit change (agentkit/admission.py)."""
    import time

    from agentkit import admission
    try:
        rows = admission.status()
    except (admission.Timeout, OSError) as e:
        print(f"\nAdmission: unavailable ({e})")
        return
    if not rows:
        return
    print("\nAdmission:")
    for r in rows:
        c = r["last_change"]
        if c is None:
            change = "none yet"
        else:
            at = c.get("time")
            ago = f", {_age(max(0.0, time.time() - at))} ago" if isinstance(at, (int, float)) else ""
            change = f"{c.get('old')} → {c.get('new')} ({c.get('reason')}{ago})"
        print(f"  {r['scope']}: limit {r['limit']}, {r['holders']} holding, last change {change}")


def _age(seconds: float) -> str:
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def cmd_queue(argv: list[str]) -> int:
    """The queue of specs that start by themselves when a running task ends (agentkit/queue.py)."""
    import time
    from agentkit import queue
    ap = argparse.ArgumentParser(prog="ageha queue")
    sub = ap.add_subparsers(dest="cmd")
    a = sub.add_parser("add")
    a.add_argument("spec", type=Path)
    a.add_argument("-C", dest="dir", type=Path, default=Path("."))
    a.add_argument("--base")
    a.add_argument("--after", nargs="+", action="extend", default=[], metavar="ID")
    sub.add_parser("drop").add_argument("id")
    sub.add_parser("fill")
    sub.add_parser("launch").add_argument("id")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "add":
            e = queue.add(args.spec, args.dir, args.after, args.base)
            print(say("Queued: {id}", id=e["id"]))
            for qid in queue.fill():
                print(say("Started: {id}", id=qid))
            return 0
        if args.cmd == "drop":
            queue.drop(args.id)
            print(say("Dropped: {id}", id=args.id))
            return 0
    except queue.QueueError as e:
        print(say("ageha queue: {error}", error=e), file=sys.stderr)
        return 2
    if args.cmd == "fill":
        for qid in queue.fill():
            print(say("Started: {id}", id=qid))
        return 0
    if args.cmd == "launch":
        return queue.launch(args.id)
    entries = queue.entries()
    if not entries:
        print(say("The queue is empty."))
    now = time.time()
    for e in entries:
        cols = [e["id"], e["state"], _age(now - e["added"]), e.get("title", ""),
                "after " + ",".join(e["after"]) if e["after"] else "", e.get("task") or "",
                e.get("reason", "") if e["state"] == "failed" else ""]
        print("\t".join(cols).rstrip())
    return 0


def _long_id(ref: str) -> str:
    """The long id for a typed task id; an id with no match stays as typed, so the command reports it as before.
    Raises store.AmbiguousId."""
    try:
        return store.resolve(ref)
    except store.AmbiguousId:
        raise
    except KeyError:
        return ref


def cmd_issues(argv: list[str]) -> int:
    """The shared issue store (agentkit/issues.py, D-0054): agents file, take, comment and close; anyone lists."""
    from agentkit import issues
    sub = argv[0] if argv and argv[0] in ("show", "file", "take", "comment", "close") else ""
    ap = argparse.ArgumentParser(prog=f"ageha issues {sub}".rstrip())
    if sub in ("show", "take", "comment", "close"):
        ap.add_argument("id")
    if sub in ("", "show"):
        ap.add_argument("--json", action="store_true")
    if sub == "":
        ap.add_argument("--all", action="store_true")
    if sub == "file":
        ap.add_argument("--title", required=True)
        ap.add_argument("--kind", required=True)
        ap.add_argument("--task", default="")
        ap.add_argument("--key", default="")
    if sub in ("file", "take", "comment"):
        ap.add_argument("--by", required=True)
    if sub == "close":
        ap.add_argument("--by", default="person")
        ap.add_argument("resolution")
    args = ap.parse_args(argv[1:] if sub else argv)
    try:
        if sub == "file":
            try:
                task_id = _long_id(args.task) if args.task else ""
            except store.AmbiguousId as exc:
                print(exc.args[0], file=sys.stderr)
                return 2
            issue = issues.file(args.title, sys.stdin.read(), args.kind, args.by, task=task_id, key=args.key)
            seen_again = issue.history[-1]["what"] == "seen_again"
            print(say("{id} seen again", id=issue.id) if seen_again else issue.id)
            return 0
        if sub == "take":
            issue = issues.take(args.id, args.by)
            print(say("{id} taken by {owner}", id=issue.id, owner=issue.owner))
            return 0
        if sub == "comment":
            issue = issues.comment(args.id, args.by, sys.stdin.read())
            print(say("{id}: comment added", id=issue.id))
            return 0
        if sub == "close":
            issue = issues.close(args.id, args.by, args.resolution)
            print(say("{id} closed", id=issue.id))
            return 0
        if sub == "show":
            issue = issues.get(args.id)
            if args.json:
                print(json.dumps(issue.to_dict(), ensure_ascii=False, indent=1))
                return 0
            print(f"{issue.id} {issue.title}")
            for label, value in (("State", issue.state), ("Owner", issue.owner or "-"), ("Kind", issue.kind),
                                 ("Filed by", issue.filed_by), ("Task", issue.task or "-"),
                                 ("Key", issue.key or "-")):
                print(say("{label}: {value}", label=say(label), value=value))
            print(say("Body:"))
            print(issue.body)
            print(say("History:"))
            for h in issue.history:
                when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(h["ts"]))
                print(f"  {when} {h['who']} {h['what']}" + (f": {h['text']}" if h["text"] else ""))
            return 0
    except issues.IssueError as exc:
        print(say("ageha issues: {error}", error=issues.one_line(str(exc))), file=sys.stderr)
        return 2
    shown = [i for i in issues.all() if args.all or i.state != "closed"]
    if args.json:
        print(json.dumps([i.to_dict() for i in shown], ensure_ascii=False, indent=1))
        return 0
    if not shown:
        print(say("No open issues."))
    now = time.time()
    for i in shown:
        print("\t".join([i.id, i.state, i.owner or "-", i.kind, _age(max(0.0, now - i.created)),
                         issues.one_line(i.title)]))
    return 0


def _decision_dirs() -> list[Path]:
    from agentkit import decisions, gitutil
    dirs = [decisions.personal_dir()]
    try:
        dirs.insert(0, gitutil.toplevel(Path.cwd()) / decisions.DIR)
    except gitutil.GitError:
        pass
    return [d for d in dirs if d.is_dir()]


def cmd_priority(argv: list[str]) -> int:
    """The moments that make a priority review due (D-0058); `done REASON` records the review."""
    import time
    from agentkit import priority
    done = argv[:1] == ["done"]
    if argv and not (done and len(argv) == 2 and argv[1].strip()):
        print("ageha priority [done REASON]", file=sys.stderr)
        return 2
    now = time.time()
    moments, covered_until, decisions_until = priority.due(now, _decision_dirs())
    if done:
        priority.record(argv[1], moments, covered_until, decisions_until, now)
    for line in moments:
        print(line)
    if done:
        print(say("Recorded."))
    elif not moments:
        print(say("No priority review is due."))
    else:
        _print_constraint_question(now)
    return 0


def _print_constraint_question(now: float) -> None:
    """D-0064: a due review also asks which constraint costs the most now; the flow numbers are its evidence.
    Written to stderr so stdout stays the moment lines."""
    import sqlite3

    from agentkit import flow
    print("Design question: which constraint costs the most now, and is it still needed? (D-0064)", file=sys.stderr)
    try:
        flow_lines = flow.lines(flow.summary(store.all_tasks(), now - 7 * 86400), 7)
    except (OSError, ValueError, sqlite3.Error) as e:
        print(f"  (flow numbers unavailable: {e})", file=sys.stderr)
        return
    for line in flow_lines:
        print("  " + line, file=sys.stderr)


def cmd_replay_review(argv: list[str]) -> int:
    """Replay past code reviews with MODEL (D-0063): how often it blocks where a past reviewer did, and how often
    it blocks work that merged. Writes one JSON line per case under the state dir."""
    import time
    from agentkit import registry, replay
    ap = argparse.ArgumentParser(prog="ageha replay-review")
    ap.add_argument("model")
    ap.add_argument("--limit", type=int, default=10)
    args = ap.parse_args(argv)
    models = registry.load()
    if args.model not in models:
        print(f"ageha replay-review: unknown model {args.model} (known: {', '.join(sorted(models))})",
              file=sys.stderr)
        return 2
    out = store.ROOT / "replay" / f"{args.model}-{int(time.time())}.jsonl"
    print(out, flush=True)

    def line(r: dict) -> None:
        verdict = f"error: {r['error']}" if r["error"] is not None else (
            f"blocked ({len(r['replay_blocking'])})" if r["replay_blocking"] else "approved")
        print(f"{r['kind']:6}  {r['task_id']} round {r['round']}: {verdict} "
              f"(past blocking: {len(r['past_blocking'])}, {r['seconds']}s)", flush=True)

    counts = replay.run(models[args.model], replay.cases(args.limit), out, line)
    print(f"caught cases blocked: {counts['caught_blocked']}/{counts['caught_run']}; clean cases blocked: "
          f"{counts['clean_blocked']}/{counts['clean_run']}; errors: {counts['errors']}", flush=True)
    return 0


def _id_index(cmd: str, rest: list[str]) -> int | None:
    """Where the task id is in `rest` for the commands that take one id."""
    if cmd in ("discard", "status", "approve", "history", "watch", "revert"):
        return next((i for i, arg in enumerate(rest) if not arg.startswith("-")), None)
    if cmd == "resume":
        # agent-task resume (agentkit/cli.py) has only options with a value (--spec, --over-budget) besides -h
        i = 0
        while i < len(rest):
            arg = rest[i]
            if arg == "--":
                return i + 1 if i + 1 < len(rest) else None
            if not arg.startswith("-"):
                return i
            i += 1 if "=" in arg else 2
    return None


def _resolve_ids(cmd: str, rest: list[str]) -> list[str]:
    """`rest` with the task id(s) the person typed (short id, prefix or long id) replaced by long ids (D-0059);
    everything else stays as typed. Raises store.AmbiguousId."""
    rest = list(rest)
    if cmd in ("discard", "resume"):  # their parser owns help: asked for, it is shown whatever the id
        options = rest[:rest.index("--")] if cmd == "resume" and "--" in rest else rest
        if any(arg in ("-h", "--h", "--he", "--hel", "--help") for arg in options):  # argparse takes abbreviations
            return rest
    if cmd == "recheck":
        return [_long_id(arg) for arg in rest]
    i = _id_index(cmd, rest)
    if i is not None:
        rest[i] = _long_id(rest[i])
    return rest


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        if human.human_terminal():
            return chat.run()
        print(__doc__)
        return 0
    if argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    from . import onboarding
    if onboarding.needed(argv):
        try:
            onboarding.onboard()
        except (EOFError, KeyboardInterrupt):
            print("\nageha: the questions were skipped; they come again next time (or `ageha config`).")
    cmd, rest = argv[0], argv[1:]
    try:
        rest = _resolve_ids(cmd, rest)
    except store.AmbiguousId as exc:
        print(exc.args[0], file=sys.stderr)
        return 2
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
    if cmd == "team":
        return cmd_team(rest)
    if cmd == "learn":
        return cmd_learn(rest)
    if cmd == "env":
        return cmd_env(rest)
    if cmd == "browser":
        return cmd_browser(rest)
    if cmd == "hr":
        return cmd_hr(rest)
    if cmd == "merged":
        return cmd_merged(rest)
    if cmd == "revert":
        return cmd_revert(rest)
    if cmd == "hire":
        return cmd_hire(rest)
    if cmd == "improve":
        return cmd_improve(rest)
    if cmd == "manager":
        return cmd_manager(rest)
    if cmd == "flow":
        return cmd_flow(rest)
    if cmd == "roadmap":
        return cmd_roadmap(rest)
    if cmd == "watch":
        from . import tui
        ids = [a for a in rest if not a.startswith("-")]
        return tui.watch(ids[0] if ids else None, feed="--feed" in rest, once="--once" in rest)
    if cmd == "approve":
        return cmd_approve(rest[0] if rest else None)
    if cmd == "recheck":
        ids = rest or [t.id for t in approval.waiting(_tasks()) if t.worktree and Path(t.worktree).is_dir()]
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
    if cmd == "queue":
        return cmd_queue(rest)
    if cmd == "priority":
        return cmd_priority(rest)
    if cmd == "issues":
        return cmd_issues(rest)
    if cmd == "replay-review":
        return cmd_replay_review(rest)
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
    from agentkit.langgraph_env import bootstrap
    bootstrap("ageha.cli", sys.argv[1:])
    sys.exit(main())
