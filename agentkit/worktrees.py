"""Where a task's worktree comes from: workmux for repositories in the bare layout, plain git otherwise.

The bare layout (<repo>/.bare with worktrees beside it, managed by workmux) is how this machine keeps
repositories (docs/ARCHITECTURE.md). A task in such a repository gets its worktree from `workmux add --headless`,
so it sits next to `main` (<repo>/<task id>), shows up in `workmux list` / `workmux dashboard`, and `workmux open`
can attach a terminal to it. Any other repository (and every test fixture) keeps the plain `git worktree add`
under the state dir. AGEHA_WORKMUX=0 turns workmux off.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import gitutil


@dataclass(frozen=True)
class Worktree:
    path: str
    handle: str | None  # workmux handle, None for a plain git worktree


def bare_layout(repo: Path) -> bool:
    common = gitutil.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return gitutil.git(repo, "--git-dir", common, "rev-parse", "--is-bare-repository") == "true"


def use_workmux(repo: Path) -> bool:
    return os.environ.get("AGEHA_WORKMUX", "1") != "0" and shutil.which("workmux") is not None and bare_layout(repo)


def create(repo: Path, branch: str, name: str, start: str, fallback: Path) -> Worktree:
    if use_workmux(repo):
        p = subprocess.run(["workmux", "add", branch, "--name", name, "--base", start, "--headless", "--json"],
                           cwd=repo, capture_output=True, text=True)
        if p.returncode == 0:
            receipt = json.loads(p.stdout)
            return Worktree(receipt["worktree_path"], receipt["handle"])
        raise gitutil.GitError(f"workmux add {branch} failed: {(p.stderr or p.stdout).strip()[:500]}")
    gitutil.git(repo, "worktree", "add", "-q", "-b", branch, str(fallback), start)
    return Worktree(str(fallback), None)


def remove(repo: Path, path: str, handle: str | None, branch: str, delete_branch: bool) -> None:
    if handle and Path(path).exists():
        p = subprocess.run(["workmux", "remove", "-f", *([] if delete_branch else ["-k"]), handle],
                           cwd=repo, capture_output=True, text=True)
        if p.returncode == 0:
            return
    if path and Path(path).exists():
        gitutil.git(repo, "worktree", "remove", "--force", path)
    if delete_branch and branch:
        gitutil.git(repo, "branch", "-D", branch, check=False)
