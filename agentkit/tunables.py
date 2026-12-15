"""Tunables (D-0044; roadmap lifecycle/S4): every number that shapes how work runs is a registered starting value
with a safety rail, never a fixed constant in a module (tests/test_tunables.py rejects new ones).

A learned value lives on this machine, in the facts dir (`tunables.json`), with an append-only audit of every
change and its evidence (`tunables.jsonl`). It moves only on enough samples and never leaves its rail. Code reads
a value where it is used, so a learned one takes effect on the next read. Learning the values from measurements
is roadmap `adaptive`; `learn` is the one way they change.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Tunable:
    name: str
    start: float
    rail: tuple[float, float]  # the safety rail: no learned value leaves it
    measures: str  # what a measurement that moves it looks at
    integer: bool = True
    min_samples: int = 5  # samples a learned value needs before it replaces the current one


_ALL = (
    # the task pipeline (agentkit/task.py)
    Tunable("round_rail", 8, (2, 40), "rounds of one spec revision until a clean review, per merged task "
            "(a runaway rail: convergence stops a task first)"),
    Tunable("contract_pass_rail", 8, (2, 40), "contract review passes until agreement, per task"),
    Tunable("redesign_rail", 3, (1, 20), "design stops the architect answered per task before it merged"),
    Tunable("step_redesigns", 1, (1, 10), "tasks of one roadmap step that implemented and did not merge, before the "
            "step merged"),
    Tunable("roadmap_redesigns", 3, (1, 30), "redesigns of one roadmap before its steps merged"),
    Tunable("rest_s", 1800, (60, 86400), "how long a rate-limited model stayed out when its CLI did not say"),
    Tunable("legacy_stale_s", 3 * 3600, (600, 7 * 86400), "how long a task from before `pid` was idle and alive"),
    Tunable("max_running_tasks", 8, (1, 64), "tasks running at once that the queue keeps (agentkit/queue.py), "
            "against the machine's load and the tasks' outcomes"),
    Tunable("agent_timeout_s", 3600, (300, 6 * 3600), "wall time of agent calls that finished"),
    Tunable("priority_daily_s", 86400, (3600, 7 * 86400), "a priority review is due when the last one is older "
            "than this"),
    Tunable("mentor_after_s", 900, (300, 3600), "an implement call past this gets the mentor's advice once per round"),
    Tunable("mentor_timeout_s", 150, (60, 900), "wall time of mentor calls that finished"),
    # the size of one task's spec (agentkit/spec.py size_problems; roadmap team/S5)
    Tunable("spec_max_guarantees", 12, (3, 60), "guarantees of the specs whose contract review converged"),
    Tunable("spec_max_lines", 160, (40, 1000), "body lines of the specs whose contract review converged"),
    Tunable("spec_max_stages", 1, (1, 5), "stage headings of the specs that merged as one task"),
    # verification (agentkit/verify.py)
    Tunable("verify_timeout_s", 900, (60, 7200), "wall time of verifications that finished"),
    Tunable("verify_tail_lines", 120, (20, 2000), "output lines an implementer needed to fix a failed verification"),
    Tunable("test_workers_per_cpu", 1.0, (0.25, 4.0), "wall time of `make verify`'s test runs by worker count "
            "(facts dir test_runs.jsonl)", integer=False),
    Tunable("test_shard_size", 20, (5, 200), "the most tests of one module one worker runs (tools/ptest.py), "
            "against the wall time of `make verify`'s test runs and the per-module durations (test_runs.jsonl)"),
    # mutation testing of the changed lines (agentkit/mutation.py)
    Tunable("mutants_max", 20, (5, 60), "mutants per round whose results a reviewer used, against the round's "
            "wall time"),
    Tunable("mutant_timeout_s", 60, (10, 300), "wall time of the unmutated and mutated test runs that finished "
            "(events `verified`, label \"mutation testing\")"),
    # what the reviewers and agents are given
    Tunable("risk_diff_lines", 200, (20, 5000), "diff size of the changes whose extra review found a blocking issue"),
    Tunable("brief_max_chars", 6000, (1000, 50000), "brief length the agents' context allows"),
    Tunable("decisions_prompt_max_chars", 16000, (2000, 100000), "ledger length the agents' context allows"),
    Tunable("codepack_chars", 24000, (4000, 120000), "source of the named code in the implementer's first prompt "
            "against the reads and searches it still made (agentkit/codepack.py)"),
    Tunable("codepack_window_share", 0.08, (0.02, 0.3), "the share of the implementer's learned context window, in "
            "tokens times 4 characters, that the context pack may use", integer=False),
    Tunable("codepack_min_chars", 4000, (1000, 24000), "the smallest context pack worth sending, against the reads "
            "and searches an implementer with a small window still made"),
    # what observation needs before it judges (agentkit/observe.py)
    Tunable("calibration_min_blocking", 5, (2, 100), "blocking findings before a reviewer's calibration is judged"),
    Tunable("reliability_min_reviews", 3, (2, 100), "reviews before a model's output reliability is judged"),
    Tunable("diff_limit_min_tasks", 2, (2, 100), "tasks of one kind before a diff-size limit moves"),
    # the implementer's pane (agentkit/panes.py)
    Tunable("pane_start_grace_s", 30, (5, 600), "time Claude Code took to start in a pane"),
    Tunable("pane_session_grace_s", 90, (10, 1800), "time a pane's first transcript took to appear"),
    Tunable("pane_gone_checks", 3, (1, 20), "failed `rex` calls in a row on a pane that was still open"),
    # the chat (ageha/chief.py; the person's setting chief_context_messages overrides it)
    Tunable("chief_context_messages", 30, (1, 500), "messages chief needed in its window to answer"),
    # the chat log (ageha/chatlog.py)
    Tunable("chatlog_busy_timeout_s", 60, (1, 600), "how long chat log writers waited for the database lock "
            "before it was free"),
    # the harness's own upkeep
    Tunable("hygiene_review_timeout_s", 1800, (60, 7200), "wall time of hygiene reviews that finished"),
    Tunable("optimizer_fetch_limit", 20000, (1000, 500000), "trace observations a week of work produces"),
    Tunable("optimizer_top", 5, (1, 50), "rows of the optimizer report that led to an accepted proposal"),
    Tunable("optimizer_max_proposals", 3, (1, 20), "proposals per run the person or the gates accepted"),
    # the manager's sweep (agentkit/manager.py; roadmap team/S2)
    Tunable("manager_resumes_max", 1, (0, 3), "resumes the manager started in one task's chain against the "
            "resumed tasks that merged"),
    Tunable("manager_overdue_s", 2940, (900, 7200), "time since the last event of running tasks that still "
            "finished, against those that had stalled"),
    Tunable("manager_starts_max", 4, (1, 8), "rechecks and resumes started per sweep against the machine's load"),
    Tunable("manager_window_s", 86400, (3600, 604800), "age of the last activity of stopped tasks that someone "
            "still picked up, against those left on purpose"),
    # deadlines (agentkit/deadlines.py; roadmap team/S8)
    Tunable("deadline_window_s", 1209600, (86400, 7776000), "age of the merged tasks whose lead times still "
            "predicted the lead time of new ones"),
    Tunable("deadline_margin", 1.5, (1.0, 4.0), "lead time of merged tasks over the p90 of their group, against "
            "tasks reported past their deadline that still merged unchanged", integer=False),
    Tunable("deadline_min_samples", 5, (2, 100), "merged tasks of one roadmap before its own p90 predicted lead "
            "times better than the p90 of all tasks"),
    # HR (agentkit/hr.py; roadmap team/S13)
    Tunable("hr_digest_section_lines", 60, (10, 500), "lines of a digest section that recruiting proposals quoted "
            "as evidence, against the lines cut off"),
    Tunable("hr_recruit_every_s", 86400, (3600, 604800), "time between recruiting runs against the proposals that "
            "chief accepted"),
    # hired bots (agentkit/botwork.py; roadmap team/S15)
    Tunable("bot_input_section_lines", 400, (50, 2000), "lines of a bot input section that the bot's outcome "
            "quoted or needed, against the lines cut off"),
    # adaptive admission (agentkit/admission.py; roadmap models/S3)
    Tunable("admission_decrease", 0.5, (0.1, 0.9), "factor the scope limit drops by on overflow under load",
            integer=False),
    Tunable("admission_growth_successes", 5, (1, 100), "ok reports per current limit slot before the limit grows by one"),
    Tunable("admission_max", 16, (1, 256), "upper bound on concurrent slots for one scope"),
    # the browser (agentkit/browser.py)
    Tunable("browser_port_wait_s", 60, (5, 600), "seconds until a dev server accepted on its port when the browser "
            "started"),
)
REGISTRY: dict[str, Tunable] = {t.name: t for t in _ALL}


def _dir() -> Path:
    from agentkit import modelfacts  # the facts dir: what this machine has learned (AGEHA_FACTS_DIR in tests)
    return modelfacts.root()


def _clamp(t: Tunable, v: float) -> float:
    lo, hi = t.rail
    v = min(max(float(v), lo), hi)
    return float(round(v)) if t.integer else v


def learned() -> dict[str, float]:
    """The values learned on this machine: name -> value (unknown names and non-numbers are ignored)."""
    try:
        d = json.loads((_dir() / "tunables.json").read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    return {k: v for k, v in d.items()
            if k in REGISTRY and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)}


def value(name: str):
    """The value to use now: the learned one if there is one, else the starting value; always within the rail."""
    t = REGISTRY[name]
    v = _clamp(t, learned().get(name, t.start))
    return int(v) if t.integer else v


def learn(name: str, new: float, evidence: str, samples: int, now: float | None = None) -> float:
    """Move a tunable to `new` (clamped to its rail) on `samples` measurements, and audit the change with its
    evidence. Refused (ValueError) on too few samples or no evidence: a value never moves on one observation."""
    t = REGISTRY[name]
    if samples < t.min_samples:
        raise ValueError(f"{name}: {samples} samples, {t.min_samples} needed to move it")
    if not evidence.strip():
        raise ValueError(f"{name}: a change needs its evidence")
    if not math.isfinite(new):
        raise ValueError(f"{name}: {new} is not a number")
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "tunables.lock", "a") as lock:  # concurrent learners never lose each other's change
        fcntl.flock(lock, fcntl.LOCK_EX)
        old, v = value(name), _clamp(t, new)
        with open(d / "tunables.jsonl", "a") as f:  # audited before it takes effect: no change goes unaudited
            f.write(json.dumps({"at": time.time() if now is None else now, "name": name, "old": old, "new": v,
                                "asked": new, "samples": samples, "evidence": evidence}) + "\n")
        values = {**learned(), name: v}
        tmp = d / f"tunables.json.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(values, indent=2, sort_keys=True))
        tmp.replace(d / "tunables.json")
    return v


def audit(name: str | None = None) -> list[dict]:
    """Every recorded change, oldest first (of one tunable when `name` is given)."""
    try:
        lines = (_dir() / "tunables.jsonl").read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and (name is None or e.get("name") == name):
            out.append(e)
    return out
