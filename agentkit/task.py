"""The agent-task loop: contract review -> implement -> verify -> adversarial review -> merge gate -> merge.

Exit codes of `run` / `approve`: 0 merged, 3 needs a human (verified, policy says ask),
4 escalated (the work stopped progressing, or the round_rail tunable's rounds of one spec revision without a clean review, a design stop the architect could
not answer, or a spec it could not get accepted: stop_reason contract_rejected), 1 error. Status 5 (contract rejected) is no longer produced; old records may carry it.
"""

from __future__ import annotations

import copy
import dataclasses
import difflib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import admission, agents, codepack, config, decide, decisions, deps, human, injection, modelfacts, mutation,prrecord, notify as notify_mod, events, fit, gitutil, pins, policy, queue, registry, reviewers, rexui, roadmap, runtimes, settings, store, tracing, tunables, verify, worktrees
from .spec import Spec
from .store import Status, Task

EXIT = {Status.MERGED: 0, Status.NEEDS_HUMAN: 3, Status.ESCALATED: 4, Status.CONTRACT_REJECTED: 5,
        Status.ERROR: 1, Status.DISCARDED: 0}


class GateFailure(RuntimeError):
    """A precondition for merging no longer holds (e.g. rebase conflict, verify fails after rebase)."""


class RebaseConflict(GateFailure):
    """The base moved and the work no longer applies cleanly: the implementer resolves it in a resumed task."""


def successors(tasks: list[Task]) -> dict[str, str]:
    """Superseded task id -> id of the most recently created task naming it in `resumed_from`."""
    out: dict[str, str] = {}
    for t in sorted(tasks, key=lambda t: t.created):
        if t.resumed_from and t.resumed_from != t.id:
            out[t.resumed_from] = t.id
    return out


# ---------------------------------------------------------------- helpers

def _say(msg: str) -> None:
    print(f"[agent-task] {msg}", flush=True)


def _step(t: Task, kind: str, msg: str, **detail) -> None:
    """A pipeline step starts (contract, implement, verify, review, merge, ci): recorded for the live views."""
    events.append(t.id, "step", kind=kind, **detail)
    rexui.status(t, "working", msg)
    _say(msg)


def _gh(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    p = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise GateFailure(f"gh {' '.join(args[:2])} failed: {p.stderr.strip()[:500]}")
    return p


def detect_mode(repo: Path) -> str:
    """The person's choice (merge_mode, agentkit/settings.py), else remote when the repository is on GitHub and
    gh is signed in."""
    chosen = settings.get("merge_mode", repo)
    if chosen in ("local", "remote"):
        return chosen
    url = gitutil.remote_url(repo) or ""
    if "github.com" in url and shutil.which("gh"):
        if subprocess.run(["gh", "auth", "status"], capture_output=True).returncode == 0:
            return "remote"
    return "local"


def _next_prompt(base_prompt: str, instruction: str, can_resume: bool) -> str:
    """Runtimes that cannot resume a session get the round-1 prompt ahead of each follow-up instruction."""
    return instruction if can_resume else f"{base_prompt}\n\n{instruction}"


def _feedback_from_review(review: dict) -> str:
    lines = ["An independent reviewer requested changes. Fix every blocking finding, keep the scope, re-run "
             "verification, and report what you changed for each finding.", ""]
    for i, f in enumerate(review["findings"], 1):
        lines.append(f"{i}. [{f['severity']}/{f['category']}{'/' + f['reviewer'] if 'reviewer' in f else ''}] {f['summary']}\n   evidence: {f['evidence']}")
    return "\n".join(lines)


def _squash_message(t: Task, spec: Spec) -> str:
    last = t.rounds[-1] if t.rounds else {}
    who = ", ".join((last.get("review") or {}).get("reviewers", [t.team.get("reviewer", "?")]))
    head = "".join(line + "\n" for line in prrecord.head_lines(t))
    return (f"{spec.title}\n\n" + (head + "\n" if head else "") + f"Implemented by {t.implementer}, adversarially reviewed by {who} "
            f"({len(t.rounds)} round(s)), verified with {last.get('verify_label', '?')}.\n\n"
            f"Agent-Task: {t.id}\n{settings.get('extra_trailer', Path(t.repo))}").rstrip()


RESTING = "out of service (resting or unavailable in this task)"


def _task_repo(t: Task) -> Path | None:
    return Path(t.repo) if isinstance(t.repo, (str, os.PathLike)) and t.repo else None


def _unavailable_reasons(t: Task) -> list[str]:
    """A configured reviewer that could not review the final round: merged must mean all of them approved,
    except a resting one when a reviewer of another family than the implementer's reviewed (D-0061), or, while
    self-review is allowed (D-0063), when two independent sessions reviewed (D-0064 item 2)."""
    last = (t.rounds[-1].get("review") or {}) if t.rounds else {}
    models = registry.load(_task_repo(t))
    impl = models.get(t.team.get("implementer", ""))
    other_family = impl is not None and any(
        n in models and models[n].family != impl.family for n in last.get("reviewers", []))
    other_family = other_family or (len(last.get("reviewers", [])) >= 2 and registry.self_review_allowed())
    return [f"configured reviewer {name} could not review: {why}" for name, why in last.get("unavailable", {}).items()
            if not (why == RESTING and other_family)]


def _base_policy_text(repo: Path, sha: str) -> str | None:
    p = subprocess.run(["git", "-C", str(repo), "show", f"{sha}:{policy.POLICY_FILE}"], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else None


def _cleanup(t: Task, delete_branch: bool) -> None:
    worktrees.remove(Path(t.repo), t.worktree, t.workmux, t.branch, delete_branch)


# ---------------------------------------------------------------- loop

def _carry(t: Task, wt: Path, old: Task) -> list[str]:
    """Apply a stopped task's work onto this task's base. Files that conflict keep conflict markers (committed,
    for the implementer to resolve); returns their paths."""
    repo = Path(old.repo)
    diff = subprocess.run(["git", "-C", str(repo), "diff", "--binary", old.base_sha, old.branch],
                          capture_output=True, text=True, check=True).stdout
    if not diff.strip():
        return []
    p = subprocess.run(["git", "-C", str(wt), "apply", "--3way", "--whitespace=nowarn"], input=diff,
                       capture_output=True, text=True)
    conflicts = gitutil.git(wt, "diff", "--name-only", "--diff-filter=U").splitlines()
    if p.returncode != 0 and not conflicts:
        raise GateFailure(f"could not carry the work of {old.id} onto {t.base}: {p.stderr.strip()[:300]}")
    gitutil.commit_all(wt, f"agent-task {t.id}: carry the work of {old.id}"
                       + (f" (conflicts: {', '.join(conflicts)})" if conflicts else ""))
    events.append(t.id, "carried", source=old.id, conflicts=conflicts)
    return conflicts


def _carried_review(t: Task, wt: Path, old: Task, spec: Spec, conflicts: list[str]) -> dict | None:
    """The narrowed review a resumed task keeps (roadmap process/S9): the earlier task's open blocking
    findings, when the spec and the base are unchanged and the carried code is exactly what was reviewed.
    Otherwise None: an amended spec, a moved base or later unreviewed work starts a fresh review."""
    reviewed = [r for r in _current_rounds(old) if r.get("review")]
    if reviewed:
        findings, head = decide.open_blocking(reviewed[-1]), reviewed[-1].get("head")
    elif old.context.get("carried_review"):  # along a resume chain: the predecessor's own carried review
        findings, head = old.context["carried_review"]["findings"], old.context["carried_review"]["head"]
    else:
        return None
    if conflicts or old.base_sha != t.base_sha or not _same_spec(old, spec):
        return None
    tip = subprocess.run(["git", "-C", old.repo, "rev-parse", "-q", "--verify", f"{old.branch}^{{commit}}"],
                         capture_output=True, text=True).stdout.strip()
    if not findings or tip != head:
        return None
    return {"from": old.id, "head": gitutil.rev(wt, "HEAD"), "findings": findings}


def _current_rounds(t: Task) -> list[dict]:
    """The rounds of the task's current spec revision: verdicts on an earlier revision judged another text."""
    revision = t.context.get("revision", 1)
    return [r for r in t.rounds if r.get("revision", 1) == revision]


def _same_spec(old: Task, spec: Spec) -> bool:
    f = old.dir / "spec.md"
    return f.is_file() and f.read_text() == spec.raw


def _carried_intent(t: Task, old: Task, spec: Spec) -> dict | None:
    """A `proceed` intent verdict a resumed task keeps: same spec, judged against the same context (the
    decisions' text and the step's purpose, by digest)."""
    intent = next((r["intent"] for r in _current_rounds(old) if r.get("intent")), None) or old.context.get("carried_intent")
    if (not intent or intent["verdict"] != "proceed" or not _same_spec(old, spec)
            or old.context.get("digest") != t.context.get("digest")):
        return None
    return {**intent, "from": intent.get("from", old.id)}


def _context(repo: Path, sha: str, spec: Spec) -> tuple[str, dict]:
    """The roadmap step and the person's decisions, as of the base commit, for every role (docs/decisions,
    docs/roadmaps). Returns the prompt text and what was given (kept on the task: the internal PR record)."""
    text, info = "", {}
    try:
        if spec.roadmap:
            name, step_id = roadmap.split_ref(spec.roadmap)
            r = roadmap.load_at(repo, sha, name)
            s = r.step(step_id)
            text += roadmap.prompt_section(r, step_id)
            info.update(roadmap=spec.roadmap, goal=r.goal, step=f"{s.id}: {s.title}", purpose=s.purpose)
        chosen = decisions.select(decisions.load_at(repo, sha), spec.areas)
        text += decisions.prompt_section(chosen)
    except (roadmap.RoadmapError, decisions.LedgerError) as e:
        raise GateFailure(f"the roadmap or decision ledger at {sha[:8]} cannot be used: {e}") from e
    info["decisions"] = list(decisions.ids(chosen))
    info["open_questions"] = [d.id for d in chosen if d.status == "open"]
    info["spec_goal"] = prrecord.spec_goal(spec.raw)
    info["digest"] = hashlib.sha256(text.encode()).hexdigest()[:16]
    return text, info


def _brief(repo: Path, sha: str) -> str | None:
    """The project brief as of the base commit (never the worktree's copy, which the implementer can edit)."""
    p = subprocess.run(["git", "-C", str(repo), "show", f"{sha}:{agents.BRIEF_FILE}"], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else None


class Interrupted(BaseException):
    """SIGTERM / SIGHUP during a run (e.g. an outer `timeout`): stop cleanly and keep the work."""


def _on_signal(signum, _frame):
    raise Interrupted(signal.Signals(signum).name)


def _save_patch(t: Task) -> None:
    wt = Path(t.worktree)
    if not wt.is_dir():
        return
    try:
        text = gitutil.patch(wt, t.base_sha)
    except gitutil.GitError:
        return
    if text:
        f = t.dir / "final.patch"
        f.write_text(text + "\n")
        t.final_patch = str(f)


def fresh_tokens(usage: dict | None) -> int:
    """Input + output tokens of one call; cache reads are excluded (cheap, and they grow with every turn)."""
    u = (usage or {}).get("usage") or {}
    return int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)


def _stop(t: Task, reason: str, status: Status, message: str) -> int:
    """Every non-merge ending goes through here: typed reason, work saved as a patch, event recorded."""
    _save_patch(t)
    t.stop_reason = reason
    if status.terminal:
        t.finish(status, message)
    else:
        t.status, t.message = status, message
        t.save()
    events.append(t.id, "stopped", reason=reason, status=status.value, message=message, final_patch=t.final_patch)
    return _report(t)


HOLD_ENV = "AGENTKIT_HOLD"  # "1": an approved task stops as a held candidate instead of merging (ageha compete)


# Redesign budgets (roadmap process/S8): a redesign is a further task on a step after one that implemented and
# did not merge. When a step or a roadmap has used its budget, chief must decide explicitly (cut scope, or ask
# the person) and say so with --over-budget; review and redesign cannot loop forever. The budgets are the
# step_redesigns and roadmap_redesigns tunables.
# Stops that mean the design was wrong. Infrastructure stops (timeout, interrupted, agent_error, a rebase
# conflict, a gate failure) are not redesigns. A task superseded by a resume keeps its stop_reason, so it counts.
DESIGN_STOPS = frozenset({"intent", "consult", "spec_conflict", "not_fixed", "no_progress", "max_rounds"})


def _repo_key(path: str) -> str:
    """One repository, whichever of its worktrees a task was started from."""
    p = subprocess.run(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                       capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else path


def _cached(keys: dict, repo: str) -> str:
    if repo not in keys:
        keys[repo] = _repo_key(repo)
    return keys[repo]


def redesign_budget(repo: Path, ref: str) -> str:
    """Why a new task on roadmap step `ref` is over budget ("" when it is within)."""
    name, _ = ref.split("/", 1)
    key, keys = _repo_key(str(repo)), {}
    tasks = store.all_tasks()
    by_id = {t.id: t for t in tasks}
    continued = set()  # tasks whose work a merged task carries on: not failed redesigns
    for t in tasks:
        if t.status is Status.MERGED:
            prev = t.resumed_from
            while prev in by_id and prev not in continued and prev != t.id:
                continued.add(prev)
                prev = by_id[prev].resumed_from
    failed = [t for t in tasks if t.rounds and t.stop_reason in DESIGN_STOPS
              and t.status is not Status.MERGED and t.id not in continued
              and str(t.context.get("roadmap", "")).split("/", 1)[0] == name
              and _cached(keys, t.repo) == key]
    on_step = sum(1 for t in failed if t.context.get("roadmap") == ref)
    step_budget, roadmap_budget = tunables.value("step_redesigns"), tunables.value("roadmap_redesigns")
    if on_step > step_budget:
        return f"step {ref} has had {on_step} tasks that implemented and did not merge (budget: {step_budget} redesign)"
    if on_step and len(failed) > roadmap_budget:
        return f"roadmap {name} has had {len(failed)} redesigns (budget: {roadmap_budget})"
    return ""


def check_budget(repo: Path, spec: Spec, resume_from: Task | None, over_budget: str) -> str:
    """Refuse (SystemExit, before any side effect) a task whose step has spent its redesign budget, unless chief
    gives a reason; returns what was spent, for the record. Continuing work that stopped for a reason other than
    its design (a rebase conflict, a timeout) is not a redesign. A resume is held to the predecessor's step too,
    so dropping `roadmap:` from an amended spec does not escape the budget."""
    if (resume_from is not None and resume_from.stop_reason not in DESIGN_STOPS
            and spec.roadmap == resume_from.context.get("roadmap", "")):
        return ""
    refs = {spec.roadmap, str((resume_from.context if resume_from else {}).get("roadmap", ""))} - {""}
    spent = "; ".join(filter(None, (redesign_budget(repo, r) for r in sorted(refs))))
    if spent and not over_budget.strip():
        raise SystemExit(f"agent-task: redesign budget spent: {spent}. Cut the scope explicitly or ask the person; "
                         "to go on anyway, run again with --over-budget \"REASON\" (recorded)")
    return spent


def check_size(spec: Spec, over_budget: str) -> list[str]:
    """Refuse (SystemExit) a spec too big or with more than one stage for one task (spec.size_problems; roadmap
    team/S5), unless chief gives a reason; returns the problems, for the record. The refusal is recorded as a
    `spec_refused` fact under the task id `chief` and has no other side effect."""
    from . import spec as specmod
    problems = specmod.size_problems(spec)
    if problems and not over_budget.strip():
        events.append("chief", "spec_refused", title=spec.title, problems=problems,
                      kinds=specmod.size_kinds(problems))
        raise SystemExit(f"agent-task: spec too big for one task: {'; '.join(problems)}. Split the spec into smaller "
                         "tasks; to go on anyway, run again with --over-budget \"REASON\" (recorded)")
    return problems


# Model failures that are about the model being out of service, not about the task: the role moves to another
# eligible model inside the task (roadmap lifecycle/S5).
TRANSIENT = ("unavailable", "rate_limited")
ROLE_FIELDS = ("implementer", "contract", "reviewer", "architect")
# a cast's role field -> the role name fit.team takes pins by (fit.TEAM_ROLES)
PIN_KEY = {"implementer": "implement", "contract": "contract", "reviewer": "review", "architect": "architect"}


def _resting_file() -> Path:
    return store.ROOT / "resting.json"


def resting(now: float | None = None) -> dict[str, float]:
    """Models out of service until a time (a usage or rate limit): name -> epoch seconds."""
    now = now or time.time()
    try:
        d = json.loads(_resting_file().read_text())
    except (OSError, ValueError):
        return {}
    return {k: float(v) for k, v in d.items() if isinstance(v, (int, float)) and v > now}


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def _back_at(message: str, now: float) -> float:
    """When a limit message says the model is back ("try again at 2:12 PM", local time; "resets in 2h28m51s"),
    else now + the rest_s tunable."""
    d = re.search(r"resets? in\s+(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?", message, re.IGNORECASE)
    if d and any(d.groups()):
        h, mi, s = (int(g or 0) for g in d.groups())
        return now + h * 3600 + mi * 60 + s
    m = re.search(
        r"try again at ([A-Z][a-z]{2}) (\d{1,2})(?:st|nd|rd|th)?, (\d{4}) (\d{1,2}):(\d{2})\s*([AP]M)?",
        message,
        re.IGNORECASE,
    )
    if m and m.group(1).lower() in _MONTHS:  # "try again at Dec 19th, 2026 5:41 AM": that date, local time
        h, ampm = int(m.group(4)), (m.group(6) or "").upper()
        h = h % 12 + (12 if ampm == "PM" else 0) if ampm else h
        mon = _MONTHS.index(m.group(1).lower()) + 1
        return time.mktime((int(m.group(3)), mon, int(m.group(2)), h, int(m.group(5)), 0, 0, 0, -1))
    m = re.search(r"try again at (\d{1,2}):(\d{2})\s*([AP]M)?", message, re.IGNORECASE)
    if not m:
        return now + tunables.value("rest_s")
    h, mi, ampm = int(m.group(1)), int(m.group(2)), (m.group(3) or "").upper()
    h = h % 12 + (12 if ampm == "PM" else 0) if ampm else h
    t = time.localtime(now)
    at = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, h, mi, 0, 0, 0, -1))
    if (h, mi) == (t.tm_hour, t.tm_min):  # the CLI prints the minute: this reset is the one passing now
        return at
    return at + 86400 if at <= now else at


def rest(name: str, message: str, now: float | None = None) -> float:
    """Record that a model is out of service until it is back; returns that time."""
    now = now or time.time()
    until = _back_at(message, now)
    d = resting(now)
    d[name] = max(until, d.get(name, 0.0))
    f = _resting_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f"{f.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d))
    tmp.replace(f)
    return until


# The pins the last cast set aside (team/S3), one line each: "<role> pinned to <name>: substituted by <name>
# (<reason>)". Set by every `_available_cast` and `_queued_cast` call; read only straight after the call.
last_substitutions: list[str] = []

# Pins that may be set aside, tried in this order, when the pins break independence: the implement and contract
# pins are never dropped.
_DROPPABLE = (("review",), ("architect",), ("review", "architect"))


def _available_cast(exclude: set[str] = frozenset(), pins: dict[str, str] | None = None,
                    repo: Path | None = None) -> fit.Team:
    """The cast from the models in service: resting ones and `exclude` are left out, and so are role pins that
    name them (the role is then derived from traits among the rest). `pins` add to the configured ones.
    When the pins break independence (fit.NoModel), the review pin, then the architect pin, then both are set
    aside and the role is cast as a temporary substitute (`last_substitutions`); when none builds, the
    original NoModel is raised."""
    global last_substitutions
    last_substitutions = []
    out = set(exclude) | set(resting())
    models = {k: m for k, m in registry.load(repo).items() if k not in out}
    roles = {r: n for r, n in {**(registry.roles(repo) or {}), **(pins or {})}.items() if n not in out}
    self_review = registry.self_review_allowed()
    fit._resolve_pins(models, roles)  # a pin to no such model is a mistake to stop on, never substituted
    try:
        return fit.team(models, roles, self_review=self_review)
    except fit.NoModel as first:
        after_review = first  # the raise left once the review pin is set aside
        for drop in _DROPPABLE:
            if not any(r in roles for r in drop):
                continue
            try:
                cast = fit.team(models, {r: n for r, n in roles.items() if r not in drop}, self_review=self_review)
            except fit.NoModel as e:
                if drop == ("review",):
                    after_review = e
                continue
            # each line carries the reason of the raise that set its pin aside: the first one for the review
            # pin, and for the architect pin set aside with it, the one left once the review pin was gone
            reason = {"review": first, "architect": after_review if "review" in drop else first}
            field = {pin: f for f, pin in PIN_KEY.items()}
            last_substitutions = [f"{r} pinned to {roles[r]}: substituted by {_name(getattr(cast, field[r]))} "
                                  f"({reason[r]})" for r in drop
                                  if r in roles and _name(getattr(cast, field[r])) != roles[r]]
            return cast
        raise first


def _cast_names(cast: fit.Team) -> dict[str, str | None]:
    """role field -> model name (None for an empty role): the form of a task's team and a queue entry's cast."""
    return {f: _name(getattr(cast, f)) for f in ROLE_FIELDS}


def _below_prior(cast: fit.Team) -> list[str]:
    """The roles (PIN_KEY order) whose cast model scores below the role's needs on some trait. Unpinned roles of a
    fit.team cast are chosen among models meeting the needs, so such a role can only be there by a pin (D-0057)."""
    return [role for f, role in PIN_KEY.items() if (m := getattr(cast, f)) is not None
            and any(getattr(m, k) < v for k, v in fit.NEEDS[role].items())]


def _queued_cast(entry: str, repo: Path | None = None) -> fit.Team:
    """The cast a queued entry was admitted with (queue.fill), taken as pins. When it cannot be had any more (a
    reserved model went to rest), the entry fails with `cast_changed` before any task record is written."""
    try:
        reserved = queue.reserved_cast(entry)
    except queue.QueueError as e:
        raise SystemExit(f"agent-task: queue entry {entry}: {e}") from None
    try:
        cast = _available_cast(pins={PIN_KEY[f]: n for f, n in reserved.items() if n}, repo=repo)
    except fit.NoModel:
        cast = None
    if cast is None or _cast_names(cast) != reserved:
        queue.fail(entry, "cast_changed")
        raise SystemExit(f"agent-task: queue entry {entry}: cast_changed (a model it was admitted with is out of "
                         "service)")
    # the reserved cast is passed as pins, so it substitutes nothing itself: what it set aside at admission
    # (queue._reserve takes `_available_cast(repo=...)`) is read against the configured pins
    global last_substitutions
    out = resting()
    configured = registry.roles(repo) or {}
    last_substitutions = [f"{pin} pinned to {configured[pin]}: substituted by {_name(getattr(cast, f))} "
                          "(reserved in the queue)" for f, pin in PIN_KEY.items()
                          if pin in ("review", "architect") and configured.get(pin)
                          and configured[pin] not in out and configured[pin] != _name(getattr(cast, f))]
    return cast


def _out_of_service(t: Task) -> set[str]:
    return set(t.context.get("unavailable", [])) | set(resting())


def _recast(t: Task, cast: fit.Team, role: str, err: "agents.AgentError") -> bool:
    """A role's model is out of service (TRANSIENT): move every role it holds to the cast from the models still
    in service, in place, and say so. False when the error is about the task, or no cast is left."""
    if err.kind not in TRANSIENT:
        return False
    failed = getattr(cast, role)
    if failed is None:
        return False
    out = t.context.setdefault("unavailable", [])
    if failed.name not in out:
        out.append(failed.name)
    until = rest(failed.name, str(err)) if err.kind == "rate_limited" else None
    repo = _task_repo(t)
    try:
        # An endpoint's room is read and the new team published in one holding of the queue lock (shared with
        # queue.fill's admission): models on endpoints other tasks hold to capacity are left out (D-0033).
        with queue.lock():
            gone = set(out) | queue.busy_models(t.id)
            # The whole cast is taken anew, never spliced: fit.team keeps its roles independent of each other (the
            # reviewer outside the implementer's family, the architect never the contract reviewer). A model that
            # has amended this task's spec never becomes the contract reviewer that judges the amendment, unless
            # self-review is allowed (registry.self_review_allowed, D-0064): then each call is a fresh context.
            new = _available_cast(gone, repo=repo)
            authors = set(t.context.get("amended_by", []))
            if new.contract.name in authors and not registry.self_review_allowed():
                judge = _available_cast(gone | authors, repo=repo).contract
                new = _available_cast(gone, {"contract": judge.name}, repo=repo)
            if getattr(new, role) is None:
                raise fit.NoModel(f"no model in service can take the {role} role")
            changed = {f: (getattr(new, f).name if getattr(new, f) else None) for f in ROLE_FIELDS
                       if _name(getattr(new, f)) != _name(getattr(cast, f))}
            for f in ROLE_FIELDS:
                setattr(cast, f, getattr(new, f))
            if "implementer" in changed:
                t.implementer = cast.implementer.name
                t.implementer_session = None  # a session of another model cannot be resumed
            t.team = _cast_names(cast)
            t.save()
    except fit.NoModel as e:
        events.append(t.id, "model_unavailable", role=role, model=failed.name, kind=err.kind, replaced=False,
                      reason=str(e))
        return False
    events.append(t.id, "model_unavailable", role=role, model=failed.name, kind=err.kind, replaced=True,
                  cast=changed, until=until)
    _say(f"{failed.name} is out of service ({err.kind}): {', '.join(f'{k} -> {v}' for k, v in changed.items())}")
    return True


def _resumable(t: Task, cast: fit.Team) -> bool:
    """Whether the implementer continues its own session (a short prompt) or needs the whole brief: read from
    the cast as it is now, since a model re-cast mid-task (lifecycle/S5) has no session of its own yet."""
    return cast.implementer.runtime in runtimes.RESUMES and bool(t.implementer_session)


def _name(m) -> str | None:
    return m.name if m else None


def _call(t: Task, cast: fit.Team, role: str, fn):
    """fn(model) for the model holding `role`; when that model is out of service, again with the re-cast role."""
    while True:
        try:
            return fn(getattr(cast, role))
        except agents.AgentError as e:
            if not _recast(t, cast, role, e):
                raise


def _graph_call(task: Task, repo: Path, start: str, scratch: Path, models: dict[str, registry.Model],
                cast: fit.Team, resume_from: Task | None, continue_: bool = False) -> int | None:
    """The graph run with the signal handling `run` and `continue_task` share (pipeline-graph/S3): SIGTERM and
    SIGHUP stop the task as interrupted, an agent or gate error as a typed stop. Returns the run's exit code,
    or None when a continued run had nothing to continue (its checkpoint is empty or from an earlier graph)."""
    from . import graph
    rt = None
    previous = {s: signal.signal(s, _on_signal) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        rt = graph.Runtime(task=task, repo=repo, start=start, scratch=scratch, models=models, cast=cast,
                           resume_from=resume_from)
        db = task.dir / "graph.sqlite"
        out = graph.run_task(rt, db, continue_=True) if continue_ else graph.run_task(rt, db)
    except Interrupted as e:
        return _stop(rt.task if rt else task, "interrupted", Status.ERROR, f"interrupted by {e}; work saved, worktree kept")
    except agents.AgentError as e:
        return _stop(rt.task if rt else task, e.kind, Status.ERROR, f"AgentError: {e}")
    except (gitutil.GitError, GateFailure, OSError, config.ConfigError, sqlite3.Error) as e:
        return _stop(rt.task if rt else task, "gate_failure" if isinstance(e, GateFailure) else "error", Status.ERROR,
                     f"{type(e).__name__}: {e}")
    finally:
        for s, h in previous.items():
            signal.signal(s, h)
    if out.get("resume_task_id"):  # a rebase conflict during the merge gate: the new task takes over
        return resume(out["resume_task_id"], None)
    if out["exit_code"] is None:
        return None
    return int(out["exit_code"])


def run(repo_dir: Path, spec: Spec, base: str | None, mode: str | None, resume_from: Task | None = None,
        over_budget: str = "") -> int:
    """resume_from: a stopped task whose work continues here, carried onto the base as it is now.
    over_budget: chief's stated reason to run a step whose redesign budget is spent."""
    entry = os.environ.pop(queue.ENTRY_ENV, None)  # a queued entry's run (queue.launch); never inherited further
    repo = gitutil.toplevel(repo_dir)
    spent = check_budget(repo, spec, resume_from, over_budget)
    # a resume that keeps its task's spec continues that work: only a new spec is checked for its size
    size = check_size(spec, over_budget) if resume_from is None or not _same_spec(resume_from, spec) else []
    models = registry.load(repo)
    cast = _queued_cast(entry, repo=repo) if entry else _available_cast(repo=repo)
    substituted = list(last_substitutions)  # read now: any later cast (queue.busy_models) overwrites it
    base = base or (resume_from.base if resume_from else None) or gitutil.current_branch(repo)
    if not base:
        raise SystemExit("agent-task: repository is on a detached HEAD; pass --base")
    mode = mode or (resume_from.mode if resume_from else None) or detect_mode(repo)
    if mode == "remote" and resume_from:
        gitutil.git(repo, "fetch", "-q", "origin", base)
        base_sha = gitutil.rev(repo, "FETCH_HEAD")
    else:
        base_sha = gitutil.rev(repo, base)
    t = Task(id=store.new_id(spec.title), repo=str(repo), base=base, base_sha=base_sha, mode=mode, title=spec.title)
    t.branch, t.worktree = f"agent/{t.id}", str(store.ROOT / "worktrees" / t.id)  # replaced once created
    t.pid = os.getpid()
    t.dir.mkdir(parents=True, exist_ok=True)
    (t.dir / "spec.md").write_text(spec.raw)
    scratch = t.dir / "scratch"
    scratch.mkdir(exist_ok=True)
    if resume_from:
        t.resumed_from = resume_from.id
    t.team = _cast_names(cast)  # a running task holds its cast's endpoints from its first record (queue.fill)
    t.save()
    if entry:
        try:
            queue.attach(entry, t.id)
        except Exception as e:  # the task runs whatever the queue's record says
            print(f"[agent-task] could not attach task {t.id} to queue entry {entry}: {e}", file=sys.stderr)
    start = base_sha
    events.append(t.id, "task_started", title=spec.title, repo=str(repo), base=base, base_sha=base_sha, mode=mode,
                  spec_digest=pins.digest(spec.raw), pid=t.pid, resumed_from=t.resumed_from, start=start,
                  cast=t.team, below_prior=_below_prior(cast))
    if substituted:  # a pinned role taken by a temporary substitute (team/S3)
        events.append(t.id, "substituted", roles=substituted)
        for line in substituted:
            _say(line)
    if spent or size:
        events.append(t.id, "budget_override", spent="; ".join(filter(None, [spent, *size])),
                      reason=over_budget.strip())
    _say(f"task {t.id} ({mode}) on {base}@{base_sha[:8]}; state: {t.dir}")
    tracing.begin(t.id, spec.title, mode).open_root("agent-task run", "agent", input=spec.visible,
                                                   **tracing.metadata(repo=str(repo), base=base))
    return _graph_call(t, repo, start, scratch, models, cast, resume_from)


def _prepare_phase(t: Task, spec: Spec, repo: Path, start: str, scratch: Path, cast: fit.Team,
                   resume_from: Task | None = None) -> tuple[int | None, str | None, str, list[str], int | None]:
    """Graph `prepare` node: worktree, context, cast, carried work, contract review.
    Returns (budget, brief, context, conflicts, contract_rejected_exit_code)."""
    if t.worktree and Path(t.worktree).is_dir():
        # a prepare continued after the process died (pipeline-graph/S3): the worktree is already on its
        # branch; creating it again would fail on a branch that exists
        pass
    else:
        made = worktrees.create(repo, t.branch, t.id, start, store.ROOT / "worktrees" / t.id)
        t.worktree, t.workmux = made.path, made.handle
        t.save()
    wt = Path(t.worktree)
    rexui.open_task(t)
    budget = config.get("task_token_budget")  # read before any model runs: a broken settings file costs nothing
    brief = _brief(repo, t.base_sha)
    context, t.context = _context(repo, t.base_sha, spec)
    decision_ids = tuple(t.context["decisions"])
    events.append(t.id, "context_loaded", **t.context)
    t.implementer = cast.implementer.name
    t.team = {"implementer": cast.implementer.name, "contract": cast.contract.name, "reviewer": cast.reviewer.name,
              "architect": cast.architect.name if cast.architect else None}
    conflicts: list[str] = []
    if resume_from:  # the earlier task's work now lives on this branch; retire the old one
        old_wt = Path(resume_from.worktree) if resume_from.worktree else None
        if old_wt and old_wt.is_dir():  # work left uncommitted after it stopped is part of what carries over
            gitutil.commit_all(old_wt, f"agent-task {resume_from.id}: work left in the worktree")
        conflicts = _carry(t, wt, resume_from)
        carried = _carried_review(t, wt, resume_from, spec, conflicts)
        if carried:
            t.context["carried_review"] = carried
        intent = _carried_intent(t, resume_from, spec)
        if intent:
            t.context["carried_intent"] = intent
        t.save()
        # The old branch stays (D-0045: work is never lost): a conflict the carry could not express, such as a
        # binary file, keeps the base's side here, and the old branch still holds the other.
        _save_patch(resume_from)
        _cleanup(resume_from, delete_branch=False)
        resume_from.finish(Status.DISCARDED, f"superseded by {t.id} (work continued there; branch "
                                             f"{resume_from.branch} kept)")
        _write_record(resume_from)
        events.append(resume_from.id, "discarded", superseded_by=t.id, reason=f"resumed as {t.id}")

    spec, stop_info = _contract(t, spec, wt, scratch, cast, brief, context, decision_ids)
    if stop_info is not None:
        reason, status, message = stop_info
        return budget, brief, context, conflicts, _stop(t, reason, status, message)
    return budget, brief, context, conflicts, None


def _stop_result(t: Task, reason: str, status: Status, message: str) -> dict:
    t.save()
    return {"outcome": "stop", "stop_reason": reason, "stop_status": status.value, "stop_message": message}


@dataclass
class RoundState:
    """The state shared between the parts of a round (pipeline-graph/S2): the `_rounds_phase` parameters,
    the first prompt, and the per-round values one part passes on to the next."""
    t: Task
    spec: Spec
    repo: Path
    scratch: Path
    models: dict[str, registry.Model]
    cast: fit.Team
    resume_from: Task | None
    budget: int | None
    brief: str | None
    context: str
    conflicts: list[str]
    wt: Path
    decision_ids: tuple[str, ...]
    base_prompt: str
    prompt: str
    n: int
    rnd: dict | None = None
    rev_rounds: list[dict] | None = None
    v: verify.Result | None = None
    d: decide.Decision | None = None
    review: dict | None = None


def round_values(s: RoundState) -> dict:
    """The round's values as plain JSON data for the graph checkpoint (pipeline-graph/S3): what a later node
    needs to rebuild the round after a crash. `rev_rounds` is kept as positions in `s.t.rounds` (records matched
    by identity), `task_context` is the Task's context a node may have changed without saving the Task."""
    rev_rounds = (None if s.rev_rounds is None
                  else [i for i, r in enumerate(s.t.rounds) if any(r is x for x in s.rev_rounds)])
    return copy.deepcopy({
        "n": s.n, "prompt": s.prompt, "base_prompt": s.base_prompt, "brief": s.brief, "context": s.context,
        "budget": s.budget, "conflicts": list(s.conflicts), "decision_ids": list(s.decision_ids),
        "review": s.review, "v": dataclasses.asdict(s.v) if s.v is not None else None,
        "d": dataclasses.asdict(s.d) if s.d is not None else None, "rnd": s.rnd, "rev_rounds": rev_rounds,
        "task_context": s.t.context,
    })


def round_from_values(t: Task, spec: Spec, repo: Path, scratch: Path, models: dict[str, registry.Model],
                      cast: fit.Team, resume_from: Task | None, values: dict) -> RoundState:
    """Rebuild a round from `round_values` (pipeline-graph/S3). `t` is the run's Task as saved; its last round
    record is the checkpoint's round, replaced by the checkpoint's copy (which has the fields a node set without
    saving), so the rebuilt `rnd` is `t.rounds[-1]` as in a live run. `t.rounds` is only appended to, so the
    saved positions of `rev_rounds` are stable."""
    values = copy.deepcopy(values)
    t.context = values["task_context"]
    rnd = None
    if values["rnd"] is not None:
        t.rounds[-1] = values["rnd"]
        rnd = t.rounds[-1]
    rev_rounds = None if values["rev_rounds"] is None else [t.rounds[i] for i in values["rev_rounds"]]
    return RoundState(t=t, spec=spec, repo=repo, scratch=scratch, models=models, cast=cast, resume_from=resume_from,
                      budget=values["budget"], brief=values["brief"], context=values["context"],
                      conflicts=values["conflicts"], wt=Path(t.worktree), decision_ids=tuple(values["decision_ids"]),
                      base_prompt=values["base_prompt"], prompt=values["prompt"], n=values["n"], rnd=rnd,
                      rev_rounds=rev_rounds, v=verify.Result(**values["v"]) if values["v"] is not None else None,
                      d=decide.Decision(**values["d"]) if values["d"] is not None else None, review=values["review"])


@dataclass
class RoundEnd:
    """How a round ends (pipeline-graph/S2). `result` set: the dict `_rounds_phase` returns (stop, merge or
    hold). `result` None: the round goes on to the next one; the next `prompt` is already in the state."""
    result: dict | None


_CODE_HEADER = ("\n\nCODE THE SPEC NAMES (as in your worktree when this task started; read more only if you need "
                "it):\n")


def _pack_limit(model: registry.Model) -> int:
    """Characters of packed source for this implementer: a share of the context window learned for it (a window a
    server reported on overflow, else what its CLI stated), never below codepack_min_chars nor above
    codepack_chars; codepack_chars when nothing is learned (models/S4)."""
    cap = tunables.value("codepack_chars")
    try:
        s = modelfacts.summary(modelfacts.scope(model))
    except (OSError, ValueError):
        return cap
    w = s.error_n_ctx or s.stated_context_window
    if not isinstance(w, int) or w <= 0:
        return cap
    return min(cap, max(tunables.value("codepack_min_chars"), int(w * 4 * tunables.value("codepack_window_share"))))


def _traced_prompt(state: RoundState) -> str:
    """The prompt as the trace records it: the packed repository source stays local (D-0044), only its size is
    noted."""
    head = state.base_prompt + _CODE_HEADER
    if not state.prompt.startswith(head):
        return state.prompt
    return head + f"[{len(state.prompt) - len(head)} characters of repository source, not traced]"


def _round_start(t: Task, spec: Spec, repo: Path, scratch: Path, models: dict[str, registry.Model],
                 cast: fit.Team, resume_from: Task | None, budget: int | None, brief: str | None,
                 context: str, conflicts: list[str]) -> RoundState:
    """The round loop's pre-loop setup (pipeline-graph/S2): the first prompt and the round counter."""
    wt = Path(t.worktree)
    decision_ids = tuple(t.context["decisions"])
    base_prompt = agents.brief_section(brief) + context + spec.visible + (deps.BRIEF if deps.commands(wt) else "")
    if resume_from:
        base_prompt += ("\n\nRESUMED TASK: the repository already contains your earlier work on this spec (an earlier "
                        "run stopped: " + (resume_from.stop_reason or "stopped") + "). The spec above may have been "
                        "amended. Continue from the current state; do not start over.")
        if conflicts:
            base_prompt += ("\nThe base branch moved since then. Your earlier work was carried onto it, and these files "
                            "have conflict markers (<<<<<<< ======= >>>>>>>) to resolve first, keeping both the base's "
                            "changes and the spec's: " + ", ".join(conflicts))
        stopped_intent = (resume_from.rounds[-1].get("intent") or {}) if resume_from.rounds else {}
        if resume_from.stop_reason == "intent" and stopped_intent.get("reasons"):
            base_prompt += ("\nThe earlier work was stopped as not the right change for the step; redo it for the spec "
                            "above where these reasons apply:\n" + "\n".join(
                                f"- {r['kind']}: {r['detail']} ({r['evidence']})" for r in stopped_intent["reasons"]))
        open_ = decide.open_blocking(resume_from.rounds[-1]) if resume_from.rounds else []
        if open_:
            base_prompt += "\nOpen blocking findings from the earlier run:\n" + "\n".join(
                f"- {f.get('summary', '')}" for f in open_)
    if t.contract["advice"]:
        base_prompt += "\n\nReviewer advice (optional, do not widen scope):\n" + "\n".join("- " + a for a in t.contract["advice"])
    # the named code goes into the first prompt only, never into base_prompt: later rounds do not resend it.
    # Repository source is private (D-0044): it is packed only for an implementer whose data stays local.
    prompt = base_prompt
    if cast.implementer.egress is False:
        code = codepack.pack(spec.visible, wt, _pack_limit(cast.implementer))
        if code:
            prompt = base_prompt + _CODE_HEADER + code
    n = 0
    return RoundState(t=t, spec=spec, repo=repo, scratch=scratch, models=models, cast=cast,
                      resume_from=resume_from, budget=budget, brief=brief, context=context,
                      conflicts=conflicts, wt=wt, decision_ids=decision_ids,
                      base_prompt=base_prompt, prompt=prompt, n=n)


def _round_resumable(state: RoundState) -> bool:
    return _resumable(state.t, state.cast)


def _round_redesigned(state: RoundState, reason: str, issues: list[dict],
                      stop: tuple[str, str]) -> tuple[Spec | None, tuple[str, Status, str] | None]:
    """Hand a design stop to the architect (lifecycle/S2); on success the implementer continues on the new
    revision in this worktree. Without an architect (or at the rail) the task stops as `stop` says."""
    new, stop_info = _redesign(state.t, state.spec, state.wt, state.scratch, state.cast, state.brief, state.context, state.decision_ids, reason, issues, stop[1])
    if stop_info is not None:
        return None, stop_info
    if new is None:
        return None, (stop[0], Status.ESCALATED, stop[1])
    _say(f"round {state.n}: {reason} answered by the architect: the spec is now revision {state.t.context['revision']}")
    return new, None


def _round_continue_on(state: RoundState, new: Spec, reason: str) -> str:
    state.base_prompt = agents.brief_section(state.brief) + state.context + new.visible + (
        deps.BRIEF if deps.commands(state.wt) else "") + (
        "\n\nReviewer advice (optional, do not widen scope):\n" + "\n".join("- " + a for a in state.t.contract["advice"])
        if state.t.contract["advice"] else "")
    note = (f"THE SPEC WAS AMENDED (revision {state.t.context['revision']}) to answer the {reason} stop. The repository "
            "holds your work so far: continue from it under the amended spec, which replaces the earlier one.")
    return f"{state.base_prompt}\n\n{note}" if not _round_resumable(state) else f"{note}\n\nAMENDED SPEC:\n{new.visible}"


MENTOR_NO_RECORD = "(no record of the call's tool use)"
MENTOR_WITHHELD = "(withheld: the mentor's data leaves this machine)"


def _mentor_for(cast: fit.Team, implementer: registry.Model) -> registry.Model | None:
    """The architect mentors an implementer that runs past the mentor time, when it is another model, its
    runtime enforces read-only access (runtimes.READ_ONLY) and its data goes to no new vendor (D-0051): it is
    local, or it is the task's primary reviewer, which receives the diff anyway. Else there is no mentor. While
    self-review is allowed (registry.self_review_allowed, D-0063) the same model mentors, in a fresh context."""
    m = getattr(cast, "architect", None)  # a cast without the field (tests' stand-ins) has no architect
    if (m is None or (fit._same_model(m, implementer) and not registry.self_review_allowed())
            or m.runtime not in runtimes.READ_ONLY):
        return None
    if m.egress is not False and m.name != cast.reviewer.name:
        return None
    return m


def _tool_uses(event) -> list[str]:
    """The `name` and `input` of each tool_use item of a claude-code event (runtimes._StreamReducer.reduce);
    nothing else of it: the model's text and thinking never reach a mentor."""
    msg = event.get("message") if isinstance(event, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, list):
        return []
    return [json.dumps({k: it[k] for k in ("name", "input") if k in it}, ensure_ascii=False)
            for it in content if isinstance(it, dict) and it.get("type") == "tool_use"]


def _mentor_progress(stream: Path) -> str:
    """The tool calls of a timed-out call from its stream file (agentkit/runtimes.py `_exec`): of each complete
    "ts\\tseq\\tjson" line after the "#who" line, the tool_use items' name and input; the last part only."""
    try:
        raw = stream.read_text(errors="replace")
    except OSError:
        return MENTOR_NO_RECORD
    lines = raw.split("\n")[:-1]  # only lines that end with "\n" are complete
    if not lines or not lines[0].startswith("#who\t"):
        return MENTOR_NO_RECORD
    out = []
    for line in lines[1:]:
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        try:
            out.extend(_tool_uses(json.loads(parts[2])))
        except (ValueError, RecursionError):
            continue
    return "\n".join(out)[-8000:] if out else MENTOR_NO_RECORD


def _mentored_implement(state: RoundState, m: registry.Model, mentor: registry.Model, prompt: str, log: Path,
                        resume: str | None, pane) -> agents.Reply:
    """The round's first implement call, cut at mentor_after_s: past it the architect reads the work so far and
    advises, and the implementer continues in a fresh session with the advice and the full timeout."""
    after = tunables.value("mentor_after_s")
    started = time.monotonic()
    try:
        return agents.implement(m, state.wt, prompt, log, resume=resume, pane=pane, timeout_s=after)
    except agents.AgentError as e:
        if e.kind != "timeout":
            raise
        if isinstance(e.__cause__, admission.Timeout):  # it waited for a slot and never ran: no mentor
            return agents.implement(m, state.wt, prompt, log, resume=resume, pane=pane)
    elapsed = round(time.monotonic() - started)
    before = gitutil.rev(state.wt, "HEAD")
    gitutil.commit_all(state.wt, f"agent-task {state.t.id} round {state.n} (before the mentor)")
    try:
        return _advised_implement(state, m, mentor, log, pane, after, elapsed)
    finally:
        # the checkpoint folds into the round's one commit (the round's own commit_all): an edit made before the
        # mentor and reverted after it leaves no commit for the merge gate's rebase to replay. Staging first (as
        # that commit_all does) resolves unmerged entries a three-way patch may leave, which a soft reset refuses.
        gitutil.stage_all(state.wt)
        gitutil.git(state.wt, "reset", "-q", "--soft", before)
        # a file tracked before the mentor, deleted by the checkpoint and restored afterwards is untracked to the
        # `add -A` above, and ignored when it matches .gitignore: stage it again so the round keeps it
        gone = gitutil.git(state.wt, "diff", "--cached", "--name-only", "--diff-filter=D", "-z", "HEAD")
        back = [p for p in gone.split("\0") if p and ((state.wt / p).is_file() or (state.wt / p).is_symlink())]
        if back:
            gitutil.git(state.wt, "add", "-f", "--", *back)


def _advised_implement(state: RoundState, m: registry.Model, mentor: registry.Model, log: Path, pane,
                       after: int, elapsed: int) -> agents.Reply:
    """The mentor's advice on the checkpointed work, then the implementer's second call with it."""
    events.append(state.t.id, "mentored", round=state.n, mentor=mentor.name, elapsed_s=elapsed, mentor_after_s=after)
    _say(f"round {state.n}: the implementer ran past {after}s; {mentor.name} advises")
    # private data stays local (D-0044): the stream is read only when neither the mentor nor the implementer
    # (who gets the advice) sends data off this machine
    progress = (_mentor_progress(log.with_suffix(".stream")) if mentor.egress is False and m.egress is False
                else MENTOR_WITHHELD)
    # bytes, decoded leniently: a non-UTF-8 source file must not end the round before the mentor runs
    diff = subprocess.run(["git", "-C", str(state.wt), "diff", f"{state.t.base_sha}...HEAD"],
                          capture_output=True).stdout.decode(errors="replace")[:20000]
    rest = state.prompt[len(state.base_prompt):] if state.prompt.startswith(state.base_prompt) else state.prompt
    if rest.startswith(_CODE_HEADER):  # the packed source went out once already: never again (codepack)
        rest = ""
    again = f"{state.base_prompt}\n\nThe work so far is in the repository; continue it.\n\n{rest}"
    try:
        with tempfile.TemporaryDirectory(prefix="ageha-mentor-") as cwd:  # no repository file in its reach
            advice = agents.mentor(mentor, Path(cwd), state.spec.visible, progress, diff,
                                   state.t.dir / "logs" / f"mentor-{state.n}.txt")
        again += ("\n\nAdvice from a mentor who read your log and diff (follow it unless the spec says otherwise):\n"
                  + advice)
    except agents.AgentError as e:
        events.append(state.t.id, "mentor_failed", round=state.n, mentor=mentor.name, kind=e.kind, error=str(e)[:500])
    return agents.implement(m, state.wt, again, log, resume=None, pane=pane)


def _commit_resolved(state: RoundState) -> None:
    """Commit what deps.resolve changed (only its files) and move the round's head and tree onto that commit."""
    paths = [p for p in deps.RESOLVED if (state.wt / p).exists() or gitutil.git(state.wt, "ls-files", "--", p)]
    if not paths:
        return
    gitutil.git(state.wt, "add", "-A", "--", *paths)
    if gitutil.git(state.wt, "diff", "--cached", "--name-only") == "":
        return
    gitutil.git(state.wt, *gitutil.identity_args(state.wt), "commit", "-q", "--no-verify", "-m",
                f"agent-task {state.t.id} round {state.n}: resolved dependency request")
    if "head" in state.rnd:
        state.rnd["head"] = gitutil.rev(state.wt, "HEAD")
        state.rnd["tree"] = gitutil.git(state.wt, "rev-parse", "HEAD^{tree}")
        state.t.save()


def _round_deps(state: RoundState) -> verify.Result | None:
    """Install the dependencies from the lockfiles when the dependency files changed since the last clean install
    (environment/S5): fixed commands, outside the sandbox, never chosen by the model. First the upgrades the
    implementer asked for (deps.REQUEST), resolved in a checkout of the base commit: the new lockfiles then change
    the fingerprint. The new lockfiles and the deletion of REQUEST are committed at once, so what is verified,
    reviewed and merged is the round's commit. The failure, or None."""
    if (state.wt / deps.REQUEST).is_file():
        resolved, npm_lock = deps.resolve(state.wt, dict(os.environ), state.t.base_sha)
        assert resolved is not None
        _commit_resolved(state)
        events.append(state.t.id, "dependencies_installed", round=state.n, ok=resolved.ok, label=resolved.label,
                      summary=resolved.summary, request=True)
        _say(f"round {state.n}: dependency request: `{resolved.label}` ({resolved.summary})")
        if not resolved.ok:
            return resolved
        if npm_lock is not None:
            state.t.context["deps_npm_lock"] = npm_lock
            state.t.save()
    if not deps.commands(state.wt):  # no lockfile: nothing to install, nothing to remember
        return None
    fp = deps.fingerprint(state.wt)
    if fp == state.t.context.get("deps_fingerprint"):
        return None
    result, skipped = deps.install(state.wt, dict(os.environ), state.t.base_sha,
                                     bool(state.t.context.get("implemented")),
                                     npm_lock=state.t.context.get("deps_npm_lock"))
    if result is not None:
        events.append(state.t.id, "dependencies_installed", round=state.n, ok=result.ok, label=result.label,
                      summary=result.summary)
        _say(f"round {state.n}: dependencies: `{result.label}` ({result.summary})")
    if skipped:
        events.append(state.t.id, "dependencies_skipped", round=state.n, skipped=skipped)
    if (result is None or result.ok) and not skipped:
        state.t.context["deps_fingerprint"] = fp  # a frozen install leaves the dependency files as they were
        state.t.save()
    return result if result is not None and not result.ok else None


def _round_implement(state: RoundState) -> RoundEnd | None:
    """The round's implementation (pipeline-graph/S2); ends the round on a consult or the budget."""
    state.n += 1
    revision = state.t.context.get("revision", 1)
    state.rnd = {"round": state.n, "revision": revision}
    state.t.rounds.append(state.rnd)
    # a failure here is logged; npm runs again before verification and reports it there, bundler does not (it
    # never runs after an implement call), so a failed bundle install stays a dependencies_installed event
    _round_deps(state)
    # persisted before the model gets any turn: bundler never runs once an implement call has started (deps)
    state.t.context["implemented"] = True
    state.t.save()
    _step(state.t, "implement", f"round {state.n}: implementing ({state.cast.implementer.name})...", round=state.n,
          who=[state.cast.implementer.name])
    with tracing.phase(f"round {state.n}: implement", "agent", input=_traced_prompt(state),
                       **tracing.metadata(agent=state.cast.implementer.name, round=state.n)):
        try:
            first = state.cast.implementer
            calls = 0

            def implement(m: registry.Model):
                nonlocal calls
                calls += 1
                # a model that took over mid-task starts afresh: the whole brief, and the work so far is in
                # the repository
                fresh = m is not first
                prompt = state.prompt
                # the packed source goes out at most once, to the first local implementer: never to a model with
                # egress (D-0044), never to a replacement after a recast, never again on a later invocation
                if (m.egress or fresh or calls > 1) and prompt.startswith(state.base_prompt + _CODE_HEADER):
                    prompt = state.base_prompt
                p = (f"{state.base_prompt}\n\nThe work so far is in the repository; continue it.\n\n{prompt}"
                     if fresh and not prompt.startswith(state.base_prompt) else prompt)
                log = f"implement-{state.n}.txt" if not fresh else f"implement-{state.n}-{m.name}.txt"  # keep the failed one's
                resume = state.t.implementer_session if _round_resumable(state) else None
                pane = rexui.agent_host(state.t)
                mentor = _mentor_for(state.cast, m) if calls == 1 else None
                if mentor is None or fit.settings(m, "implement").timeout_s <= tunables.value("mentor_after_s"):
                    return agents.implement(m, state.wt, p, state.t.dir / "logs" / log, resume=resume, pane=pane)
                return _mentored_implement(state, m, mentor, p, state.t.dir / "logs" / log, resume, pane)

            reply = _call(state.t, state.cast, "implementer", implement)
        finally:
            gitutil.commit_all(state.wt, f"agent-task {state.t.id} round {state.n}")  # keep partial work even when the agent fails
        tracing.annotate(output=reply.text[-4000:])
    state.t.implementer_session = reply.session_id or state.t.implementer_session
    state.rnd["implementer_report"] = reply.text[-4000:]
    state.rnd["head"] = gitutil.rev(state.wt, "HEAD")
    state.rnd["tree"] = gitutil.git(state.wt, "rev-parse", "HEAD^{tree}")  # the code itself: a repeat is an oscillation
    state.t.save()
    events.append(state.t.id, "implemented", round=state.n, session=reply.session_id, usage=reply.usage,
                  head=gitutil.rev(state.wt, "HEAD"))
    state.t.tokens_used += fresh_tokens(reply.usage)
    state.t.save()
    over_budget = bool(state.budget) and state.t.tokens_used > state.budget
    consult = agents.parse_consult(reply.text)
    if consult is not None:
        state.rnd["consult"] = consult
        events.append(state.t.id, "consulted", round=state.n, kind=consult["kind"])
        message = f"{consult['kind']}: {consult['proposal']}"
        if consult["kind"] not in ARCHITECT_CONSULTS or over_budget:  # over the budget nothing more is spent
            return RoundEnd(_stop_result(state.t, "consult", Status.ESCALATED, message))
        new, stop_info = _round_redesigned(state, "consult", [{
            "id": "D1", "kind": consult["kind"], "criterion": "the implementer's consult", "quote": "",
            "detail": f"{consult['evidence']} Proposal: {consult['proposal']}"}], ("consult", message))
        if stop_info is not None:
            return RoundEnd(_stop_result(state.t, *stop_info))
        state.spec, state.prompt = new, _round_continue_on(state, new, "consult")
        return RoundEnd(None)
    if over_budget:
        return RoundEnd(_stop_result(state.t, "budget", Status.ESCALATED,
                                     f"the implementer used {state.t.tokens_used} tokens, over the task budget of {state.budget} "
                                     f"(task_token_budget in agentkit.json); the work so far is saved"))
    state.rev_rounds = [r for r in state.t.rounds if r.get("revision", 1) == revision]
    if gitutil.rev(state.wt, "HEAD") == state.t.base_sha:
        state.rnd["outcome"] = "no changes"
        state.d = decide.after_round(state.rev_rounds, tunables.value("round_rail"))
        events.append(state.t.id, "decided", round=state.n, action=state.d.action, reason=state.d.reason)
        if state.d.action == decide.STOP:
            return RoundEnd(_stop_result(state.t, state.d.reason, Status.ESCALATED, state.d.detail))
        state.prompt = _next_prompt(state.base_prompt, "You made no changes to the repository. Implement the spec now.", _round_resumable(state))
        return RoundEnd(None)
    return None


def _round_verify(state: RoundState) -> RoundEnd | None:
    """The round's deterministic verification, acceptance checks and test strength (pipeline-graph/S2); ends
    the round on a verify failure or an acceptance failure."""
    _step(state.t, "verify", f"round {state.n}: verifying", round=state.n)
    with tracing.phase(f"round {state.n}: verify", "tool", **tracing.metadata(round=state.n)):
        failed_deps = _round_deps(state)
        state.v = failed_deps or verify.run(state.wt)
        fixed = (None if failed_deps or state.v.ok or state.t.context.get("environment_repaired")
                 else verify.repair(state.wt, state.v))
        if fixed is not None:  # once per task: a deterministic repair either works or is not the cause
            state.t.context["environment_repaired"] = True
            events.append(state.t.id, "environment_repaired", round=state.n, command=fixed.label, ok=fixed.ok,
                          summary=fixed.summary)
            _say(f"round {state.n}: a dependency was missing; ran `{fixed.label}` ({fixed.summary})")
            if fixed.ok:
                state.v = verify.run(state.wt)
        tracing.annotate(output=state.v.summary, **tracing.metadata(ok=state.v.ok, command=state.v.label),
                         level=None if state.v.ok else "WARNING")
    state.rnd.update(verify_ok=state.v.ok, verify_label=state.v.label, verify_summary=state.v.summary, verify_failure=_failure_print(state.v))
    events.append(state.t.id, "verified", round=state.n, ok=state.v.ok, label=state.v.label, summary=state.v.summary)
    if not state.v.ok:
        state.rnd["outcome"] = "verify failed"
        state.t.save()
        _say(f"round {state.n}: {state.v.label} failed ({state.v.summary})")
        state.d = decide.after_round(state.rev_rounds, tunables.value("round_rail"))
        events.append(state.t.id, "decided", round=state.n, action=state.d.action, reason=state.d.reason)
        if state.d.action == decide.STOP:
            return RoundEnd(_stop_result(state.t, state.d.reason, Status.ESCALATED, state.d.detail + f"; last verify failed ({state.v.summary})"))
        state.prompt = _next_prompt(state.base_prompt,
                                    f"Deterministic verification `{state.v.label}` failed ({state.v.summary}). Fix the cause; do not "
                                    f"weaken tests or checks.\n\n--- output tail ---\n{state.v.tail}", _round_resumable(state))
        return RoundEnd(None)

    failed = verify.acceptance(state.wt, state.spec.acceptance)
    if failed is not None:
        state.rnd.update(verify_ok=False, verify_label="acceptance", verify_summary=failed.summary, outcome="verify failed",
                         verify_failure=_failure_print(failed))
        state.t.save()
        events.append(state.t.id, "verified", round=state.n, ok=False, label="acceptance", summary=failed.summary)
        _say(f"round {state.n}: hidden acceptance check failed ({failed.summary})")
        state.d = decide.after_round(state.rev_rounds, tunables.value("round_rail"))
        events.append(state.t.id, "decided", round=state.n, action=state.d.action, reason=state.d.reason)
        if state.d.action == decide.STOP:
            return RoundEnd(_stop_result(state.t, state.d.reason, Status.ESCALATED, state.d.detail + f"; acceptance failed ({failed.summary})"))
        state.prompt = _next_prompt(state.base_prompt,
                                    f"An acceptance check written by the orchestrator failed ({failed.summary}). It tests the "
                                    f"spec's behaviour; fix the implementation, not the check.\n\n--- output tail ---\n{failed.tail}",
                                    _round_resumable(state))
        return RoundEnd(None)
    if state.spec.acceptance:
        events.append(state.t.id, "verified", round=state.n, ok=True, label="acceptance", summary=f"{len(state.spec.acceptance)} passed")
    strength = verify.test_strength(state.wt, state.t.base_sha)
    if strength is not None:
        state.rnd["tests_catch_change"] = strength.catches
        state.rnd["changed_tests"] = list(strength.tests)
        events.append(state.t.id, "verified", round=state.n, ok=strength.catches, label="tests on the original code",
                      summary=strength.detail)
    if strength is not None and strength.catches:
        m = mutation.run(state.wt, state.t.base_sha, strength.tests)
        if m is not None:
            if m.survivors:
                state.rnd["mutant_survivors"] = [{"description": s.description, "file": s.file, "line": s.line}
                                                 for s in m.survivors]
            # every outcome is recorded with its wall times: the measurements mutant_timeout_s is learned from
            events.append(state.t.id, "verified", round=state.n, ok=not m.survivors, label="mutation testing",
                          summary=(f"{len(m.survivors)} of {m.run} mutants survived" if m.survivors
                                   else f"{m.killed} of {m.run} mutants killed"),
                          mutants=m.run, killed=m.killed, timed_out=m.timed_out,
                          baseline_s=round(m.baseline_s, 3), slowest_s=round(m.slowest_s, 3))
    return None


def _round_intent(state: RoundState) -> RoundEnd | None:
    """The round's intent review (pipeline-graph/S2), once per spec revision; ends the round on a redesign."""
    if not any(r.get("intent") for r in state.rev_rounds) and not state.t.context.get("carried_intent"):
        # once per spec revision, before its first code review (a resumed task keeps a carried verdict)
        _step(state.t, "intent", f"round {state.n}: intent review: is this the right change for the step? "
              f"(independent {state.cast.reviewer.name})", round=state.n, who=[state.cast.reviewer.name])
        with tracing.phase(f"round {state.n}: intent review ({state.cast.reviewer.name})", "evaluator",
                           **tracing.metadata(reviewer=state.cast.reviewer.name, round=state.n)):
            state.rnd["intent"] = _call(state.t, state.cast, "reviewer", lambda m: agents.review_intent(m, state.wt, state.spec.visible, state.t.base_sha,
                                                                                                        state.t.dir / "logs" / f"intent-{state.n}.txt", state.scratch, state.brief, state.context,
                                                                                                        state.decision_ids))
            tracing.annotate(output=state.rnd["intent"])
        if (gitutil.rev(state.wt, "HEAD") != state.rnd["head"] or not gitutil.is_clean(state.wt)
                or gitutil.current_branch(state.wt) != state.t.branch):
            gitutil.git(state.wt, "checkout", "-q", "-f", "-B", state.t.branch, state.rnd["head"])
            gitutil.discard_changes(state.wt)
            state.rnd["intent_note"] = "the intent reviewer changed the worktree; its changes were undone"
        state.t.save()
        events.append(state.t.id, "intent_reviewed", round=state.n, verdict=state.rnd["intent"]["verdict"],
                      reasons=state.rnd["intent"]["reasons"], advice=state.rnd["intent"]["advice"])
        if state.rnd["intent"]["verdict"] == "redesign":
            reasons = state.rnd["intent"]["reasons"]
            why = "; ".join(f"{r['kind']}: {r['detail']} ({r['evidence']})" for r in reasons)
            new, stop_info = _round_redesigned(state, "intent", [
                {"id": f"I{i}", "kind": r["kind"], "criterion": "the intent review", "quote": "",
                 "detail": f"{r['detail']} (evidence: {r['evidence']})"} for i, r in enumerate(reasons, 1)],
                ("intent", f"not the right change for the step: {why}"))
            if stop_info is not None:
                return RoundEnd(_stop_result(state.t, *stop_info))
            state.spec, state.prompt = new, _round_continue_on(state, new, "intent")
            return RoundEnd(None)
    return None


def _round_review(state: RoundState) -> RoundEnd | None:
    """The round's code review (pipeline-graph/S2)."""
    state.review = _review_round(state.t, state.spec, state.repo, state.wt, state.rnd, state.n, state.v, state.scratch, state.brief, state.models, state.cast, state.context, state.decision_ids)
    state.rnd["review"] = state.review
    state.rnd["outcome"] = state.review["verdict"]
    tracing.annotate_round(state.n, state.review)
    state.t.save()
    events.append(state.t.id, "reviewed", round=state.n, verdict=state.review["verdict"], reviewers=state.review.get("reviewers"),
                  blocking=decide.blocking_count(state.rnd), findings=state.review["findings"],
                  unavailable=state.review.get("unavailable"), diff_lines=state.review.get("diff_lines"),
                  extra_review=state.rnd.get("extra_review"))
    return None


def _round_decide(state: RoundState) -> RoundEnd:
    """The round's decision (pipeline-graph/S2): merge, hold, stop, or another round on the feedback."""
    state.d = decide.after_round(state.rev_rounds, tunables.value("round_rail"))
    events.append(state.t.id, "decided", round=state.n, action=state.d.action, reason=state.d.reason, detail=state.d.detail)
    if state.d.action == decide.STOP and state.d.reason == "spec_conflict":
        conflicts = [f for f in decide.open_blocking(state.rnd) if f.get("basis") == "spec-conflict"]
        new, stop_info = _round_redesigned(state, "spec_conflict", [
            {"id": f"S{i}", "kind": "spec-conflict", "criterion": "the code review", "quote": "",
             "detail": f"{f.get('summary', '')} (evidence: {f.get('evidence', '')}; reproduction: "
                       f"{f.get('reproduction', '')})"} for i, f in enumerate(conflicts, 1)],
            ("spec_conflict", f"{state.d.detail}; inspect {state.t.worktree} or {state.t.dir / 'final.patch'}, then revise the "
                               f"spec (new task) or `agent-task discard {state.t.id}`"))
        if stop_info is not None:
            return RoundEnd(_stop_result(state.t, *stop_info))
        state.spec, state.prompt = new, _round_continue_on(state, new, "spec conflict")
        return RoundEnd(None)
    if state.d.action == decide.MERGE:
        state.t.save()
        if os.environ.get(HOLD_ENV) == "1":
            return RoundEnd({"outcome": "hold"})
        return RoundEnd({"outcome": "merge"})
    if state.d.action == decide.STOP:
        _say(f"round {state.n}: stopping ({state.d.reason}): {state.d.detail}")
        return RoundEnd(_stop_result(state.t, state.d.reason, Status.ESCALATED,
                                     f"{state.d.detail}; inspect {state.t.worktree} or {state.t.dir / 'final.patch'}, then revise the spec "
                                     f"(new task) or `agent-task discard {state.t.id}`"))
    _say(f"round {state.n}: changes requested ({decide.blocking_count(state.rnd)} blocking)")
    state.prompt = _next_prompt(state.base_prompt, _feedback_from_review(state.review), _round_resumable(state))
    return RoundEnd(None)


def _finish_phase(t: Task, spec: Spec, outcome: str, stop_reason: str | None, stop_status: str | None,
                  stop_message: str | None) -> dict:
    """Graph `finish` node: merge gate (_finalize), hold, or typed stop (_stop).
    A rebase conflict that needs an automatic resume records `resume_task_id` instead of calling
    `resume()` inside the graph node (so `run()` calls `resume()` on the main thread)."""
    if outcome == "hold":
        t.status, t.message, t.stop_reason = Status.NEEDS_HUMAN, "approved candidate, held for selection", "held"
        _save_patch(t)
        t.save()
        events.append(t.id, "needs_human", reasons=["held for selection"], held=True)
        return {"outcome": "done", "exit_code": _report(t)}
    if outcome == "stop":
        rc = _stop(t, stop_reason or "error", Status(stop_status or Status.ESCALATED.value), stop_message or "")
        return {"outcome": "done", "exit_code": rc}
    if outcome == "merge":
        resume_id: str | None = None

        def defer_resume(tid: str) -> int:
            nonlocal resume_id
            resume_id = tid
            return 0

        rc = _finalize(t, spec, approved_by_human=False, on_resume=defer_resume)
        if resume_id is not None:
            return {"outcome": "resume", "resume_task_id": resume_id}
        return {"outcome": "done", "exit_code": rc}
    raise ValueError(f"unexpected finish outcome: {outcome!r}")


def _contract(t: Task, spec: Spec, wt: Path, scratch: Path, cast: fit.Team, brief: str | None, context: str,
              decision_ids: tuple[str, ...]) -> tuple[Spec, tuple[str, Status, str] | None]:
    """The contract review, with spec repair inside the task (roadmap lifecycle/S1, D-0045): blocking issues go
    to the architect, whose amendment becomes the next revision of the spec (spec.md is always the current one;
    spec-r<n>.md keeps each). The loop continues while each follow-up pass resolves at least one open issue.
    Returns (the accepted spec, None), or (spec, (reason, status, message)) when the task must stop: escalated
    with its branch and worktree kept, to be continued with `ageha resume ID --spec`."""
    from . import spec as specmod
    pinned_by = pins.lookup(spec.raw)
    if pinned_by:
        _say(f"contract review skipped (accepted earlier in {pinned_by})")
        t.contract = {"agree": True, "issues": [], "advice": [], "pinned_by": pinned_by}
        events.append(t.id, "contract_pinned", pinned_by=pinned_by)
        t.save()
        return spec, None
    has_roadmap = bool(spec.roadmap)
    open_: list[dict] = []
    advice: list[str] = []
    follow_up: dict | None = None
    next_id = 1
    for n in range(1, tunables.value("contract_pass_rail") + 1):
        _step(t, "contract", f"contract review, pass {n} (independent {cast.contract.name})...",
              who=[cast.contract.name])
        k = t.context["contract_logs"] = t.context.get("contract_logs", 0) + 1  # across every contract loop
        log = t.dir / "logs" / ("contract.txt" if k == 1 else f"contract-{k}.txt")
        with tracing.phase("contract review", "evaluator", **tracing.metadata(reviewer=cast.contract.name)):
            result = _call(t, cast, "contract", lambda m: agents.review_contract(
                m, wt, spec.visible, log, scratch, brief, context, decision_ids, has_roadmap, follow_up))
            tracing.annotate(output=result)
        advice += result["advice"]
        if follow_up:
            resolved = {p["id"] for p in result.get("previous", []) if p["status"] == "resolved"}
            progress = bool(resolved & {f["id"] for f in open_})
            open_ = [f for f in open_ if f["id"] not in resolved]
        else:
            progress = True
        for f in result["findings"]:
            open_.append({**f, "id": f"C{next_id}"})
            next_id += 1
        t.contract = {"agree": not open_, "issues": [_issue_text(f) for f in open_], "advice": advice,
                      "passes": n, "revision": t.context.get("revision", 1), "findings": open_}
        events.append(t.id, "contract_reviewed", **{k: v for k, v in t.contract.items() if k != "findings"},
                      previous=result.get("previous", []))
        t.save()
        if not open_:
            pins.record(spec.raw, t.id)
            return spec, None
        why = ""
        if not progress:
            why = "the amendment resolved none of the open issues"
        elif cast.architect is None:
            why = "no model can take the architect role"
        elif n == tunables.value("contract_pass_rail"):
            why = f"the spec was still not accepted after {n} passes"
        if why:
            return spec, ("contract_rejected", Status.ESCALATED,
                          f"revise the spec ({why}): " + "; ".join(t.contract["issues"]))
        new, amended, problems = _amend(t, spec, wt, scratch, cast, brief, context, open_, "contract")
        if problems:
            return spec, ("contract_rejected", Status.ESCALATED,
                          "revise the spec (the architect's amendment was refused: " + "; ".join(problems)
                          + "): " + "; ".join(t.contract["issues"]))
        follow_up = {"n": n + 1, "issues": open_, **amended}
        spec = new
    raise AssertionError("the pass rail always returns")  # pragma: no cover


def _amend(t: Task, spec: Spec, wt: Path, scratch: Path, cast: fit.Team, brief: str | None, context: str,
           issues: list[dict], reason: str) -> tuple[Spec, dict, list[str]]:
    """One amendment by the architect, answering `issues` (dicts with id, kind, criterion, quote, detail).
    Returns (the new spec, {"answers", "diff", "added"}, []) once it is saved as the next revision, or
    (spec, {}, problems) when it was refused: it cites a personal id, it is not a valid spec, it takes from the
    task's purpose (spec.amendment_problems), it is too big for one task (spec.size_problems), or it repeats an earlier revision (the amendments oscillate).
    Revision numbers and their digests live in t.context, so contract repair and later redesigns share them."""
    from . import spec as specmod
    revision = t.context.get("revision", 1)
    seen = t.context.setdefault("revisions", {pins.digest(spec.visible): 1})
    _step(t, "architect", f"architect amends the spec ({cast.architect.name})...", who=[cast.architect.name])
    with tracing.phase("spec amendment", "agent", **tracing.metadata(architect=cast.architect.name, reason=reason)):
        amendment = _call(t, cast, "architect", lambda m: agents.amend_spec(
            m, wt, spec.visible, issues, t.dir / "logs" / f"architect-{revision}.txt", scratch, brief, context))
        texts = [amendment["body"], *amendment["allowed_paths"],
                 *(str(a.get(k, "")) for a in amendment["answers"] for k in ("id", "how"))]
        personal = specmod.cites_personal("\n".join(texts))
        tracing.annotate(output={"refused": "cites a personal decision"} if personal else amendment)
    if personal:  # private entries never reach a spec, a reviewer, an event or a trace; nor does the id
        problems = ["it cites a personal decision"]
    else:
        try:
            new = specmod.amend(spec, amendment["allowed_paths"], amendment["body"])
            problems = specmod.amendment_problems(spec, new) + specmod.size_problems(new)
        except specmod.SpecError as e:
            problems = [f"not a valid spec: {e}"]
        if not problems and pins.digest(new.visible) in seen:
            problems = [f"it repeats revision {seen[pins.digest(new.visible)]}: the amendments oscillate"]
    if problems:
        events.append(t.id, "spec_amendment_refused", revision=revision + 1, problems=problems, reason=reason,
                      kinds=specmod.size_kinds(problems))
        return spec, {}, problems
    if not (t.dir / "spec-r1.md").exists():
        (t.dir / "spec-r1.md").write_text(spec.raw)
    revision += 1
    seen[pins.digest(new.visible)] = revision
    t.context["revision"] = revision
    (t.dir / f"spec-r{revision}.md").write_text(new.raw)
    (t.dir / "spec.md").write_text(new.raw)
    diff = "".join(difflib.unified_diff(spec.visible.splitlines(True), new.visible.splitlines(True),
                                        f"spec-r{revision - 1}", f"spec-r{revision}"))
    added = "\n".join(line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
    # what was carried from a resumed task was judged against the old text: the new revision is judged afresh
    for key in ("carried_intent", "carried_review"):
        t.context.pop(key, None)
    authors = t.context.setdefault("amended_by", [])
    if cast.architect.name not in authors:
        authors.append(cast.architect.name)
    t.save()
    events.append(t.id, "spec_amended", revision=revision, answers=amendment["answers"], reason=reason,
                  spec_digest=pins.digest(new.raw), architect=cast.architect.name)
    return new, {"answers": amendment["answers"], "diff": diff, "added": added}, []


# Consult kinds the architect answers by amending the spec; too-big is chief's (split the work).
ARCHITECT_CONSULTS = ("spec-conflict", "wrong-assumption", "missing-info", "decision-conflict")

def _redesign(t: Task, spec: Spec, wt: Path, scratch: Path, cast: fit.Team, brief: str | None, context: str,
              decision_ids: tuple[str, ...], reason: str, issues: list[dict],
              message: str) -> tuple[Spec | None, tuple[str, Status, str] | None]:
    """A stop during implementation that the architect owns (a consult, an intent redesign, a spec conflict;
    roadmap lifecycle/S2): the architect amends the spec, the amendment passes the contract review, and the
    implementer goes on in the same worktree. Returns (new spec, None); (None, None) when nobody can amend or the
    rail is reached (the caller stops as before); (spec, (reason, status, message)) when the task must stop."""
    done = t.context.get("redesigns", 0)
    if cast.architect is None or done >= tunables.value("redesign_rail"):
        return None, None
    t.context["redesigns"] = done + 1
    events.append(t.id, "redesign", reason=reason, issues=issues)
    new, _, problems = _amend(t, spec, wt, scratch, cast, brief, context, issues, reason)
    if problems:
        return spec, (reason, Status.ESCALATED,
                      f"{message} (the architect's amendment was refused: {'; '.join(problems)})")
    return _contract(t, new, wt, scratch, cast, brief, context, decision_ids)


def _failure_print(v: verify.Result) -> str:
    """What a verification failure looked like, without what changes on every run: standalone numbers
    (durations, pids, counts; a `file:line` place stays: it says which check failed), the random directory of a temp path (its file names stay) and addresses. Two rounds
    failing alike have the same print (decide.after_round: no progress)."""
    if v.ok:
        return ""
    text = re.sub(r"/tmp/[^/\s]+", "/tmp/X", v.tail)
    # numbers that stand alone (durations, pids, counts); `file:line` places and digits inside names stay
    text = re.sub(r"0x[0-9a-fA-F]+|(?<![:\w])\d+", "N", text)
    return pins.digest(f"{v.label}\n{v.summary}\n{text}")


def _issue_text(f: dict) -> str:
    return f["detail"] if f["kind"] == "legacy" else f"{f['kind']}: {f['criterion']}: {f['detail']}"


def _review_round(t: Task, spec: Spec, repo: Path, wt: Path, rnd: dict, n: int, v, scratch: Path,
                  brief: str | None, models: dict, cast: fit.Team, context: str = "",
                  decision_ids: tuple[str, ...] = ()) -> dict:
    when_ = reviewers.review_when()
    extra = reviewers.chosen(models, cast.reviewer, cast.implementer)
    ch = gitutil.changes(wt, t.base_sha)
    extra_globs = policy.parse_extra_globs(_base_policy_text(repo, t.base_sha))
    diff = gitutil.diff(wt, t.base_sha)
    risks = policy.risk_reasons(ch, diff, spec.allowed_paths, extra_globs)
    ran_before = any(r.get("extra_review", {}).get("ran") for r in t.rounds if r is not rnd)
    run_extra = bool(extra) and (when_ == "always" or bool(risks) or ran_before)
    if run_extra:
        run_reasons = risks or (["ran in an earlier round"] if ran_before else ["extra_review_when=always"])
    else:
        run_reasons = []
    rnd["extra_review"] = {"ran": run_extra, "reasons": run_reasons}
    reviewed = [r for r in t.rounds if r is not rnd and r.get("review")
                and r.get("revision", 1) == rnd.get("revision", 1)]  # an amended spec starts a fresh review
    follow_up = ""
    carried = t.context.get("carried_review")
    if reviewed and decide.open_blocking(reviewed[-1]):
        follow_up = agents.follow_up_section(n, decide.open_blocking(reviewed[-1]),
                                             reviewed[-1].get("head") or t.base_sha)
    elif not reviewed and carried:  # resumed: continue the earlier task's narrowed review
        follow_up = agents.follow_up_section(n, carried["findings"], carried["head"])
    names = [m.name for m in extra]
    _step(t, "review", f"round {n}: {'follow-up' if follow_up else 'adversarial'} review "
          f"(independent {cast.reviewer.name}{''.join(', ' + e for e in names if run_extra)})...", round=n,
          who=[cast.reviewer.name] + (names if run_extra else []))
    if rnd.get("tests_catch_change") is False:
        follow_up += agents.weak_tests_section(tuple(rnd.get("changed_tests", ())), spec.guarantees)
    if rnd.get("mutant_survivors"):
        follow_up += agents.surviving_mutants_section(rnd["mutant_survivors"])
    review_prompt = agents.code_review_prompt(spec.visible, t.base_sha, v.label, scratch, brief, follow_up,
                                              spec.guarantees, context, decision_ids)
    with tracing.phase(f"round {n}: review ({cast.reviewer.name})", "evaluator",
                       **tracing.metadata(reviewer=cast.reviewer.name, round=n)):
        def review(m):  # `m` is the model called: after a re-cast, the replacement
            prompt = review_prompt + codepack.for_reviewer(m, wt, t.base_sha)
            return agents.review_code(m, wt, prompt, t.dir / "logs" / f"review-{n}.txt", scratch,
                                      spec.guarantees, decision_ids)
        primary = _call(t, cast, "reviewer", review)
        tracing.annotate(output=primary)
    # A second opinion that cannot be asked (its model resting or out of service, or it became the primary
    # reviewer in a re-cast) is recorded as unavailable, never dropped: merge then needs a human, as for any
    # reviewer that could not review (lifecycle/S5).
    gone = _out_of_service(t)
    missing = {m.name: ("took the primary review after a re-cast" if m.name == cast.reviewer.name
                        else RESTING)
               for m in extra if m.name in gone or m.name == cast.reviewer.name}
    ask = [m for m in extra if m.name not in missing]
    names = [m.name for m in ask]
    results: dict = dict(missing) if run_extra else {}
    if run_extra and ask:
        with tracing.phase(f"round {n}: review ({', '.join(names)})", "evaluator",
                           **tracing.metadata(reviewers=names, round=n)):
            results.update(reviewers.review_extra(ask, wt, review_prompt, t.dir / "logs", n, scratch,
                                                  spec.guarantees, decision_ids))
            tracing.annotate(output=results, level="WARNING" if any(isinstance(r, str) for r in results.values()) else None)
    elif extra and not run_extra:
        _say(f"round {n}: extra reviewers skipped (low risk)")
    if registry.self_review_allowed() and not any(isinstance(r, dict) for r in results.values()):
        # no reviewer of another session reviewed: the same model reviews again in a fresh session (D-0064 item 2)
        key = f"{cast.reviewer.name}#2"
        _say(f"round {n}: second independent session ({key})")
        with tracing.phase(f"round {n}: review ({key})", "evaluator",
                           **tracing.metadata(reviewers=[key], round=n)):
            results[key] = reviewers.review_extra(
                [cast.reviewer], wt, review_prompt + "\n\n" + agents.SECOND_LENS, t.dir / "logs", n, scratch,
                spec.guarantees, decision_ids)[cast.reviewer.name]
            tracing.annotate(output=results[key])
    review =reviewers.merge(cast.reviewer.name, primary, results)
    for hit in injection.added_injections(diff):  # text addressing the reviewer blocks without a model (D-0066)
        review["findings"].append({"severity": "blocking", "basis": "spec", "category": "prompt-injection",
                                   "summary": f"added text addresses the reviewer: {hit}", "evidence": hit,
                                   "reproduction": "read the added line", "reviewer": "injection-check"})
        review["verdict"] = "request_changes"
    review["diff_lines"] = policy._diff_line_count(diff)  # the samples of the risk_diff_lines learner
    for name, why in review.get("unavailable", {}).items():
        _say(f"round {n}: reviewer {name} unavailable: {why}")
    if not gitutil.is_clean(wt):
        gitutil.discard_changes(wt)
        rnd["note"] = "reviewer modified the worktree; its changes were discarded"
    return review



# ---------------------------------------------------------------- merge gate

def _prepare(t: Task, spec: Spec, onto: str) -> list[str]:
    """Rebase onto `onto`, re-verify, squash. Returns the policy reasons (empty = may auto-merge)."""
    wt = Path(t.worktree)
    rebased = subprocess.run(["git", "-C", str(wt), "merge-base", "--is-ancestor", onto, "HEAD"]).returncode != 0
    if rebased:
        p = subprocess.run(["git", "-C", str(wt), *gitutil.identity_args(wt), "rebase", "-q", onto],
                           capture_output=True, text=True)
        if p.returncode != 0:
            subprocess.run(["git", "-C", str(wt), "rebase", "--abort"], capture_output=True)
            raise RebaseConflict(f"rebase onto {onto[:8]} conflicts: {p.stderr.strip()[:300]}")
    last = t.rounds[-1] if t.rounds else {}
    if (not rebased and last.get("verify_ok") is True
            and last.get("tree") == gitutil.git(wt, "rev-parse", "HEAD^{tree}")):
        # the last round verified exactly this tree and nothing was rebased: verifying it again proves nothing new
        last["gate_verify"] = f"same tree as round {last.get('round', len(t.rounds))}, not rebased; not run again"
        t.save()
    else:
        v = verify.run(wt)
        if not v.ok:
            raise GateFailure(f"{v.label} fails on the rebased code ({v.summary}):\n{v.tail[-2000:]}")
    gitutil.git(wt, "reset", "-q", "--soft", onto)
    gitutil.git(wt, *gitutil.identity_args(wt), "commit", "-q", "--no-verify", "-m", _squash_message(t, spec))
    ch = gitutil.changes(wt, onto)
    extra = policy.parse_extra_globs(_base_policy_text(Path(t.repo), onto))
    return policy.human_review_reasons(ch, gitutil.diff(wt, onto), spec.allowed_paths, extra)


def _finalize(t: Task, spec: Spec, approved_by_human: bool, report: bool = True, on_resume=None) -> int:
    repo = Path(t.repo)
    _step(t, "merge", f"merge gate: rebase onto {t.base}, verify, policy")
    try:
        if t.mode == "remote":
            return _finalize_remote(t, spec, approved_by_human, report=report)
        onto = gitutil.rev(repo, t.base)
        reasons = _prepare(t, spec, onto) + _unavailable_reasons(t)
        t.human_reasons = reasons
        if reasons and not approved_by_human:
            t.status, t.message = Status.NEEDS_HUMAN, "verified and approved by the reviewer; policy requires a human"
            t.save()
            events.append(t.id, "needs_human", reasons=reasons)
            return _report(t, report=report)
        head = gitutil.rev(Path(t.worktree), "HEAD")
        checkout = gitutil.worktree_for_branch(repo, t.base)
        if checkout is not None:
            if not gitutil.is_clean(checkout):
                raise GateFailure(f"{t.base} is checked out at {checkout} with uncommitted changes; "
                                  f"commit or stash them, then run `ageha approve {t.id}`")
            gitutil.git(checkout, "merge", "-q", "--ff-only", head)
        else:
            gitutil.git(repo, "update-ref", f"refs/heads/{t.base}", head, onto)
        t.merge_commit = head
        _cleanup(t, delete_branch=True)
        t.finish(Status.MERGED, f"fast-forwarded {t.base} to {head[:8]}" + (" (human-approved)" if approved_by_human else ""))
        events.append(t.id, "merged", commit=head, human=approved_by_human)
    except RebaseConflict as e:
        t.stop_reason = "rebase_conflict"
        if approved_by_human:  # a person's approval returns at once: the conflict is handed back, not chased in-process
            t.status, t.message = Status.NEEDS_HUMAN, \
                f"approved, but {t.base} moved and conflicts with this change: hand it back to the implementer with `ageha resume {t.id}`"
            t.save()
            events.append(t.id, "needs_human", reasons=[str(e)], gate_failure=True)
            return _report(t, notify=False, report=report)  # the person is at the terminal: no notification, nothing waits on it
        if _resumed_after_conflict(t):  # the base keeps moving under the resumed work: stop instead of chasing it
            t.status, t.message = Status.NEEDS_HUMAN, str(e)
            t.save()
            events.append(t.id, "needs_human", reasons=[str(e)], gate_failure=True)
            return _report(t, report=report)
        t.finish(Status.ERROR, f"{e}; the implementer resolves it in a resumed task")
        events.append(t.id, "stopped", reason="rebase_conflict", status="error", message=t.message)
        rexui.finish(t)
        _say(f"{t.base} moved and the work conflicts with it; resuming so the implementer resolves it")
        if on_resume is not None:
            return on_resume(t.id)
        return resume(t.id, None)
    except GateFailure as e:
        t.status, t.message, t.stop_reason = Status.NEEDS_HUMAN, str(e), "gate_failure"
        t.save()
        events.append(t.id, "needs_human", reasons=[str(e)], gate_failure=True)
    return _report(t, report=report)


def _resumed_after_conflict(t: Task) -> bool:
    return bool(t.resumed_from) and store.load(t.resumed_from).stop_reason == "rebase_conflict"


def _finalize_remote(t: Task, spec: Spec, approved_by_human: bool, report: bool = True) -> int:
    """Merge through a pull request on the remote (GitHub, via gh): push, open the PR, wait for CI, squash-merge."""
    wt, repo = Path(t.worktree), Path(t.repo)
    gitutil.git(wt, "fetch", "-q", "origin", t.base)
    onto = gitutil.rev(wt, "FETCH_HEAD")
    t.human_reasons = _prepare(t, spec, onto) + _unavailable_reasons(t)
    head = gitutil.rev(wt, "HEAD")
    gitutil.git(wt, "push", "-q", "--force-with-lease", "origin", f"HEAD:refs/heads/{t.branch}")
    if not t.pr_url:  # reuse an open PR of the branch against t.base (an earlier pass may have opened it)
        found = _gh("pr", "list", "--head", t.branch, "--base", t.base, "--state", "open", "--json", "url",
                    "--jq", ".[0].url // empty", cwd=wt, check=False)
        if found.returncode == 0 and found.stdout.strip():
            t.pr_url = found.stdout.strip()
            t.save()
    if not t.pr_url:
        body = _pr_body(t)
        t.pr_url = _gh("pr", "create", "--base", t.base, "--head", t.branch, "--title", spec.title,
                       "--body", body, cwd=wt).stdout.strip().splitlines()[-1]
        t.save()
    if t.human_reasons and not approved_by_human:
        t.status, t.message = Status.NEEDS_HUMAN, f"PR open, policy requires a human: {t.pr_url}"
        t.save()
        events.append(t.id, "needs_human", reasons=t.human_reasons, pr=t.pr_url)
        return _report(t, report=report)
    _step(t, "ci", f"waiting for CI on {t.pr_url} ...", pr=t.pr_url)
    checks = _gh("pr", "checks", t.pr_url, "--watch", "--interval", "20", cwd=wt, check=False)
    if checks.returncode != 0 and "no checks reported" not in (checks.stderr + checks.stdout):
        raise GateFailure(f"CI failed on {t.pr_url}:\n{(checks.stdout + checks.stderr)[-1500:]}")
    pr_num = t.pr_url.rstrip("/").rsplit("/", 1)[-1]
    _, _, body = _squash_message(t, spec).partition("\n\n")
    _gh("pr", "merge", t.pr_url, "--squash", "--match-head-commit", head,
        "--author-email", gitutil.author_email(wt), "--subject", f"{spec.title} (#{pr_num})", "--body", body, cwd=wt)
    view = json.loads(_gh("pr", "view", t.pr_url, "--json", "mergeCommit", cwd=wt).stdout)
    t.merge_commit = (view.get("mergeCommit") or {}).get("oid")
    gitutil.git(wt, "push", "-q", "origin", "--delete", t.branch, check=False)
    _cleanup(t, delete_branch=True)
    t.finish(Status.MERGED, f"merged {t.pr_url}" + (" (human-approved)" if approved_by_human else ""))
    events.append(t.id, "merged", commit=t.merge_commit, pr=t.pr_url, human=approved_by_human)
    _sync_local(t)
    return _report(t, report=report)


def _sync_local(t: Task) -> None:
    """After a GitHub merge, fast-forward the local checkout of the base branch, so the merged change is live
    locally (otherwise the next task starts from stale code). Never touches a dirty or diverged checkout."""
    repo = Path(t.repo)
    checkout = gitutil.worktree_for_branch(repo, t.base)
    if checkout is None:
        outcome = "base branch not checked out; nothing to sync"
    elif not gitutil.is_clean(checkout):
        outcome = f"{checkout} has uncommitted changes; run `git pull --ff-only` there yourself"
    else:
        try:
            gitutil.git(checkout, "pull", "-q", "--ff-only", "origin", t.base)
            outcome = f"fast-forwarded {checkout} to {gitutil.rev(checkout, 'HEAD')[:8]}"
        except gitutil.GitError as e:
            outcome = f"could not fast-forward {checkout}: {e}"
    _say(f"local sync: {outcome}")
    events.append(t.id, "synced", outcome=outcome)


def _pr_body(t: Task) -> str:
    spec_file = t.dir / "spec.md"
    return prrecord.render(t, spec_file.read_text() if spec_file.is_file() else "")


# ---------------------------------------------------------------- human actions

APPROVAL_TOKEN = "approval.token"  # in the task's dir: written by `approve` alone, for one resume of `await_human`


def _approve_through_graph(t: Task, via: str, report: bool) -> int:
    """Resume the task's `await_human` interrupt (pipeline-graph/S4) with a one-time token written for this approval.

    The token shows that this code path, after the human check in `approve`, resumed the graph; it is not a
    security boundary (any process of the same user can write the file). The human-only guarantee is
    `human.human_terminal()` in `approve`. An error or signal during the merge propagates as from `_finalize`;
    the interrupt stays and a later approval resumes it with a new token."""
    from . import graph
    path = t.dir / APPROVAL_TOKEN
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    token = secrets.token_hex(32)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(token)
    os.replace(tmp, path)
    try:
        out = graph.resume_approval(t, {"approved_via": via, "token": token, "report": report})
    finally:
        path.unlink(missing_ok=True)
    return int(out["exit_code"])


@contextmanager
def _merge_lock():
    """Merges run one at a time: an exclusive flock on a fresh open of merge.lock (so not reentrant)."""
    store.ROOT.mkdir(parents=True, exist_ok=True)
    with open(store.ROOT / "merge.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _last_merge_pid(t: Task) -> int | None:
    started = [e for e in events.for_task(t.id) if e.type == "merge_started"]
    return started[-1].payload.get("pid") if started else None


def merging(t: Task) -> bool:
    """The task's last background merge (its `merge_started` pid) is still running. A child of this process that
    has ended is reaped here, so it does not count as alive while it waits as a zombie."""
    pid = _last_merge_pid(t)
    if pid:
        try:
            if os.waitpid(pid, os.WNOHANG)[0]:
                return False
        except ChildProcessError:
            pass  # not a child of this process: another approval session forked it
    return store.pid_alive(pid)


def _merging_refusal(t: Task) -> SystemExit:
    return SystemExit(f"agent-task: {t.id} is already being merged in the background (pid {_last_merge_pid(t)}); "
                      "`ageha watch` shows it")


def _fork_merge(t: Task, merge) -> int:
    """Run `merge` in a forked, detached child that logs to logs/merge.log; the parent returns 0 at once.
    The child always ends with os._exit, so it never unwinds into the caller's stack."""
    log = t.dir / "logs" / "merge.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    sys.stdout.flush()
    sys.stderr.flush()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.setsid()
            null = os.open(os.devnull, os.O_RDONLY)
            os.dup2(null, 0)
            out = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            os.dup2(out, 1)
            os.dup2(out, 2)
            code = int(merge())
        except BaseException as e:  # noqa: BLE001 - the child must reach os._exit whatever happens
            try:
                os.write(2, traceback.format_exc().encode())
                events.append(t.id, "merge_failed", error=f"{type(e).__name__}: {e}")
            except BaseException:  # noqa: BLE001
                pass
            code = 1
        finally:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except BaseException:  # noqa: BLE001
                pass
            os._exit(code)
    events.append(t.id, "merge_started", pid=pid)
    return 0


def approve(task_id: str, via: str = "terminal", report: bool = True, background: bool = False) -> int:
    # The human check is here, at the merge entry point, so every approval path goes through it.
    # A refusal opens no tracing root and records nothing: it comes before store.load.
    if via not in human.CHANNELS:
        raise ValueError(f"agent-task: unknown approval channel {via!r} (one of: {', '.join(human.CHANNELS)})")
    if not human.human_terminal():
        raise human.NotHuman("agent-task approve must be run by a human in an interactive terminal, not an agent")
    t = store.load(task_id)
    newer = successors(store.all_tasks()).get(t.id)
    if newer:
        raise SystemExit(
            f"agent-task: {task_id} was superseded by {newer}; the work continues there (`ageha status {newer}`)"
        )
    if t.status not in (Status.NEEDS_HUMAN, Status.ESCALATED):
        raise SystemExit(f"agent-task: {task_id} is {t.status.value}; only needs_human or escalated tasks can be approved")
    if t.stop_reason == "intent":
        raise SystemExit(f"agent-task: {task_id} was stopped before any code review (not the right change for the "
                         "step); resume it with a redesigned spec or discard it")
    if t.stop_reason == "contract_rejected":
        raise SystemExit(f"agent-task: {task_id} stopped at the spec review, before any implementation; resume it "
                         "with a revised spec (`ageha resume ID --spec NEW_SPEC`) or discard it")
    if not t.worktree or not Path(t.worktree).is_dir():
        raise SystemExit(
            f"agent-task: {task_id} has no worktree; discard it (`ageha discard {task_id}`) "
            f"or resume it (`ageha resume {task_id}`)"
        )
    if merging(t):
        raise _merging_refusal(t)
    from . import graph
    from .spec import parse
    tracing.begin(t.id, t.title, t.mode).open_root("agent-task approve", "chain")
    events.append(t.id, "approved", via=via)
    through_graph = graph.awaits_approval(t)  # the task waits as a graph interrupt: the merge runs in the graph

    def merge() -> int:
        with _merge_lock():  # a merge that waited rebases onto the base the one before it advanced
            if through_graph:
                return _approve_through_graph(t, via, report)
            return _finalize(t, parse((t.dir / "spec.md").read_text()), approved_by_human=True, report=report)

    if background:  # after the human check: the person's terminal returns at once
        return _fork_merge(t, merge)
    return merge()


def discard(task_id: str) -> int:
    t = store.load(task_id)
    if merging(t):
        raise _merging_refusal(t)
    stale = t.status is Status.RUNNING and not store.pid_alive(t.pid)
    if (t.status is Status.RUNNING and not stale) or (
            t.status.terminal and not (t.status is Status.ERROR and Path(t.worktree).exists())):
        raise SystemExit(f"agent-task: {task_id} is " + ("still running" if t.status is Status.RUNNING
                                                          else f"already {t.status.value}"))
    if t.mode == "remote" and t.pr_url:
        _gh("pr", "close", t.pr_url, "--delete-branch", cwd=Path(t.repo), check=False)
    _save_patch(t)
    _cleanup(t, delete_branch=True)
    t.finish(Status.DISCARDED, "discarded by user")
    events.append(t.id, "discarded", final_patch=t.final_patch)
    rexui.finish(t)
    return _report(t)


RESUMABLE = (Status.ESCALATED, Status.ERROR, Status.NEEDS_HUMAN)


def _reconcile_stale(t: Task) -> None:
    """One running task whose process is gone (killed without a chance to record it) becomes a typed stop."""
    _save_patch(t)
    t.stop_reason = "interrupted"
    t.finish(Status.ERROR, "the run process disappeared without recording a result; work saved")
    events.append(t.id, "stopped", reason="interrupted", status="error", message=t.message,
                  final_patch=t.final_patch, reconciled=True)
    rexui.finish(t)


def _cast_from_team(team: dict[str, str | None], models: dict[str, registry.Model]) -> fit.Team:
    """The cast a task recorded in its `team`, rebuilt from the current registry (pipeline-graph/S3): a name
    that is no longer in the registry stops here, naming it, before the task is touched."""
    picked = []
    for role in ROLE_FIELDS:
        name = team.get(role)
        if name is None:
            if role in ("implementer", "contract", "reviewer"):
                raise SystemExit(f"agent-task: the task's {role} is not recorded in its team; it cannot continue")
            picked.append(None)
            continue
        m = models.get(name)
        if m is None:
            raise SystemExit(f"agent-task: {name} (the task's {role}) is no longer in the registry; "
                             f"the task cannot continue (known: {', '.join(sorted(models))})")
        picked.append(m)
    return fit.Team(*picked)


def continue_task(t: Task) -> int:
    """pipeline-graph/S3: a task whose run process died continues the same task from its last finished node:
    the cast is rebuilt from the task's record and the graph runs on from its checkpoint, so the agent calls
    that already ran are not paid for again. When the checkpoint has nothing left to run, the work starts over
    in a new task, as `resume` always did (that task's prepare retires this one as superseded). A task waiting
    for the person (an `await_human` interrupt, pipeline-graph/S4) is not continued: only `approve` resumes it."""
    from . import graph
    if graph.awaits_approval(t):
        _say(f"task {t.id} waits for a human approval (`ageha approve {t.id}`); nothing to continue")
        return EXIT[Status.NEEDS_HUMAN]
    models = registry.load(_task_repo(t))
    cast = _cast_from_team(t.team, models)  # before the task is touched: a gone name stops here, naming it
    resume_from = store.load(t.resumed_from) if t.resumed_from else None
    t.status = Status.RUNNING
    t.pid = os.getpid()
    t.save()
    events.append(t.id, "continued", cast=t.team, resumed_from=t.resumed_from)
    from .spec import parse
    spec = parse((t.dir / "spec.md").read_text())
    tracing.begin(t.id, t.title, t.mode).open_root("agent-task continue", "agent", input=spec.visible,
                                                   **tracing.metadata(repo=str(t.repo), base=t.base))
    _say(f"task {t.id}: continuing from its checkpoint; state: {t.dir}")
    code = _graph_call(t, gitutil.toplevel(Path(t.repo)), t.base_sha, t.dir / "scratch", models, cast, resume_from,
                       continue_=True)
    if code is None:  # nothing to continue: the new-task path, not resume again (no recursion)
        return _resume_new_task(t, None, "")
    return code


def resume(task_id: str, spec: Spec | None, over_budget: str = "") -> int:
    """Continue a stopped task's work in a new task (same base), optionally with an amended spec.

    A task whose run process died (status ERROR, stop_reason interrupted) whose worktree and checkpoint are
    still in place continues the same task from its last finished node instead (pipeline-graph/S3)."""
    old = store.load(task_id)
    if old.status is Status.RUNNING and ((old.pid is not None and not store.pid_alive(old.pid))
                                         or (old.pid is None and time.time() - old.updated > tunables.value("legacy_stale_s"))):
        _reconcile_stale(old)  # a run whose machine crashed or rebooted: resumable without `ageha status` first
    if (old.status is Status.ERROR and old.stop_reason == "interrupted" and old.worktree and Path(old.worktree).is_dir()
            and (old.dir / "graph.sqlite").is_file() and spec is None):
        return continue_task(old)
    if old.status not in RESUMABLE or not old.branch or gitutil.git(Path(old.repo), "rev-parse", "--verify", "-q",
                                                                  f"refs/heads/{old.branch}", check=False) == "":
        raise SystemExit(f"agent-task: {task_id} ({old.status.value}) has no kept work to resume")
    return _resume_new_task(old, spec, over_budget)


def _resume_new_task(old: Task, spec: Spec | None, over_budget: str) -> int:
    """The new-task resume path: spec, budget and cast checks, the old PR closed, and the work carried into a
    new task. `continue_task` falls back here when its checkpoint has nothing left to run."""
    from .spec import parse
    spec = spec or parse((old.dir / "spec.md").read_text())
    repo = gitutil.toplevel(Path(old.repo))
    check_budget(repo, spec, old, over_budget)  # before the old PR is closed
    if not _same_spec(old, spec):
        check_size(spec, over_budget)
    _available_cast(repo=repo)
    if old.mode == "remote" and old.pr_url:
        _gh("pr", "close", old.pr_url, cwd=Path(old.repo), check=False)
    return run(Path(old.repo), spec, None, None, resume_from=old, over_budget=over_budget)


def recheck(task_id: str) -> int:
    """Put a task waiting for a human through the gate again, under the current policy and on the current base:
    a held candidate (compete), or one the policy of its time routed to a human. No human approval is implied,
    so it merges only if nothing needs a human any more; otherwise it waits again with fresh reasons."""
    t = store.load(task_id)
    if t.status is not Status.NEEDS_HUMAN or not t.worktree or not Path(t.worktree).is_dir():
        raise SystemExit(f"agent-task: {task_id} is not waiting for a human with its work in place")
    from .spec import parse
    t.stop_reason = None
    tracing.begin(t.id, t.title, t.mode).open_root("agent-task finalize", "chain")
    return _finalize(t, parse((t.dir / "spec.md").read_text()), approved_by_human=False)


def reconcile_stale() -> list[str]:
    """Running tasks whose process is gone (killed without a chance to record it) become typed stops."""
    fixed = []
    for t in store.all_tasks():
        legacy_idle = t.pid is None and time.time() - t.updated > tunables.value("legacy_stale_s")  # tasks from before `pid`
        if t.status is Status.RUNNING and (legacy_idle or (t.pid and not store.pid_alive(t.pid))):
            _reconcile_stale(t)
            fixed.append(t.id)
    rexui.reap()  # a pane whose task was reconciled earlier where Rex could not be reached
    return fixed


def _write_record(t: Task) -> None:
    """The internal PR record, for local merges, stops and superseded tasks too (roadmap process/S5)."""
    spec_file = t.dir / "spec.md"
    tmp = t.dir / "record.md.tmp"
    tmp.write_text(prrecord.render(t, spec_file.read_text() if spec_file.is_file() else "") + "\n")
    tmp.replace(t.dir / "record.md")


def _report(t: Task, notify: bool = True, report: bool = True) -> int:
    rexui.finish(t)
    _write_record(t)
    if notify and t.status in (Status.NEEDS_HUMAN, Status.ESCALATED, Status.ERROR, Status.CONTRACT_REJECTED):
        a = decide.assess(t.status.value, t.stop_reason, t.rounds, store.pid_alive(t.pid))
        notify_mod.send(f"ageha: {t.title}", a.next_step, Path(t.repo))
    if notify:
        tracing.close_root(output={"status": t.status.value, "message": t.message, "rounds": len(t.rounds),
                                   "human_reasons": t.human_reasons},
                           level={"error": "ERROR", "escalated": "WARNING", "needs_human": "WARNING"}.get(t.status.value),
                           **tracing.metadata(status=t.status.value, rounds=len(t.rounds), merge_commit=t.merge_commit))
    elif tracing.current is not None:
        # the person is at the terminal: return at once, so drop the trace rather than wait on the Langfuse export
        tracing.current = None
    owner = decide.assess(t.status.value, t.stop_reason, t.rounds, store.pid_alive(t.pid)).owner
    text = json.dumps({"task": t.id, "status": t.status.value, "owner": owner, "message": t.message,
                       "rounds": len(t.rounds),
                       "human_reasons": t.human_reasons, "merge_commit": t.merge_commit, "pr": t.pr_url,
                       "worktree": t.worktree if Path(t.worktree).exists() else None,
                       "stop_reason": t.stop_reason, "final_patch": t.final_patch,
                       "state": str(t.dir / "task.json"), "record": str(t.dir / "record.md")},
                      indent=2, ensure_ascii=False)
    if report:
        print(text)
    rexui.write_report(t.status.value, EXIT[t.status], text)
    try:
        queue.fill()  # a slot is free: the next queued spec starts (roadmap process/S10)
    except Exception as e:  # never changes the task's outcome
        print(f"[agent-task] queue: could not start the next queued spec: {e}", file=sys.stderr)
    return EXIT[t.status]
