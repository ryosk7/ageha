"""Replay past code reviews with a chosen model (D-0063): does it block where a past reviewer found a blocking
problem (a recall proxy), and does it approve work that merged (a false alarm proxy)?

The cases come from the task records; each replay runs the normal code review on the round's `head` commit in a
temporary detached worktree. Nothing in the pipeline reads the results. Known bias: the replay gets no decision
ids, so a past block that rested on a decision cannot block again and reads as a miss.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, NamedTuple

from . import agents, codepack, store
from . import spec as specmod
from .registry import Model


class Case(NamedTuple):
    kind: str                 # "caught": a past round had a blocking finding | "clean": the last round of a merged task
    task_id: str
    round_index: int
    head: str
    base_sha: str
    spec_text: str
    verify_label: str
    past_blocking: list[str]  # the past blocking findings' summaries
    repo: str                 # the task's repository, where `head` lives


def _blocking(review: dict | None) -> list[str]:
    findings = (review or {}).get("findings") or []
    return [str(f.get("summary", "")) for f in findings if isinstance(f, dict) and f.get("severity") == "blocking"]


def _has_commit(repo: str, sha: str) -> bool:
    p = subprocess.run(["git", "-C", repo, "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True)
    return p.returncode == 0


def _case(kind: str, t: store.Task, i: int, spec_text: str) -> Case | None:
    rnd = t.rounds[i]
    head = rnd.get("head")
    if not head or not _has_commit(t.repo, head):
        return None
    return Case(kind, t.id, i, head, t.base_sha, spec_text, rnd.get("verify_label") or "the project's verification",
                _blocking(rnd.get("review")), t.repo)


def cases(limit: int) -> list[Case]:
    """Up to `limit` caught and up to `limit` clean cases, newest first. Rounds without a review, a head in the
    repository or a parsable spec.md are skipped."""
    caught: list[Case] = []
    clean: list[Case] = []
    for t in reversed(store.all_tasks()):
        if len(caught) >= limit and len(clean) >= limit:
            break
        f = t.dir / "spec.md"
        try:
            spec_text = f.read_text()
            specmod.parse(spec_text)
        except (OSError, specmod.SpecError):
            continue
        if t.status == store.Status.MERGED and t.rounds and len(clean) < limit:
            last = t.rounds[-1].get("review")
            if isinstance(last, dict) and not _blocking(last):
                c = _case("clean", t, len(t.rounds) - 1, spec_text)
                if c:
                    clean.append(c)
        for i in reversed(range(len(t.rounds))):
            if len(caught) >= limit:
                break
            if _blocking(t.rounds[i].get("review")):
                c = _case("caught", t, i, spec_text)
                if c:
                    caught.append(c)
    return caught + clean


def run(model: Model, cases: list[Case], out: Path,
        on_case: Callable[[dict], None] | None = None) -> dict:
    """Replay each case's review with `model`; one JSON line per case is appended to `out`. Returns the counts."""
    counts = {"caught_blocked": 0, "caught_run": 0, "clean_blocked": 0, "clean_run": 0, "errors": 0}
    out.parent.mkdir(parents=True, exist_ok=True)
    for c in cases:
        started = time.time()
        line = {"kind": c.kind, "task_id": c.task_id, "round": c.round_index, "past_blocking": c.past_blocking,
                "replay_blocking": [], "error": None}
        with tempfile.TemporaryDirectory(prefix="ageha-replay-") as tmp:
            wt, scratch = Path(tmp) / "wt", Path(tmp) / "scratch"
            scratch.mkdir()
            try:
                subprocess.run(["git", "-C", c.repo, "worktree", "add", "--detach", str(wt), c.head],
                               capture_output=True, text=True, check=True)
                s = specmod.parse(c.spec_text)
                prompt = agents.code_review_prompt(s.visible, c.base_sha, c.verify_label, scratch, None, "",
                                                   s.guarantees)
                prompt += codepack.for_reviewer(model, wt, c.base_sha)
                review = agents.review_code(model, wt, prompt, Path(tmp) / "review.txt", scratch, s.guarantees)
                line["replay_blocking"] = _blocking(review)
            except agents.AgentError as e:
                line["error"] = str(e)
            except subprocess.CalledProcessError as e:
                line["error"] = f"git worktree add failed: {(e.stderr or '').strip()}"
            finally:
                subprocess.run(["git", "-C", c.repo, "worktree", "remove", "--force", str(wt)], capture_output=True)
        line["seconds"] = round(time.time() - started, 1)
        if line["error"] is not None:
            counts["errors"] += 1
        else:
            counts[f"{c.kind}_run"] += 1
            counts[f"{c.kind}_blocked"] += bool(line["replay_blocking"])
        with out.open("a") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        if on_case:
            on_case(line)
    return counts
