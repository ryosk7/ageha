"""ageha: one command for the harness.

  ageha run SPEC.md [-C DIR] [--base BRANCH] [--mode local|github] [--tab]
                               delegate a spec (the implementer agent implements, reviewers check, the policy gates the merge)
  ageha status [ID]            tasks with their state and the next step (repairs stale "running" records)
  ageha watch [--once]         live progress (open it in its own Rex tab)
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
import shutil
import subprocess
import sys
import time
from pathlib import Path

from agentkit import cli as agentkit_cli
from agentkit import events, store, task

from . import views

WATCH_TAB = "ageha 進捗"


def _tasks() -> list:
    return store.all_tasks()


def human_terminal() -> bool:
    """Approval is for a person at a terminal, never for an agent (agents run without a TTY, or inside Claude Code)."""
    return sys.stdin.isatty() and sys.stdout.isatty() and not os.environ.get("CLAUDECODE")


def cmd_status(task_id: str | None) -> int:
    fixed = task.reconcile_stale()
    for tid in fixed:
        print(f"記録を直しました: {tid} は実行中のまま止まっていたので「中断」にしました（差分は保存済み）。")
    if task_id:
        print(views.detail(store.load(task_id)))
        return 0
    tasks = _tasks()
    if not tasks:
        print("タスクはまだありません。")
        return 0
    for t in tasks[-20:]:
        print(views.one_line(t))
    waiting = [t for t in tasks if t.status.value == "needs_human"]
    if waiting:
        print(f"\n承認待ちが {len(waiting)} 件あります。`ageha approve` で確認できます。")
    return 0


def cmd_watch(once: bool) -> int:
    if once:
        print(views.progress(_tasks()))
        return 0
    try:
        while True:
            sys.stdout.write("\033[H\033[2J" + views.progress(_tasks()) + "\n")
            sys.stdout.flush()
            time.sleep(5)
    except KeyboardInterrupt:
        return 0


def cmd_approve(task_id: str | None, ask=input) -> int:
    if not human_terminal():
        print("ageha approve は、人がターミナル（Rex のペインなど）で実行します。エージェントからは承認できません。",
              file=sys.stderr)
        return 2
    if task_id:
        candidates = [store.load(task_id)]
    else:
        # needs_human first; then escalated tasks whose work still exists (approving one overrides the reviewers)
        candidates = [t for t in _tasks() if t.status.value == "needs_human"]
        candidates += [t for t in _tasks() if t.status.value == "escalated" and t.worktree and Path(t.worktree).is_dir()]
    if not candidates:
        print("承認待ちの変更はありません。")
        return 0
    rc = 0
    for i, t in enumerate(candidates, 1):
        print(f"\n[{i}/{len(candidates)}]")
        print(views.approval_summary(t))
        question = "\nこの変更を承認して merge しますか？ [y/N/q] "
        if t.status.value == "escalated":
            question = ("\nこのタスクはレビューが通らずに止まりました。残っている指摘を承知のうえで merge しますか？"
                        f"（続けて直させるなら `ageha resume {t.id}`） [y/N/q] ")
        answer = ask(question).strip().lower()
        if answer == "q":
            print("終了します。")
            break
        if answer != "y":
            print("承認しませんでした（そのまま残します）。")
            continue
        code = task.approve(t.id)
        print("merge しました。" if code == 0 else f"承認しましたが、merge できませんでした（終了コード {code}）。"
              f"`ageha status {t.id}` で理由を確認できます。")
        rc = rc or code
    return rc


def cmd_discard(task_id: str) -> int:
    """Drop the task. The pipeline's JSON report is suppressed; one line says where the work was saved."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):  # the JSON report is not for humans
            task.discard(task_id)
    except SystemExit as exc:
        print(f"破棄できません: {exc.code}", file=sys.stderr)
        return 2
    except KeyError as exc:
        print(f"破棄できません: {exc}", file=sys.stderr)
        return 2
    t = store.load(task_id)
    if t.final_patch:
        print(f"破棄しました: {t.id}（作業は {t.final_patch} に保存しました）")
    else:
        print(f"破棄しました: {t.id}（保存する変更はありませんでした）")
    return 0


def open_watch_tab() -> None:
    """Show progress in its own Rex tab (once): only inside Rex, and only if the tab is not open yet."""
    rex = shutil.which("rex")
    if not rex or not os.environ.get("REX_BLOCK"):
        return
    windows = subprocess.run([rex, "window", "ls"], capture_output=True, text=True).stdout
    if WATCH_TAB in windows:
        return
    ageha = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "ageha")
    p = subprocess.run([rex, "run", "--focus=false", "--", ageha, "watch"], capture_output=True, text=True)
    block = p.stdout.strip().splitlines()[-1] if p.returncode == 0 and p.stdout.strip() else ""
    window = window_of_block(subprocess.run([rex, "window", "ls", "--json"], capture_output=True, text=True).stdout,
                             block)
    if window:
        subprocess.run([rex, "window", "rename", window, WATCH_TAB], capture_output=True)


def window_of_block(windows_json: str, block: str) -> str | None:
    """The id of the Rex window that holds `block` (from `rex window ls --json`)."""
    try:
        windows = json.loads(windows_json).get("windows", [])
    except (ValueError, AttributeError):
        return None
    for w in windows:
        for layer in w.get("layers", []):
            if any(b.get("block_id") == block for b in layer.get("blocks", [])):
                return w.get("window_id")
    return None


def cmd_models(argv: list[str]) -> int:
    from agentkit import fit, observe, registry
    models = registry.load()
    if argv[:1] == ["observe"]:
        obs = observe.collect(_tasks())
        for name, o in sorted(obs.items()):
            print(f"{name}: レビュー {o.reviews} 回（使えなかった {o.unavailable}）、重大な指摘 {o.blocking} 件"
                  f"（根拠不足で格下げ {o.downgraded}）、実装 {o.implemented} 件"
                  + (f"、止まり方 {dict(o.stops)}" if o.stops else ""))
        suggestions = observe.suggest(models, obs)
        if not suggestions:
            print("\n記録から見て、models.json の値を変える根拠はまだありません。")
            return 0
        print("\nmodels.json の見直し案（書き換えはレビューを経たコミットで）:")
        for s in suggestions:
            print(f"  {s.model}.{s.trait}: {s.current} → {s.proposed}（{s.evidence}）")
        return 1 if "--check" in argv else 0  # --check: a suggestion puts it in the monthly hygiene report
    if argv:
        print("ageha models [observe]", file=sys.stderr)
        return 2
    for m in models.values():
        print(f"{m.name}: 系統 {m.family}、推論 {m.reasoning}、較正 {m.calibration}、構造化 {m.structured}、"
              f"ツール {m.tool_use}、費用 {m.cost}、同時 {m.concurrency}" + ("、手元から出ない" if not m.egress else ""))
    cast = fit.team(models)
    second = fit.second_opinions(models, cast.reviewer, cast.implementer)
    print(f"\n今の配役: 実装 {cast.implementer.name}、仕様レビュー {cast.contract.name}、コードレビュー {cast.reviewer.name}"
          f"、追加のレビュー {', '.join(m.name for m in second) or 'なし'}、"
          f"合議 {', '.join(m.name for m in fit.council(models))}")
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
        if "--tab" in rest:
            rest.remove("--tab")
            open_watch_tab()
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
        return cmd_watch("--once" in rest)
    if cmd == "approve":
        return cmd_approve(rest[0] if rest else None)
    if cmd == "recheck":
        ids = rest or [t.id for t in _tasks() if t.status.value == "needs_human" and t.worktree and Path(t.worktree).is_dir()]
        if not ids:
            print("承認待ちの変更はありません。")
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
        print(f"{events.import_legacy()} 件のタスクを出来事ログに取り込みました。")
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
    print(f"ageha: 知らないコマンドです: {cmd}\n{__doc__}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
