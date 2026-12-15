"""Second opinions: extra reviewers of other model families next to the primary reviewer, for risky changes.

Who they are: by default agentkit/fit.py picks one model per family not yet represented (the primary reviewer's
and the implementer's families are); a fixed list can be configured instead (first that is set wins):
  AGENTKIT_REVIEWERS=name,name        env, comma separated model names ("" = none)
  ~/.config/agents/agentkit.json      {"extra_reviewers": [...]}
When they run: AGENTKIT_EXTRA_REVIEW_WHEN=risky|always (env, even when invalid it wins over the file), else the
"extra_review_when" key of the same file, else "risky": a human_review_reason applies, the diff exceeds
the risk_diff_lines tunable's lines, or a changed path matches policy.SENSITIVE_GLOBS; once they reviewed a round of a
task they keep reviewing it. An unknown value is an error, never silently defaulted.
Each reviews the same diff with the same prompt in its own detached worktree, in parallel. One that fails (not
installed, not logged in, quota, bad output) does not crash the task: it is recorded as unavailable, and an
otherwise approved change then needs a human (merged means every chosen reviewer approved).
A model whose egress is true sends the diff and repository content to its vendor.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import agents, fit
from .registry import Model

ROOT = Path(__file__).resolve().parent.parent
CONFIG = Path(os.environ.get("AGENTKIT_CONFIG", ROOT / "agentkit.json"))
WHEN_VALUES = ("risky", "always")
# git refuses concurrent worktree changes on one repository (its lock); parallel reviewers take turns.
_WORKTREE_LOCK = threading.Lock()


def _configured_names() -> list[str] | None:
    env = os.environ.get("AGENTKIT_REVIEWERS")
    if env is not None:
        return [n.strip() for n in env.split(",") if n.strip()]
    if CONFIG.is_file():
        names = json.loads(CONFIG.read_text()).get("extra_reviewers")
        return list(names) if names is not None else None
    return None


def chosen(models: dict[str, Model], primary: Model, implementer: Model) -> list[Model]:
    names = _configured_names()
    if names is None:
        return fit.second_opinions(models, primary, implementer)
    unknown = [n for n in names if n not in models]
    if unknown:
        raise agents.AgentError(f"unknown extra reviewer(s) {unknown}; known models: {sorted(models)}")
    return [models[n] for n in names if n != primary.name]


def review_when() -> str:
    env = os.environ.get("AGENTKIT_EXTRA_REVIEW_WHEN")
    if env is not None:
        value = env
    elif CONFIG.is_file():
        try:
            value = json.loads(CONFIG.read_text()).get("extra_review_when", "risky")
        except (json.JSONDecodeError, AttributeError) as e:
            raise agents.AgentError(f"cannot read extra_review_when from {CONFIG}: {e}") from e
    else:
        value = "risky"
    if value not in WHEN_VALUES:
        raise agents.AgentError(f"unknown extra_review_when {value!r}; allowed: {list(WHEN_VALUES)}")
    return value


def _one(model: Model, wt: Path, prompt: str, log_dir: Path, n: int, scratch: Path,
         guarantees: tuple[str, ...] = (), decision_ids: tuple[str, ...] = ()) -> tuple[str, dict | str]:
    tmp = Path(tempfile.mkdtemp(prefix=f"agentkit-{model.name}-"))
    copy = tmp / "wt"
    try:
        with _WORKTREE_LOCK:
            subprocess.run(["git", "-C", str(wt), "worktree", "add", "-q", "--detach", str(copy), "HEAD"],
                           check=True, capture_output=True)
        return model.name, agents.review_code(model, copy, prompt, log_dir / f"review-{n}-{model.name}.txt", scratch,
                                              guarantees=guarantees, decision_ids=decision_ids)
    except (agents.AgentError, subprocess.CalledProcessError, OSError) as e:
        return model.name, f"{type(e).__name__}: {e}"
    finally:
        with _WORKTREE_LOCK:
            subprocess.run(["git", "-C", str(wt), "worktree", "remove", "--force", str(copy)], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)


def review_extra(models: list[Model], wt: Path, prompt: str, log_dir: Path, n: int, scratch: Path,
                 guarantees: tuple[str, ...] = (), decision_ids: tuple[str, ...] = ()) -> dict[str, dict | str]:
    """model name -> review dict, or an error string when that reviewer was unavailable."""
    if not models:
        return {}
    with ThreadPoolExecutor(max_workers=len(models)) as pool:
        return dict(pool.map(lambda m: _one(m, wt, prompt, log_dir, n, scratch, guarantees, decision_ids), models))


def merge(primary_name: str, primary: dict, extra: dict[str, dict | str]) -> dict:
    findings = [{**f, "reviewer": primary_name} for f in primary["findings"]]
    unavailable = {}
    for name, r in extra.items():
        if isinstance(r, str):
            unavailable[name] = r
        else:
            findings += [{**f, "reviewer": name} for f in r["findings"]]
    verdicts = [primary["verdict"]] + [r["verdict"] for r in extra.values() if isinstance(r, dict)]
    blocking = any(f["severity"] == "blocking" for f in findings)
    previous = [{**x, "reviewer": primary_name} for x in primary.get("previous", [])]
    for name, r in extra.items():
        if isinstance(r, dict):
            previous += [{**x, "reviewer": name} for x in r.get("previous", [])]
    merged = {"verdict": "request_changes" if blocking or "request_changes" in verdicts else "approve",
              "findings": findings, "previous": previous,
              "reviewers": [primary_name] + [k for k in extra if k not in unavailable]}
    if unavailable:
        merged["unavailable"] = unavailable
    return merged
