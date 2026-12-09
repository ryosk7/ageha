"""The agent-task loop: contract review -> implement -> verify -> adversarial review -> merge gate -> merge.

Exit codes of `run` / `approve`: 0 merged, 3 needs a human (verified, policy says ask),
4 escalated (no clean review within MAX_ROUNDS), 5 contract rejected (revise the spec), 1 error.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from . import agents, gitutil, policy, reviewers, store, tracing, verify
from .spec import Spec
from .store import Status, Task

MAX_ROUNDS = 3
CO_AUTHOR = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
EXIT = {Status.MERGED: 0, Status.NEEDS_HUMAN: 3, Status.ESCALATED: 4, Status.CONTRACT_REJECTED: 5,
        Status.ERROR: 1, Status.DISCARDED: 0}


class GateFailure(RuntimeError):
    """A precondition for merging no longer holds (e.g. rebase conflict, verify fails after rebase)."""


# ---------------------------------------------------------------- helpers

def _say(msg: str) -> None:
    print(f"[agent-task] {msg}", flush=True)


def _gh(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    p = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise GateFailure(f"gh {' '.join(args[:2])} failed: {p.stderr.strip()[:500]}")
    return p


def detect_mode(repo: Path) -> str:
    url = gitutil.remote_url(repo) or ""
    if "github.com" in url and shutil.which("gh"):
        if subprocess.run(["gh", "auth", "status"], capture_output=True).returncode == 0:
            return "github"
    return "local"


def _feedback_from_review(review: dict) -> str:
    lines = ["An independent reviewer requested changes. Fix every blocking finding, keep the scope, re-run "
             "verification, and report what you changed for each finding.", ""]
    for i, f in enumerate(review["findings"], 1):
        lines.append(f"{i}. [{f['severity']}/{f['category']}{'/' + f['reviewer'] if 'reviewer' in f else ''}] {f['summary']}\n   evidence: {f['evidence']}")
    return "\n".join(lines)


def _squash_message(t: Task, spec: Spec) -> str:
    last = t.rounds[-1] if t.rounds else {}
    who = ", ".join((last.get("review") or {}).get("reviewers", ["claude"]))
    return (f"{spec.title}\n\nImplemented by claude-qwen, adversarially reviewed by {who} "
            f"({len(t.rounds)} round(s)), verified with {last.get('verify_label', '?')}.\n\n"
            f"Agent-Task: {t.id}\n{CO_AUTHOR}")


def _unavailable_reasons(t: Task) -> list[str]:
    """A configured reviewer that could not review the final round: merged must mean all of them approved."""
    last = (t.rounds[-1].get("review") or {}) if t.rounds else {}
    return [f"configured reviewer {name} could not review: {why}" for name, why in last.get("unavailable", {}).items()]


def _base_policy_text(repo: Path, sha: str) -> str | None:
    p = subprocess.run(["git", "-C", str(repo), "show", f"{sha}:{policy.POLICY_FILE}"], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else None


def _cleanup(t: Task, delete_branch: bool) -> None:
    repo = Path(t.repo)
    if t.worktree and Path(t.worktree).exists():
        gitutil.git(repo, "worktree", "remove", "--force", t.worktree)
    if delete_branch and t.branch:
        gitutil.git(repo, "branch", "-D", t.branch, check=False)


# ---------------------------------------------------------------- loop

def run(repo_dir: Path, spec: Spec, base: str | None, mode: str | None) -> int:
    repo = gitutil.toplevel(repo_dir)
    base = base or gitutil.current_branch(repo)
    if not base:
        raise SystemExit("agent-task: repository is on a detached HEAD; pass --base")
    base_sha = gitutil.rev(repo, base)
    mode = mode or detect_mode(repo)
    t = Task(id=store.new_id(spec.title), repo=str(repo), base=base, base_sha=base_sha, mode=mode, title=spec.title)
    t.branch, t.worktree = f"agent/{t.id}", str(store.ROOT / "worktrees" / t.id)
    t.dir.mkdir(parents=True, exist_ok=True)
    (t.dir / "spec.md").write_text(spec.raw)
    scratch = t.dir / "scratch"
    scratch.mkdir(exist_ok=True)
    t.save()
    _say(f"task {t.id} ({mode}) on {base}@{base_sha[:8]}; state: {t.dir}")
    tracing.begin(t.id, spec.title, mode).open_root("agent-task run", "agent", input=spec.raw,
                                                   **tracing.metadata(repo=str(repo), base=base))

    try:
        gitutil.git(repo, "worktree", "add", "-q", "-b", t.branch, t.worktree, base_sha)
        wt = Path(t.worktree)

        _say("contract review (independent claude)...")
        with tracing.phase("contract review", "evaluator", **tracing.metadata(reviewer="claude")):
            t.contract = agents.review_contract(wt, spec.raw, t.dir / "logs" / "contract.txt", scratch)
            tracing.annotate(output=t.contract)
        t.save()
        if not t.contract["agree"]:
            _cleanup(t, delete_branch=True)
            t.finish(Status.CONTRACT_REJECTED, "revise the spec: " + "; ".join(t.contract["issues"]))
            return _report(t)

        prompt = spec.raw
        if t.contract["advice"]:
            prompt += "\n\nReviewer advice (optional, do not widen scope):\n" + "\n".join("- " + a for a in t.contract["advice"])
        for n in range(1, MAX_ROUNDS + 1):
            rnd: dict = {"round": n}
            t.rounds.append(rnd)
            _say(f"round {n}/{MAX_ROUNDS}: implementing (claude-qwen)...")
            with tracing.phase(f"round {n}: implement", "agent", input=prompt, **tracing.metadata(agent="claude-qwen", round=n)):
                reply = agents.implement(wt, prompt, t.dir / "logs" / f"qwen-{n}.txt", resume=t.qwen_session)
                tracing.annotate(output=reply.text[-4000:])
            t.qwen_session = reply.session_id or t.qwen_session
            rnd["qwen_report"] = reply.text[-4000:]
            gitutil.commit_all(wt, f"agent-task {t.id} round {n}")
            t.save()
            if gitutil.rev(wt, "HEAD") == base_sha:
                rnd["outcome"] = "no changes"
                prompt = "You made no changes to the repository. Implement the spec now."
                continue

            with tracing.phase(f"round {n}: verify", "tool", **tracing.metadata(round=n)):
                v = verify.run(wt)
                tracing.annotate(output=v.summary, **tracing.metadata(ok=v.ok, command=v.label),
                                 level=None if v.ok else "WARNING")
            rnd.update(verify_ok=v.ok, verify_label=v.label, verify_summary=v.summary)
            if not v.ok:
                rnd["outcome"] = "verify failed"
                t.save()
                _say(f"round {n}: {v.label} failed ({v.summary})")
                prompt = (f"Deterministic verification `{v.label}` failed ({v.summary}). Fix the cause; do not "
                          f"weaken tests or checks.\n\n--- output tail ---\n{v.tail}")
                continue

            when_ = reviewers.review_when()
            extra = reviewers.configured()
            ch = gitutil.changes(wt, base_sha)
            extra_globs = policy.parse_extra_globs(_base_policy_text(repo, base_sha))
            risks = policy.risk_reasons(ch, gitutil.diff(wt, base_sha), spec.allowed_paths, extra_globs)
            ran_before = any(r.get("extra_review", {}).get("ran") for r in t.rounds if r is not rnd)
            run_extra = bool(extra) and (when_ == "always" or bool(risks) or ran_before)
            if run_extra:
                run_reasons = risks or (["ran in an earlier round"] if ran_before else ["extra_review_when=always"])
            else:
                run_reasons = []
            rnd["extra_review"] = {"ran": run_extra, "reasons": run_reasons}
            _say(f"round {n}: adversarial review (independent claude{''.join(', ' + e for e in extra if run_extra)})...")
            with tracing.phase(f"round {n}: review (claude)", "evaluator", **tracing.metadata(reviewer="claude", round=n)):
                review = agents.review_code(wt, spec.raw, base_sha, v.label, t.dir / "logs" / f"review-{n}.txt", scratch)
                tracing.annotate(output=review)
            if run_extra:
                review_prompt = agents.code_review_prompt(spec.raw, base_sha, v.label, scratch)
                with tracing.phase(f"round {n}: review ({', '.join(extra)})", "evaluator",
                                   **tracing.metadata(reviewers=extra, round=n)):
                    results = reviewers.review_extra(extra, wt, review_prompt, t.dir / "logs", n, scratch)
                    tracing.annotate(output=results, level="WARNING" if any(isinstance(r, str) for r in results.values()) else None)
                review = reviewers.merge(review, results)
                for name, why in review.get("unavailable", {}).items():
                    _say(f"round {n}: reviewer {name} unavailable: {why}")
            elif extra:
                _say(f"round {n}: extra reviewers skipped (low risk)")
            if not gitutil.is_clean(wt):
                gitutil.discard_changes(wt)
                rnd["note"] = "reviewer modified the worktree; its changes were discarded"
            rnd["review"] = review
            rnd["outcome"] = review["verdict"]
            tracing.annotate_round(n, review)
            t.save()
            if review["verdict"] == "approve":
                return _finalize(t, spec, approved_by_human=False)
            _say(f"round {n}: changes requested ({sum(f['severity'] == 'blocking' for f in review['findings'])} blocking)")
            prompt = _feedback_from_review(review)

        t.status, t.message = Status.ESCALATED, (
            f"no clean review after {MAX_ROUNDS} rounds; inspect {t.worktree}, then revise the spec "
            f"(new task) or `agent-task discard {t.id}`")
        t.save()
        return _report(t)
    except (agents.AgentError, gitutil.GitError, GateFailure, OSError) as e:
        t.finish(Status.ERROR, f"{type(e).__name__}: {e}")
        return _report(t)


# ---------------------------------------------------------------- merge gate

def _prepare(t: Task, spec: Spec, onto: str) -> list[str]:
    """Rebase onto `onto`, re-verify, squash. Returns the policy reasons (empty = may auto-merge)."""
    wt = Path(t.worktree)
    if subprocess.run(["git", "-C", str(wt), "merge-base", "--is-ancestor", onto, "HEAD"]).returncode != 0:
        p = subprocess.run(["git", "-C", str(wt), "-c", "user.name=agent-task", "-c", "user.email=agent-task@localhost",
                            "rebase", "-q", onto], capture_output=True, text=True)
        if p.returncode != 0:
            subprocess.run(["git", "-C", str(wt), "rebase", "--abort"], capture_output=True)
            raise GateFailure(f"rebase onto {onto[:8]} conflicts: {p.stderr.strip()[:300]}")
    v = verify.run(wt)
    if not v.ok:
        raise GateFailure(f"{v.label} fails on the rebased code ({v.summary}):\n{v.tail[-2000:]}")
    gitutil.git(wt, "reset", "-q", "--soft", onto)
    gitutil.git(wt, "-c", "user.name=agent-task", "-c", "user.email=agent-task@localhost",
                "commit", "-q", "--no-verify", "-m", _squash_message(t, spec))
    ch = gitutil.changes(wt, onto)
    extra = policy.parse_extra_globs(_base_policy_text(Path(t.repo), onto))
    return policy.human_review_reasons(ch, gitutil.diff(wt, onto), spec.allowed_paths, extra)


def _finalize(t: Task, spec: Spec, approved_by_human: bool) -> int:
    repo = Path(t.repo)
    try:
        if t.mode == "github":
            return _finalize_github(t, spec, approved_by_human)
        onto = gitutil.rev(repo, t.base)
        reasons = _prepare(t, spec, onto) + _unavailable_reasons(t)
        t.human_reasons = reasons
        if reasons and not approved_by_human:
            t.status, t.message = Status.NEEDS_HUMAN, "verified and approved by the reviewer; policy requires a human"
            t.save()
            return _report(t)
        head = gitutil.rev(Path(t.worktree), "HEAD")
        checkout = gitutil.worktree_for_branch(repo, t.base)
        if checkout is not None:
            if not gitutil.is_clean(checkout):
                raise GateFailure(f"{t.base} is checked out at {checkout} with uncommitted changes; "
                                  f"commit or stash them, then `agent-task approve {t.id}`")
            gitutil.git(checkout, "merge", "-q", "--ff-only", head)
        else:
            gitutil.git(repo, "update-ref", f"refs/heads/{t.base}", head, onto)
        t.merge_commit = head
        _cleanup(t, delete_branch=True)
        t.finish(Status.MERGED, f"fast-forwarded {t.base} to {head[:8]}" + (" (human-approved)" if approved_by_human else ""))
    except GateFailure as e:
        t.status, t.message = Status.NEEDS_HUMAN, str(e)
        t.save()
    return _report(t)


def _finalize_github(t: Task, spec: Spec, approved_by_human: bool) -> int:
    wt, repo = Path(t.worktree), Path(t.repo)
    gitutil.git(wt, "fetch", "-q", "origin", t.base)
    onto = gitutil.rev(wt, "FETCH_HEAD")
    t.human_reasons = _prepare(t, spec, onto) + _unavailable_reasons(t)
    head = gitutil.rev(wt, "HEAD")
    gitutil.git(wt, "push", "-q", "--force-with-lease", "origin", f"HEAD:refs/heads/{t.branch}")
    if not t.pr_url:
        body = _pr_body(t)
        t.pr_url = _gh("pr", "create", "--base", t.base, "--head", t.branch, "--title", spec.title,
                       "--body", body, cwd=wt).stdout.strip().splitlines()[-1]
        t.save()
    if t.human_reasons and not approved_by_human:
        t.status, t.message = Status.NEEDS_HUMAN, f"PR open, policy requires a human: {t.pr_url}"
        t.save()
        return _report(t)
    _say(f"waiting for CI on {t.pr_url} ...")
    checks = _gh("pr", "checks", t.pr_url, "--watch", "--interval", "20", cwd=wt, check=False)
    if checks.returncode != 0 and "no checks reported" not in (checks.stderr + checks.stdout):
        raise GateFailure(f"CI failed on {t.pr_url}:\n{(checks.stdout + checks.stderr)[-1500:]}")
    _gh("pr", "merge", t.pr_url, "--squash", "--match-head-commit", head, cwd=wt)
    view = json.loads(_gh("pr", "view", t.pr_url, "--json", "mergeCommit", cwd=wt).stdout)
    t.merge_commit = (view.get("mergeCommit") or {}).get("oid")
    gitutil.git(wt, "push", "-q", "origin", "--delete", t.branch, check=False)
    _cleanup(t, delete_branch=True)
    t.finish(Status.MERGED, f"merged {t.pr_url}" + (" (human-approved)" if approved_by_human else ""))
    return _report(t)


def _pr_body(t: Task) -> str:
    lines = [f"Automated by `agent-task` ({t.id}). Implemented by claude-qwen; independent adversarial review by claude.", ""]
    for r in t.rounds:
        lines.append(f"- round {r['round']}: {r.get('outcome')} (verify: {r.get('verify_summary', '-')})")
        for f in (r.get("review") or {}).get("findings", []):
            lines.append(f"  - [{f['severity']}/{f['category']}] {f['summary']}")
    if t.human_reasons:
        lines += ["", "**Needs human review:**"] + [f"- {x}" for x in t.human_reasons]
    return "\n".join(lines)


# ---------------------------------------------------------------- human actions

def approve(task_id: str) -> int:
    t = store.load(task_id)
    if t.status not in (Status.NEEDS_HUMAN, Status.ESCALATED):
        raise SystemExit(f"agent-task: {task_id} is {t.status.value}; only needs_human or escalated tasks can be approved")
    from .spec import parse
    tracing.begin(t.id, t.title, t.mode).open_root("agent-task approve", "chain")
    return _finalize(t, parse((t.dir / "spec.md").read_text()), approved_by_human=True)


def discard(task_id: str) -> int:
    t = store.load(task_id)
    if t.status.terminal and not (t.status is Status.ERROR and Path(t.worktree).exists()):
        raise SystemExit(f"agent-task: {task_id} is already {t.status.value}")
    if t.mode == "github" and t.pr_url:
        _gh("pr", "close", t.pr_url, "--delete-branch", cwd=Path(t.repo), check=False)
    _cleanup(t, delete_branch=True)
    t.finish(Status.DISCARDED, "discarded by user")
    return _report(t)


def _report(t: Task) -> int:
    tracing.close_root(output={"status": t.status.value, "message": t.message, "rounds": len(t.rounds),
                               "human_reasons": t.human_reasons},
                       level={"error": "ERROR", "escalated": "WARNING", "needs_human": "WARNING"}.get(t.status.value),
                       **tracing.metadata(status=t.status.value, rounds=len(t.rounds), merge_commit=t.merge_commit))
    print(json.dumps({"task": t.id, "status": t.status.value, "message": t.message, "rounds": len(t.rounds),
                      "human_reasons": t.human_reasons, "merge_commit": t.merge_commit, "pr": t.pr_url,
                      "worktree": t.worktree if Path(t.worktree).exists() else None,
                      "state": str(t.dir / "task.json")}, indent=2, ensure_ascii=False))
    return EXIT[t.status]
