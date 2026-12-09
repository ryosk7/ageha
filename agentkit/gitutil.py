"""Thin, typed wrappers over git. Every call raises GitError on failure."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


class GitError(RuntimeError):
    pass


def git(cwd: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed in {cwd}: {p.stderr.strip()}")
    return p.stdout.strip()


def toplevel(path: Path) -> Path:
    return Path(git(path, "rev-parse", "--show-toplevel"))


def rev(cwd: Path, ref: str) -> str:
    return git(cwd, "rev-parse", "--verify", f"{ref}^{{commit}}")


def current_branch(cwd: Path) -> str | None:
    out = git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    return out or None


def is_clean(cwd: Path) -> bool:
    return git(cwd, "status", "--porcelain") == ""


def commit_all(cwd: Path, message: str) -> bool:
    """Stage everything and commit. Returns False if there was nothing to commit."""
    git(cwd, "add", "-A")
    if git(cwd, "diff", "--cached", "--name-only") == "":
        return False
    git(cwd, "-c", "user.name=agent-task", "-c", "user.email=agent-task@localhost",
        "commit", "-q", "--no-verify", "-m", message)
    return True


def discard_changes(cwd: Path) -> None:
    git(cwd, "reset", "-q", "--hard")
    git(cwd, "clean", "-qfd")


@dataclass(frozen=True)
class Change:
    status: str  # A, M, D, R (rename collapsed to its letter)
    path: str
    old_path: str | None = None


def changes(cwd: Path, base: str, head: str = "HEAD") -> list[Change]:
    out = git(cwd, "diff", "--name-status", "-M", f"{base}...{head}")
    result = []
    for line in out.splitlines():
        parts = line.split("\t")
        letter = parts[0][0]
        if letter == "R":
            result.append(Change("R", parts[2], parts[1]))
        else:
            result.append(Change(letter, parts[1]))
    return result


def diff(cwd: Path, base: str, head: str = "HEAD") -> str:
    return git(cwd, "diff", "-M", f"{base}...{head}")


def worktree_for_branch(repo: Path, branch: str) -> Path | None:
    """The worktree that has `branch` checked out, if any."""
    current: Path | None = None
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree "):])
        elif line == f"branch refs/heads/{branch}":
            return current
    return None


def remote_url(repo: Path, remote: str = "origin") -> str | None:
    return git(repo, "remote", "get-url", remote, check=False) or None
